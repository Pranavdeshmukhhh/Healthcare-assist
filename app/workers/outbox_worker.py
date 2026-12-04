"""
Transactional Outbox Worker — multi-tenant scoped, locally deduplicated processing
with at-least-once external delivery and propagated OpenTelemetry trace context.
"""
from __future__ import annotations

import asyncio
import logging
import random
import uuid
from typing import Any

from sqlalchemy import select

from app.config import settings
from app.infrastructure.models import OrganizationModel
from app.infrastructure.unit_of_work import UnitOfWork
from app.services.alerts import DeliveryOutcome, PermanentDeliveryError
from app.services.inventory import check_restock, check_restock_async, low_stock_dedup_key
from app.services.memory import retain_patient
from app.services.metrics import record_outbox_dead_letter, record_outbox_retry
from app.services.tenant_context import DEFAULT_ORG_ID, tenant_scope
from app.services.tracing import bind_trace_context

log = logging.getLogger("clinic.outbox_worker")
_DEFAULT_CHECK_RESTOCK = check_restock


class OutboxWorker:
    def __init__(
        self,
        *,
        worker_id: str | None = None,
        max_retries: int | None = None,
        base_backoff_s: float = 1.0,
        max_backoff_s: float = 60.0,
        stale_after_s: float = 60.0,
        lease_duration_s: float | None = None,
    ) -> None:
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:12]}"
        self.max_retries = max_retries if max_retries is not None else settings.OUTBOX_MAX_RETRIES
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.stale_after_s = stale_after_s
        self.lease_duration_s = lease_duration_s if lease_duration_s is not None else stale_after_s
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def _compute_backoff(self, attempt_count: int) -> float:
        raw = min(self.max_backoff_s, self.base_backoff_s * (2**attempt_count))
        jitter = random.uniform(0.0, min(1.0, raw * 0.25))  # nosec B311
        return float(raw + jitter)

    async def _deliver_event(
        self, event: dict[str, Any]
    ) -> tuple[str | None, DeliveryOutcome | None]:
        """
        Execute external side effect for a claimed outbox event inside its tenant context.
        Returns `(consumer_key, outcome)`.
        """
        event_org = str(event.get("organization_id") or DEFAULT_ORG_ID)
        consumer_key = f"outbox:{event_org}:{event['idempotency_key']}"
        with UnitOfWork(organization_id=event_org) as uow:
            if uow.patients.is_seed_key_done(consumer_key):
                return None, None

        etype = event["event_type"]
        payload = event["payload"]
        outcome: DeliveryOutcome = DeliveryOutcome.DELIVERED

        if etype == "hindsight.retain":
            await retain_patient(
                str(payload["patient_id"]),
                str(payload["content"]),
                str(payload["context"]),
            )
        elif etype == "alert.low_stock":
            med_name = str(payload["medicine_name"])
            if check_restock is not _DEFAULT_CHECK_RESTOCK:
                res = await asyncio.to_thread(check_restock, med_name)
            else:
                res = await check_restock_async(
                    med_name, organization_id=event_org, persist_dedup=False
                )
            if isinstance(res, DeliveryOutcome):
                outcome = res
        else:
            log.warning("Unknown outbox event_type=%s; marking processed", etype)

        return consumer_key, outcome

    async def run_once(self, *, batch_size: int = 5) -> int:
        """
        Reclaim expired leases and claim up to `batch_size` due events across organizations
        without requiring RLS bypass (iterating each org under strict RLS context).
        """
        with UnitOfWork() as uow:
            org_ids = list(
                uow.session.scalars(
                    select(OrganizationModel.id).order_by(OrganizationModel.id.asc())
                ).all()
            )
        if not org_ids:
            org_ids = [DEFAULT_ORG_ID]

        events: list[dict[str, Any]] = []
        for org_id in org_ids:
            remaining = batch_size - len(events)
            with UnitOfWork(immediate_write=True, organization_id=org_id) as uow:
                reclaimed = uow.outbox.reclaim_stale_processing(
                    self.stale_after_s, all_orgs=False
                )
                if reclaimed:
                    log.warning(
                        "♻️ Reclaimed %d expired processing outbox lease(s) │ org=%s",
                        reclaimed,
                        org_id,
                    )
                if remaining > 0:
                    claimed = uow.outbox.claim_pending(
                        limit=remaining,
                        lease_owner=self.worker_id,
                        lease_duration_s=self.lease_duration_s,
                        all_orgs=False,
                    )
                    events.extend(claimed)
                uow.commit()

        for event in events:
            event_org = str(event.get("organization_id") or DEFAULT_ORG_ID)
            fence_token = int(event["fence_token"])
            trace_id = event.get("trace_id")
            traceparent = event.get("traceparent")

            with tenant_scope(event_org), bind_trace_context(
                trace_id=trace_id,
                traceparent=traceparent,
                span_name=f"outbox.{event['event_type']}",
            ):
                with UnitOfWork(immediate_write=True, organization_id=event_org) as uow:
                    renewed = uow.outbox.renew_lease(
                        event["id"],
                        lease_owner=self.worker_id,
                        fence_token=fence_token,
                        lease_seconds=self.lease_duration_s,
                    )
                    uow.commit()
                if not renewed:
                    log.warning(
                        "🛡️ Lost lease before dispatch │ event=%s │ owner=%s │ fence=%d",
                        event["id"], self.worker_id, fence_token,
                    )
                    continue

                try:
                    consumer_key, outcome = await self._deliver_event(event)
                    if outcome == DeliveryOutcome.SKIPPED_DISABLED:
                        with UnitOfWork(immediate_write=True, organization_id=event_org) as uow:
                            ok = uow.outbox.mark_skipped_disabled(
                                event["id"],
                                lease_owner=self.worker_id,
                                fence_token=fence_token,
                            )
                            if not ok:
                                uow.rollback()
                                log.warning(
                                    "🛡️ Fenced out stale mark_skipped_disabled │ event=%s │ owner=%s │ fence=%d",
                                    event["id"], self.worker_id, fence_token,
                                )
                                continue
                            uow.commit()
                        log.info(
                            "⏭️ Outbox skipped_disabled │ event=%s │ type=%s │ org=%s",
                            event["id"], event["event_type"], event_org,
                        )
                    else:
                        with UnitOfWork(immediate_write=True, organization_id=event_org) as uow:
                            ok = uow.outbox.mark_processed(
                                event["id"],
                                lease_owner=self.worker_id,
                                fence_token=fence_token,
                            )
                            if not ok:
                                uow.rollback()
                                log.warning(
                                    "🛡️ Fenced out stale mark_processed │ event=%s │ owner=%s │ fence=%d",
                                    event["id"], self.worker_id, fence_token,
                                )
                                continue
                            if event["event_type"] == "alert.low_stock":
                                med_val = str(event["payload"].get("medicine_name") or "")
                                if med_val:
                                    uow.outbox.record_notification_dedup(
                                        low_stock_dedup_key(med_val)
                                    )
                            if consumer_key is not None:
                                uow.patients.mark_seed_key_done(consumer_key)
                            uow.commit()
                        log.info(
                            "📬 Outbox delivered │ event=%s │ type=%s │ org=%s",
                            event["id"], event["event_type"], event_org,
                        )
                except PermanentDeliveryError as exc:
                    with UnitOfWork(immediate_write=True, organization_id=event_org) as uow:
                        new_status = uow.outbox.mark_failed(
                            event_id=event["id"],
                            lease_owner=self.worker_id,
                            fence_token=fence_token,
                            attempt_count=int(event["attempt_count"]),
                            max_retries=self.max_retries,
                            backoff_seconds=0.0,
                            error=f"permanent_failure ({type(exc).__name__}): {exc}",
                            force_dead_letter=True,
                        )
                        uow.commit()
                    if new_status is None:
                        log.warning(
                            "🛡️ Fenced out stale permanent mark_failed │ event=%s │ owner=%s │ fence=%d",
                            event["id"], self.worker_id, fence_token,
                        )
                    else:
                        record_outbox_dead_letter()
                        log.error(
                            "❌ Outbox permanent failure -> dead_letter │ event=%s │ type=%s │ err=%s",
                            event["id"], event["event_type"], exc,
                        )
                except Exception as exc:
                    backoff = self._compute_backoff(int(event["attempt_count"]))
                    with UnitOfWork(immediate_write=True, organization_id=event_org) as uow:
                        new_status = uow.outbox.mark_failed(
                            event_id=event["id"],
                            lease_owner=self.worker_id,
                            fence_token=fence_token,
                            attempt_count=int(event["attempt_count"]),
                            max_retries=self.max_retries,
                            backoff_seconds=backoff,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                        uow.commit()
                    if new_status is None:
                        log.warning(
                            "🛡️ Fenced out stale mark_failed │ event=%s │ owner=%s │ fence=%d",
                            event["id"], self.worker_id, fence_token,
                        )
                    else:
                        if new_status == "dead_letter":
                            record_outbox_dead_letter()
                        else:
                            record_outbox_retry()
                        log.warning(
                            "⚠️ Outbox delivery failed │ event=%s │ type=%s │ status=%s │ err=%s",
                            event["id"], event["event_type"], new_status, type(exc).__name__,
                        )
        return len(events)

    async def run_forever(self, *, poll_interval_s: float = 2.0) -> None:
        log.info(
            "📬 Outbox worker started (worker=%s, poll=%.1fs, max_retries=%d)",
            self.worker_id, poll_interval_s, self.max_retries,
        )
        while not self._stop_event.is_set():
            try:
                processed = await self.run_once()
                if processed > 0:
                    continue
            except Exception as exc:
                log.error("❌ Outbox worker loop error: %s", exc, exc_info=True)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=poll_interval_s)
            except TimeoutError:
                pass
        log.info("📭 Outbox worker stopped (worker=%s)", self.worker_id)
