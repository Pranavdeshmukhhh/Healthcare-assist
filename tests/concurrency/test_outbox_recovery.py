"""Outbox crash-recovery, lease renewal, fencing, exponential backoff, and dead-letter tests."""
import asyncio
import datetime

import pytest
from sqlalchemy import select

from app.infrastructure.models import OrganizationModel, OutboxEventModel
from app.infrastructure.unit_of_work import UnitOfWork
from app.integrations.base import ProviderTimeout
from app.workers.outbox_worker import OutboxWorker


def _clear_outbox() -> None:
    with UnitOfWork() as uow:
        org_ids = list(uow.session.scalars(select(OrganizationModel.id)).all())
    for oid in org_ids:
        with UnitOfWork(immediate_write=True, organization_id=oid) as uow:
            uow.session.query(OutboxEventModel).filter(
                OutboxEventModel.organization_id == oid
            ).delete()
            uow.commit()


@pytest.mark.asyncio
async def test_outbox_crash_and_restart_recovery_idempotent(client, doctor_headers, monkeypatch):
    _clear_outbox()

    # Create a visit with use_memory=True -> enqueues hindsight.retain in outbox_events
    resp = client.post(
        "/doctor/visit",
        json={"patient_id": "outbox_crash_p1", "symptoms": "fever", "use_memory": True},
        headers=doctor_headers,
    )
    assert resp.status_code == 200
    rx_id = resp.json()["prescription"]["prescription_id"]

    with UnitOfWork() as uow:
        events = uow.outbox.list_by_aggregate(rx_id)
    assert len(events) == 1
    ev_id = events[0]["id"]
    assert events[0]["status"] == "pending"
    assert events[0]["fence_token"] == 0

    # Simulate worker #1 claiming event and crashing with an expired lease 2 minutes ago
    stale_time = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=2)).isoformat()
    with UnitOfWork(immediate_write=True) as uow:
        row = uow.session.get(OutboxEventModel, ev_id)
        assert row is not None
        row.status = "processing"
        row.lease_owner = "crashed-worker-1"
        row.lease_expires_at = stale_time
        row.fence_token = 1
        row.next_retry_at = stale_time
        uow.commit()

    delivered: list[tuple[str, str]] = []

    async def fake_retain(pid: str, content: str, ctx: str) -> None:
        delivered.append((pid, ctx))

    monkeypatch.setattr("app.workers.outbox_worker.retain_patient", fake_retain)

    # Restarted worker reclaims expired lease and delivers cleanly
    worker = OutboxWorker(worker_id="restarted-worker-2", max_retries=3, stale_after_s=30.0)
    processed_count = await worker.run_once()
    assert processed_count == 1
    assert delivered == [("outbox_crash_p1", "doctor_visit")]

    with UnitOfWork() as uow:
        updated = uow.outbox.list_by_aggregate(rx_id)
        assert updated[0]["status"] == "processed"
        assert updated[0]["processed_at"] is not None
        assert updated[0]["fence_token"] == 2
        assert updated[0]["lease_owner"] is None

    # Local consumer marker skips redundant re-invocation if row is manually re-queued later
    with UnitOfWork(immediate_write=True) as uow:
        row = uow.session.get(OutboxEventModel, ev_id)
        assert row is not None
        row.status = "pending"
        row.next_retry_at = stale_time
        uow.commit()

    await worker.run_once()
    assert len(delivered) == 1


@pytest.mark.asyncio
async def test_outbox_crash_after_external_call_before_db_commit_replays_at_least_once(
    monkeypatch,
):
    """
    Simulate Worker 1 crashing *after* executing `retain_patient` and *before* committing
    the outbox row. Under honest at-least-once delivery semantics, Worker 2 reclaims
    the expired lease, re-invokes `retain_patient`, increments fence_token, and commits.
    """
    _clear_outbox()

    with UnitOfWork(immediate_write=True) as uow:
        ev_id = uow.outbox.enqueue(
            event_type="hindsight.retain",
            aggregate_id="rx_midcrash_001",
            idempotency_key="midcrash:rx_midcrash_001",
            payload={"patient_id": "mid_p1", "content": "visit note", "context": "doctor_visit"},
        )
        uow.commit()

    # Worker 1 claims with short lease
    with UnitOfWork(immediate_write=True) as uow:
        claimed = uow.outbox.claim_pending(lease_owner="worker-1", lease_duration_s=1.0)
        uow.commit()
    assert len(claimed) == 1
    assert claimed[0]["fence_token"] == 1

    invocations: list[str] = []

    async def tracked_retain(pid: str, _content: str, _ctx: str) -> None:
        invocations.append(pid)

    monkeypatch.setattr("app.workers.outbox_worker.retain_patient", tracked_retain)

    # Worker 1 executes external call, then crashes BEFORE committing DB status / consumer_key
    w1 = OutboxWorker(worker_id="worker-1", max_retries=3, stale_after_s=1.0)
    await w1._deliver_event(claimed[0])
    assert invocations == ["mid_p1"]

    # Expire Worker 1's lease in DB to simulate crash timeout
    past = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=30)).isoformat()
    with UnitOfWork(immediate_write=True) as uow:
        row = uow.session.get(OutboxEventModel, ev_id)
        assert row is not None
        row.lease_expires_at = past
        uow.commit()

    # Worker 2 recovers and completes delivery (at-least-once: external provider invoked twice cleanly)
    w2 = OutboxWorker(worker_id="worker-2", max_retries=3, stale_after_s=1.0)
    assert await w2.run_once() == 1
    assert invocations == ["mid_p1", "mid_p1"]

    with UnitOfWork() as uow:
        final_row = uow.session.get(OutboxEventModel, ev_id)
        assert final_row is not None
        assert final_row.status == "processed"
        assert final_row.fence_token == 2


@pytest.mark.asyncio
async def test_outbox_stale_worker_fencing_blocks_zombie_writes():
    """
    Worker 1 claims event (fence_token=1); lease expires and Worker 2 claims (fence_token=2).
    Any late completion or failure write from stale Worker 1 MUST fail cleanly without
    overwriting Worker 2's state.
    """
    _clear_outbox()

    with UnitOfWork(immediate_write=True) as uow:
        ev_id = uow.outbox.enqueue(
            event_type="hindsight.retain",
            aggregate_id="rx_fence_001",
            idempotency_key="fence:rx_fence_001",
            payload={"patient_id": "fence_p1", "content": "x", "context": "doctor_visit"},
        )
        uow.commit()

    with UnitOfWork(immediate_write=True) as uow:
        c1 = uow.outbox.claim_pending(lease_owner="zombie-worker-1", lease_duration_s=5.0)
        uow.commit()
    assert c1[0]["fence_token"] == 1

    # Simulate lease expiration and Worker 2 taking over
    past = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=30)).isoformat()
    with UnitOfWork(immediate_write=True) as uow:
        row = uow.session.get(OutboxEventModel, ev_id)
        assert row is not None
        row.lease_expires_at = past
        uow.commit()

    with UnitOfWork(immediate_write=True) as uow:
        reclaimed = uow.outbox.reclaim_stale_processing(5.0)
        assert reclaimed == 1
        c2 = uow.outbox.claim_pending(lease_owner="active-worker-2", lease_duration_s=60.0)
        uow.commit()
    assert len(c2) == 1
    assert c2[0]["fence_token"] == 2
    assert c2[0]["lease_owner"] == "active-worker-2"

    # Zombie Worker 1 attempts stale mark_processed and mark_failed -> both rejected (fenced)
    with UnitOfWork(immediate_write=True) as uow:
        stale_ok = uow.outbox.mark_processed(ev_id, lease_owner="zombie-worker-1", fence_token=1)
        stale_fail = uow.outbox.mark_failed(
            event_id=ev_id,
            lease_owner="zombie-worker-1",
            fence_token=1,
            attempt_count=0,
            max_retries=3,
            backoff_seconds=1.0,
            error="stale zombie error",
        )
        uow.commit()
    assert stale_ok is False
    assert stale_fail is None

    # Active Worker 2's lease and state remain untouched; Worker 2 marks processed cleanly
    with UnitOfWork(immediate_write=True) as uow:
        active_ok = uow.outbox.mark_processed(ev_id, lease_owner="active-worker-2", fence_token=2)
        uow.commit()
    assert active_ok is True


@pytest.mark.asyncio
async def test_outbox_retries_and_transitions_to_dead_letter(monkeypatch):
    _clear_outbox()

    rx_id = "rx_dlq_test_001"
    idem_key = "dlq:test:001"

    with UnitOfWork(immediate_write=True) as uow:
        ev_id = uow.outbox.enqueue(
            event_type="hindsight.retain",
            aggregate_id=rx_id,
            idempotency_key=idem_key,
            payload={"patient_id": "dlq_p1", "content": "test", "context": "doctor_visit"},
        )
        uow.commit()

    async def always_fail(_pid: str, _content: str, _ctx: str) -> None:
        raise RuntimeError("Hindsight down")

    monkeypatch.setattr("app.workers.outbox_worker.retain_patient", always_fail)

    worker = OutboxWorker(worker_id="dlq-worker", max_retries=2, base_backoff_s=0.0, max_backoff_s=0.0)
    await worker.run_once()
    with UnitOfWork() as uow:
        ev1 = uow.session.get(OutboxEventModel, ev_id)
        assert ev1 is not None
        assert ev1.status == "pending"
        assert ev1.attempt_count == 1
        assert ev1.fence_token == 1

    await worker.run_once()
    with UnitOfWork() as uow:
        ev2 = uow.session.get(OutboxEventModel, ev_id)
        assert ev2 is not None
        assert ev2.status == "dead_letter"
        assert ev2.attempt_count == 2
        assert ev2.fence_token == 2
        assert ev2.last_error is not None and "RuntimeError" in ev2.last_error


@pytest.mark.asyncio
async def test_outbox_lease_renewal_preserves_ownership_under_slow_calls(monkeypatch):
    """
    Lower batch size (default 5) + `renew_lease()` right before each external call ensures
    later events in a slow batch cannot expire mid-run and get reclaimed by another worker.
    """
    _clear_outbox()

    ev_ids: list[str] = []
    with UnitOfWork(immediate_write=True) as uow:
        for idx in range(2):
            ev_ids.append(
                uow.outbox.enqueue(
                    event_type="hindsight.retain",
                    aggregate_id=f"rx_slow_{idx}",
                    idempotency_key=f"slow:rx_slow_{idx}",
                    payload={"patient_id": f"slow_p_{idx}", "content": "note", "context": "doctor_visit"},
                )
            )
        uow.commit()

    # Negative fence/owner test on renew_lease
    with UnitOfWork(immediate_write=True) as uow:
        assert (
            uow.outbox.renew_lease(
                ev_ids[0], lease_owner="wrong-worker", fence_token=99, lease_seconds=5.0
            )
            is False
        )
        uow.commit()

    reclaim_counts: list[int] = []
    real_sleep = asyncio.sleep

    async def slow_retain(_pid: str, _content: str, _ctx: str) -> None:
        # Each call takes 0.21s -> total batch duration exceeds initial 0.35s lease,
        # yet event 2 renews its lease immediately prior to dispatch so reclaim returns 0.
        await real_sleep(0.21)
        with UnitOfWork(immediate_write=True) as check_uow:
            reclaimed = check_uow.outbox.reclaim_stale_processing(0.35)
            check_uow.commit()
        reclaim_counts.append(reclaimed)

    monkeypatch.setattr("app.workers.outbox_worker.retain_patient", slow_retain)

    worker = OutboxWorker(
        worker_id="slow-worker",
        max_retries=3,
        stale_after_s=0.35,
        lease_duration_s=0.35,
    )
    claimed_count = await worker.run_once()
    assert claimed_count == 2
    assert reclaim_counts == [0, 0]

    with UnitOfWork() as uow:
        for ev_id in ev_ids:
            row = uow.session.get(OutboxEventModel, ev_id)
            assert row is not None
            assert row.status == "processed"
            assert row.fence_token == 1


@pytest.mark.asyncio
async def test_outbox_telegram_alert_uses_async_client_without_blocking(monkeypatch, tmp_path):
    """Ensure `alert.low_stock` outbox dispatch uses async `httpx.AsyncClient` cleanly."""
    from types import SimpleNamespace

    _clear_outbox()
    monkeypatch.chdir(tmp_path)

    with UnitOfWork(immediate_write=True) as uow:
        uow.inventory.seed_if_missing([("AsyncAlertMed 10mg", 1, 5)])
        ev_id = uow.outbox.enqueue(
            event_type="alert.low_stock",
            aggregate_id="rx_tg_async_001",
            idempotency_key="tg:async:001",
            payload={"medicine_name": "AsyncAlertMed 10mg", "remaining": 1},
        )
        uow.commit()

    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_BOT_TOKEN", "bot-token-test")
    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_CHAT_ID", "chat-id-test")

    def forbidden_sync_post(*_args, **_kwargs):
        raise AssertionError("Sync httpx.post must not be called by async outbox worker")

    monkeypatch.setattr("app.services.alerts.httpx.post", forbidden_sync_post)

    posted: list[str] = []
    real_sleep = asyncio.sleep

    class _FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def post(self, url: str, **_kwargs):
            await real_sleep(0.01)
            posted.append(url)
            return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr("app.services.alerts.httpx.AsyncClient", _FakeAsyncClient)

    ticks = 0

    async def _ticker() -> None:
        nonlocal ticks
        for _ in range(4):
            ticks += 1
            await real_sleep(0.002)

    worker = OutboxWorker(worker_id="async-tg-worker", max_retries=2)
    processed, _ = await asyncio.gather(worker.run_once(), _ticker())
    assert processed == 1
    assert len(posted) == 1
    assert "bot-token-test/sendMessage" in posted[0]
    assert ticks == 4

    with UnitOfWork() as uow:
        row = uow.session.get(OutboxEventModel, ev_id)
        assert row is not None and row.status == "processed"


@pytest.mark.asyncio
async def test_outbox_telegram_http_500_retries_and_succeeds_without_premature_suppression(
    monkeypatch, tmp_path
):
    """
    A failed Telegram HTTP 500 or ReadTimeout must keep the outbox event retryable (`pending`)
    without writing the local dedup marker (`stores/requirements.txt`), allowing the next retry
    to succeed cleanly once Telegram recovers.
    """
    from types import SimpleNamespace

    import httpx

    from app.services.alerts import send_telegram_async

    _clear_outbox()
    monkeypatch.chdir(tmp_path)

    with UnitOfWork(immediate_write=True) as uow:
        uow.inventory.seed_if_missing([("RetryAlertMed 20mg", 1, 5)])
        ev_id = uow.outbox.enqueue(
            event_type="alert.low_stock",
            aggregate_id="rx_tg_retry_001",
            idempotency_key="tg:retry:001",
            payload={"medicine_name": "RetryAlertMed 20mg", "remaining": 1},
        )
        uow.commit()

    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_BOT_TOKEN", "bot-token-retry")
    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_CHAT_ID", "chat-id-retry")

    # 1. Verify timeout raises retryable ProviderTimeout directly
    class _TimeoutAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def post(self, _url: str, **_kwargs):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr("app.services.alerts.httpx.AsyncClient", _TimeoutAsyncClient)
    with pytest.raises(ProviderTimeout):
        await send_telegram_async("hello")

    # 2. Simulate HTTP 408 -> HTTP 429 -> HTTP 500, then HTTP 200 on attempt 4
    attempt_calls = 0

    class _FlakyTelegramClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def post(self, _url: str, **_kwargs):
            nonlocal attempt_calls
            attempt_calls += 1
            if attempt_calls == 1:
                return SimpleNamespace(status_code=408, text="request timeout")
            if attempt_calls == 2:
                return SimpleNamespace(status_code=429, text="rate limited")
            if attempt_calls == 3:
                return SimpleNamespace(status_code=500, text="internal server error")
            return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr("app.services.alerts.httpx.AsyncClient", _FlakyTelegramClient)

    from app.services.inventory import low_stock_dedup_key

    dedup_key = low_stock_dedup_key("RetryAlertMed 20mg")
    worker = OutboxWorker(
        worker_id="retry-tg-worker", max_retries=6, base_backoff_s=0.0, max_backoff_s=0.0
    )

    for expected_attempt, expected_err in ((1, "408"), (2, "429"), (3, "500")):
        await worker.run_once()
        with UnitOfWork() as uow:
            ev = uow.session.get(OutboxEventModel, ev_id)
            assert ev is not None
            assert ev.status == "pending"
            assert ev.attempt_count == expected_attempt
            assert ev.last_error is not None and expected_err in ev.last_error
            assert uow.outbox.has_notification_dedup(dedup_key) is False

    # Fourth attempt (HTTP 200) succeeds and records DB notification_dedup atomically
    await worker.run_once()
    assert attempt_calls == 4

    with UnitOfWork() as uow:
        ev4 = uow.session.get(OutboxEventModel, ev_id)
        assert ev4 is not None and ev4.status == "processed"
        assert uow.outbox.has_notification_dedup(dedup_key) is True


@pytest.mark.asyncio
async def test_outbox_telegram_http_400_permanent_failure_dead_letters_immediately(
    monkeypatch,
):
    """Non-retryable 4xx (HTTP 400) transitions directly to `dead_letter` on attempt 1."""
    from types import SimpleNamespace

    from app.services.alerts import PermanentDeliveryError, send_telegram_async
    from app.services.inventory import low_stock_dedup_key

    _clear_outbox()

    with UnitOfWork(immediate_write=True) as uow:
        uow.inventory.seed_if_missing([("PermFailMed 10mg", 1, 5)])
        ev_id = uow.outbox.enqueue(
            event_type="alert.low_stock",
            aggregate_id="rx_tg_perm_001",
            idempotency_key="tg:perm:001",
            payload={"medicine_name": "PermFailMed 10mg", "remaining": 1},
        )
        uow.commit()

    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_BOT_TOKEN", "bot-token-perm")
    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_CHAT_ID", "bad-chat")

    class _BadRequestClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def post(self, _url: str, **_kwargs):
            return SimpleNamespace(status_code=400, text="Bad Request: chat not found")

    monkeypatch.setattr("app.services.alerts.httpx.AsyncClient", _BadRequestClient)

    with pytest.raises(PermanentDeliveryError):
        await send_telegram_async("test")

    worker = OutboxWorker(
        worker_id="perm-tg-worker", max_retries=5, base_backoff_s=0.0, max_backoff_s=0.0
    )
    await worker.run_once()

    with UnitOfWork() as uow:
        row = uow.session.get(OutboxEventModel, ev_id)
        assert row is not None
        assert row.status == "dead_letter"
        assert row.attempt_count == 1
        assert row.last_error is not None and "PermanentDeliveryError" in row.last_error
        assert uow.outbox.has_notification_dedup(low_stock_dedup_key("PermFailMed 10mg")) is False


@pytest.mark.asyncio
async def test_outbox_telegram_unconfigured_skipped_disabled_then_replayed_by_owner(
    client, doctor_headers, owner_headers, monkeypatch
):
    """
    Unconfigured Telegram marks event as explicit `skipped_disabled` (NO consumer or
    notification_dedup record). Owner calling `POST /admin/outbox/replay-skipped` resets
    the event to `pending`, allowing delivery once Telegram is configured.
    """
    import io
    import json
    import logging
    from types import SimpleNamespace

    from app.services.alerts import DeliveryOutcome, send_telegram_async
    from app.services.inventory import low_stock_dedup_key
    from app.services.tracing import StructuredJsonFormatter

    _clear_outbox()
    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_CHAT_ID", "")

    assert await send_telegram_async("ignored") == DeliveryOutcome.SKIPPED_DISABLED

    with UnitOfWork(immediate_write=True) as uow:
        uow.inventory.seed_if_missing([("SkipReplayMed 10mg", 1, 5)])
        ev_id = uow.outbox.enqueue(
            event_type="alert.low_stock",
            aggregate_id="rx_tg_skip_001",
            idempotency_key="tg:skip:replay:001",
            payload={"medicine_name": "SkipReplayMed 10mg", "remaining": 1},
        )
        uow.commit()

    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(StructuredJsonFormatter())
    wlog = logging.getLogger("clinic.outbox_worker")
    prev_level = wlog.level
    wlog.setLevel(logging.INFO)
    wlog.addHandler(handler)
    try:
        worker = OutboxWorker(worker_id="skip-tg-worker", max_retries=2)
        processed = await worker.run_once()
    finally:
        wlog.removeHandler(handler)
        wlog.setLevel(prev_level)

    assert processed == 1
    dedup_key = low_stock_dedup_key("SkipReplayMed 10mg")
    with UnitOfWork() as uow:
        row = uow.session.get(OutboxEventModel, ev_id)
        assert row is not None
        assert row.status == "skipped_disabled"
        payload = json.loads(row.payload_json)
        assert payload["delivery_outcome"] == DeliveryOutcome.SKIPPED_DISABLED.value
        assert uow.outbox.has_notification_dedup(dedup_key) is False

    log_msgs = [
        json.loads(line)["msg"]
        for line in buf.getvalue().splitlines()
        if line.strip().startswith("{")
    ]
    assert any("skipped_disabled" in m for m in log_msgs)
    assert all("Outbox delivered" not in m for m in log_msgs)

    # Non-owner cannot replay skipped events
    forbidden = client.post("/admin/outbox/replay-skipped", headers=doctor_headers)
    assert forbidden.status_code == 403

    # Owner replays skipped events -> transitions back to pending + audit entry
    replay_resp = client.post("/admin/outbox/replay-skipped", headers=owner_headers)
    assert replay_resp.status_code == 200
    assert replay_resp.json()["replayed_count"] >= 1

    # Configure Telegram -> worker now delivers cleanly and records DB dedup
    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_BOT_TOKEN", "bot-replay-ok")
    monkeypatch.setattr("app.services.alerts.settings.TELEGRAM_CHAT_ID", "chat-replay-ok")

    sent_urls: list[str] = []

    class _OkTelegramClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def post(self, url: str, **_kwargs):
            sent_urls.append(url)
            return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr("app.services.alerts.httpx.AsyncClient", _OkTelegramClient)
    await worker.run_once()
    assert len(sent_urls) == 1

    with UnitOfWork() as uow:
        final_row = uow.session.get(OutboxEventModel, ev_id)
        assert final_row is not None and final_row.status == "processed"
        assert uow.outbox.has_notification_dedup(dedup_key) is True


def test_concurrent_notification_dedup_uniqueness():
    """20 concurrent writers attempting identical `(org_id, dedup_key)` insert -> exactly 1 succeeds."""
    from concurrent.futures import ThreadPoolExecutor

    from app.infrastructure.models import NotificationDedupModel

    key = "low_stock:concurrent_dedup_med"
    with UnitOfWork(immediate_write=True) as uow:
        uow.session.query(NotificationDedupModel).filter(
            NotificationDedupModel.dedup_key == key
        ).delete()
        uow.commit()

    def _insert_one(_idx: int) -> bool:
        with UnitOfWork(immediate_write=True) as uow:
            inserted = uow.outbox.record_notification_dedup(key)
            uow.commit()
            return inserted

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_insert_one, range(20)))

    assert sum(1 for r in results if r) == 1
    assert sum(1 for r in results if not r) == 19
    with UnitOfWork() as uow:
        count = (
            uow.session.query(NotificationDedupModel)
            .filter(NotificationDedupModel.dedup_key == key)
            .count()
        )
        assert count == 1
