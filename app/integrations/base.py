"""
Base provider interfaces, typed exceptions, bounded retries, and circuit breaker.
"""
from __future__ import annotations

import asyncio
import random
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

T = TypeVar("T")


class ProviderError(Exception):
    """Base typed exception for external AI/memory/drug APIs."""


class ProviderTimeout(ProviderError):
    """Raised when an external provider call exceeds its timeout."""


class ProviderUnavailable(ProviderError):
    """Raised when a provider is unreachable, returns 5xx, or circuit is open."""


class InvalidProviderResponse(ProviderError):
    """Raised when a provider returns malformed or unexpected payload data."""


class CircuitOpenError(ProviderUnavailable):
    """Raised when a provider's circuit breaker is open."""


class CircuitBreaker:
    """Thread-safe lightweight circuit breaker (closed -> open -> half-open)."""

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        recovery_timeout_s: float = 30.0,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout_s = recovery_timeout_s
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> str:
        with self._lock:
            if self._opened_at is None:
                return "closed"
            if (time.monotonic() - self._opened_at) >= self.recovery_timeout_s:
                return "half_open"
            return "open"

    def before_call(self) -> None:
        with self._lock:
            if self._opened_at is None:
                return
            if (time.monotonic() - self._opened_at) >= self.recovery_timeout_s:
                return  # allow half-open probe
            raise CircuitOpenError(f"Circuit breaker open for provider '{self.name}'")

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._opened_at = time.monotonic()

    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None


def retry_sync(
    fn: Callable[[], T],
    *,
    max_attempts: int = 2,
    base_delay_s: float = 0.2,
    retry_on: tuple[type[Exception], ...] = (ProviderTimeout, ProviderUnavailable),
) -> T:
    """Execute `fn` synchronously with bounded retries and jitter."""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except retry_on as exc:
            last_exc = exc
            if attempt + 1 >= max_attempts:
                break
            delay = base_delay_s * (2**attempt) + random.uniform(0.0, 0.05)  # nosec B311
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = 2,
    base_delay_s: float = 0.2,
    retry_on: tuple[type[Exception], ...] = (ProviderTimeout, ProviderUnavailable),
) -> T:
    """Execute `fn` asynchronously with bounded retries and jitter."""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return await fn()
        except retry_on as exc:
            last_exc = exc
            if attempt + 1 >= max_attempts:
                break
            delay = base_delay_s * (2**attempt) + random.uniform(0.0, 0.05)  # nosec B311
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


class LLMProvider(Protocol):
    def chat(self, system_prompt: str, user_prompt: str) -> str: ...


class MemoryProvider(Protocol):
    async def recall(self, patient_id: str, query: str) -> tuple[str, bool]: ...
    async def retain(self, patient_id: str, content: str, context: str) -> None: ...
    async def reflect(self, patient_id: str, query: str) -> str: ...


class DrugLookupProvider(Protocol):
    async def fetch_external(
        self, drug_key: str, *, client_cls: type[Any] | None = None
    ) -> dict[str, Any]: ...
