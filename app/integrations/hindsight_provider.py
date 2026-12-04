"""Hindsight memory provider wrapped with circuit breaker, explicit timeouts, retries, and PHI-safe logging."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time

from hindsight_client import Hindsight

from app.config import settings
from app.integrations.base import (
    CircuitBreaker,
    ProviderTimeout,
    ProviderUnavailable,
    retry_async,
)

log = logging.getLogger("clinic.integrations.hindsight")


def _pid_ref(patient_id: str) -> str:
    digest = hashlib.sha256(patient_id.encode("utf-8")).hexdigest()[:8]
    return f"pid:{digest}(len={len(patient_id)})"


class HindsightMemoryProvider:
    def __init__(self, *, timeout_s: float = 10.0) -> None:
        self._timeout_s = timeout_s
        self.breaker = CircuitBreaker("hindsight", failure_threshold=5, recovery_timeout_s=30.0)

    def _client(self) -> Hindsight:
        return Hindsight(
            base_url=settings.HINDSIGHT_BASE_URL,
            api_key=settings.HINDSIGHT_API_KEY,
        )

    async def recall(self, patient_id: str, query: str) -> tuple[str, bool]:
        if not settings.hindsight_configured:
            return "", False
        self.breaker.before_call()

        async def _call() -> tuple[str, bool]:
            h = self._client()
            t0 = time.perf_counter()
            try:
                resp = await asyncio.wait_for(
                    h.arecall(bank_id=patient_id, query=query),
                    timeout=self._timeout_s,
                )
                facts = [r.text for r in resp.results] if resp.results else []
                latency_ms = (time.perf_counter() - t0) * 1000.0
                log.info(
                    "🔍 RECALL  │ %s │ query_len=%d │ results=%d │ latency_ms=%.1f",
                    _pid_ref(patient_id), len(query), len(facts), latency_ms,
                )
                return ("\n".join(facts), False) if facts else ("", False)
            except TimeoutError as exc:
                raise ProviderTimeout("Hindsight recall timed out") from exc
            except Exception as exc:
                msg = str(exc).lower()
                if "404" in msg or "not found" in msg:
                    log.info("🆕 RECALL  │ %s │ Bank not found — new patient", _pid_ref(patient_id))
                    try:
                        await asyncio.wait_for(
                            h.acreate_bank(bank_id=patient_id, name=f"Patient {patient_id}"),
                            timeout=self._timeout_s,
                        )
                    except Exception as ce:
                        log.warning("⚠️  create_bank %s error (type=%s)", _pid_ref(patient_id), type(ce).__name__)
                    return "", True
                if "timeout" in msg or "timed out" in msg:
                    raise ProviderTimeout("Hindsight recall timed out") from exc
                raise ProviderUnavailable(f"Hindsight recall failed: {type(exc).__name__}") from exc
            finally:
                await h.aclose()

        try:
            res = await retry_async(_call, max_attempts=2)
            self.breaker.record_success()
            return res
        except Exception:
            self.breaker.record_failure()
            raise

    async def retain(self, patient_id: str, content: str, context: str) -> None:
        if not settings.hindsight_configured:
            return
        self.breaker.before_call()

        async def _call() -> None:
            h = self._client()
            t0 = time.perf_counter()
            try:
                await asyncio.wait_for(
                    h.aretain(bank_id=patient_id, content=content, context=context),
                    timeout=self._timeout_s,
                )
                latency_ms = (time.perf_counter() - t0) * 1000.0
                log.info(
                    "💾 RETAIN  │ %s │ context=%s │ chars=%d │ latency_ms=%.1f",
                    _pid_ref(patient_id), context, len(content), latency_ms,
                )
            except TimeoutError as exc:
                raise ProviderTimeout("Hindsight retain timed out") from exc
            except Exception as exc:
                msg = str(exc).lower()
                if "timeout" in msg or "timed out" in msg:
                    raise ProviderTimeout("Hindsight retain timed out") from exc
                raise ProviderUnavailable(f"Hindsight retain failed: {type(exc).__name__}") from exc
            finally:
                await h.aclose()

        try:
            await retry_async(_call, max_attempts=2)
            self.breaker.record_success()
        except Exception:
            self.breaker.record_failure()
            raise

    async def reflect(self, patient_id: str, query: str) -> str:
        """
        Synthesize longitudinal patient summary with identical timeout, retry,
        and circuit breaker protections as `recall()` and `retain()`.
        404/not-found errors pass through immediately without tripping the breaker.
        """
        if not settings.hindsight_configured:
            return ""
        self.breaker.before_call()

        async def _call() -> str:
            h = self._client()
            t0 = time.perf_counter()
            try:
                resp = await asyncio.wait_for(
                    h.areflect(bank_id=patient_id, query=query),
                    timeout=self._timeout_s,
                )
                summary = resp.text if hasattr(resp, "text") else str(resp)
                latency_ms = (time.perf_counter() - t0) * 1000.0
                log.info(
                    "🪞 REFLECT │ %s │ latency_ms=%.1f",
                    _pid_ref(patient_id), latency_ms,
                )
                return str(summary)
            except TimeoutError as exc:
                raise ProviderTimeout("Hindsight reflect timed out") from exc
            except Exception as exc:
                msg = str(exc).lower()
                if "404" in msg or "not found" in msg:
                    raise
                if "timeout" in msg or "timed out" in msg:
                    raise ProviderTimeout("Hindsight reflect timed out") from exc
                raise ProviderUnavailable(f"Hindsight reflect failed: {type(exc).__name__}") from exc
            finally:
                await h.aclose()

        try:
            out = await retry_async(_call, max_attempts=2)
            self.breaker.record_success()
            return out
        except Exception as exc:
            msg = str(exc).lower()
            if "404" in msg or "not found" in msg:
                raise
            self.breaker.record_failure()
            raise


hindsight_provider = HindsightMemoryProvider()
