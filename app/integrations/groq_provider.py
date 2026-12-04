"""Groq LLM provider wrapped with circuit breaker, bounded retries, AsyncGroq, and typed exceptions."""
from __future__ import annotations

import asyncio
import logging
import weakref

from groq import AsyncGroq, Groq

from app.config import settings
from app.integrations.base import (
    CircuitBreaker,
    InvalidProviderResponse,
    ProviderTimeout,
    ProviderUnavailable,
    retry_async,
    retry_sync,
)
from app.services.metrics import record_llm_provider_error

log = logging.getLogger("clinic.integrations.groq")


def _classify_groq_error(exc: Exception) -> ProviderTimeout | ProviderUnavailable:
    msg = str(exc).lower()
    if isinstance(exc, TimeoutError) or "timeout" in msg or "timed out" in msg:
        return ProviderTimeout(f"Groq request timed out: {type(exc).__name__}")
    return ProviderUnavailable(f"Groq error: {type(exc).__name__}")


class GroqLLMProvider:
    def __init__(self, *, timeout_s: float = 15.0, max_concurrency: int = 8) -> None:
        self._timeout_s = timeout_s
        self._max_concurrency = max_concurrency
        self._loop_semaphores: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Semaphore
        ] = weakref.WeakKeyDictionary()
        self.breaker = CircuitBreaker("groq", failure_threshold=4, recovery_timeout_s=30.0)
        self._client: Groq | None = (
            Groq(api_key=settings.GROQ_API_KEY, timeout=timeout_s)
            if settings.groq_configured
            else None
        )
        self._async_client: AsyncGroq | None = (
            AsyncGroq(api_key=settings.GROQ_API_KEY, timeout=timeout_s)
            if settings.groq_configured
            else None
        )

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._loop_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(self._max_concurrency)
            self._loop_semaphores[loop] = sem
        return sem

    def chat(self, system_prompt: str, user_prompt: str) -> str:
        """Synchronous Groq call with bounded retries (for sync callers/scripts)."""
        if self._client is None:
            raise ProviderUnavailable("Groq API key not configured")
        self.breaker.before_call()
        client = self._client

        def _invoke() -> str:
            try:
                completion = client.chat.completions.create(
                    model=settings.GROQ_MODEL,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.4,
                    max_tokens=1500,
                )
            except Exception as exc:
                raise _classify_groq_error(exc) from exc

            content = completion.choices[0].message.content if completion.choices else None
            if not content:
                raise InvalidProviderResponse("Groq returned empty completion")
            return str(content)

        try:
            out = retry_sync(_invoke, max_attempts=2)
            self.breaker.record_success()
            return out
        except Exception:
            record_llm_provider_error()
            self.breaker.record_failure()
            raise

    async def achat(self, system_prompt: str, user_prompt: str) -> str:
        """
        Non-blocking AsyncGroq chat call using `asyncio.sleep()` retries, explicit
        `asyncio.wait_for` timeout, and a per-event-loop bounded concurrency semaphore.
        """
        if self._async_client is None:
            raise ProviderUnavailable("Groq API key not configured")
        self.breaker.before_call()
        client = self._async_client
        sem = self._get_semaphore()

        async def _invoke() -> str:
            async with sem:
                try:
                    completion = await asyncio.wait_for(
                        client.chat.completions.create(
                            model=settings.GROQ_MODEL,
                            messages=[
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": user_prompt},
                            ],
                            temperature=0.4,
                            max_tokens=1500,
                        ),
                        timeout=self._timeout_s,
                    )
                except Exception as exc:
                    raise _classify_groq_error(exc) from exc

            content = completion.choices[0].message.content if completion.choices else None
            if not content:
                raise InvalidProviderResponse("Groq returned empty completion")
            return str(content)

        try:
            out = await retry_async(_invoke, max_attempts=2)
            self.breaker.record_success()
            return out
        except Exception:
            record_llm_provider_error()
            self.breaker.record_failure()
            raise


groq_provider = GroqLLMProvider()
