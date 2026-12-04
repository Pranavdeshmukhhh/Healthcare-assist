"""Telegram alert service with explicit delivery states (sync + async httpx.AsyncClient)."""
import logging
from enum import StrEnum

import httpx

from app.config import settings
from app.integrations.base import ProviderError, ProviderTimeout, ProviderUnavailable

log = logging.getLogger("clinic.alerts")


class DeliveryOutcome(StrEnum):
    """Explicit outcome states for external notification delivery."""

    DELIVERED = "delivered"
    SKIPPED_DISABLED = "skipped_disabled"
    RETRYABLE_FAILURE = "retryable_failure"
    PERMANENT_FAILURE = "permanent_failure"


class PermanentDeliveryError(ProviderError):
    """Non-retryable delivery failure (e.g., Telegram HTTP 400/401/403/404)."""


def _classify_response(resp: httpx.Response) -> DeliveryOutcome:
    if 200 <= resp.status_code < 300:
        log.info("📨 Telegram alert delivered")
        return DeliveryOutcome.DELIVERED
    if resp.status_code in (408, 429) or resp.status_code >= 500:
        raise ProviderUnavailable(f"Telegram HTTP {resp.status_code}")
    log.error("❌ Telegram permanent delivery failure (%d): %s", resp.status_code, resp.text)
    raise PermanentDeliveryError(f"Telegram HTTP {resp.status_code}")


def send_telegram(text: str) -> DeliveryOutcome:
    """
    Send a Telegram alert synchronously with explicit delivery outcome semantics:
      - Unconfigured credentials -> returns `DeliveryOutcome.SKIPPED_DISABLED`
      - HTTP 2xx -> returns `DeliveryOutcome.DELIVERED`
      - Timeout / network / 429 / 5xx -> raises `ProviderTimeout`/`ProviderUnavailable`
      - Non-retryable 4xx -> raises `PermanentDeliveryError`
    """
    if not settings.telegram_configured:
        log.info("⏭️ Telegram alert skipped_disabled (credentials not configured)")
        return DeliveryOutcome.SKIPPED_DISABLED
    url = f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = httpx.post(
            url,
            json={
                "chat_id": settings.TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "Markdown",
            },
            timeout=10,
        )
    except httpx.TimeoutException as exc:
        log.error("❌ Telegram timeout: %s", type(exc).__name__)
        raise ProviderTimeout(f"Telegram request timed out: {exc}") from exc
    except httpx.HTTPError as exc:
        log.error("❌ Telegram transport error: %s", type(exc).__name__)
        raise ProviderUnavailable(f"Telegram transport error: {exc}") from exc

    return _classify_response(resp)


async def send_telegram_async(text: str) -> DeliveryOutcome:
    """
    Send a Telegram alert asynchronously without blocking the event loop.
    Returns `DeliveryOutcome.DELIVERED` or `DeliveryOutcome.SKIPPED_DISABLED`;
    raises `ProviderTimeout`/`ProviderUnavailable` for retryable failures or
    `PermanentDeliveryError` for non-retryable 4xx failures.
    """
    if not settings.telegram_configured:
        log.info("⏭️ Telegram alert skipped_disabled (credentials not configured)")
        return DeliveryOutcome.SKIPPED_DISABLED
    url = f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                url,
                json={
                    "chat_id": settings.TELEGRAM_CHAT_ID,
                    "text": text,
                    "parse_mode": "Markdown",
                },
            )
    except httpx.TimeoutException as exc:
        log.error("❌ Telegram async timeout: %s", type(exc).__name__)
        raise ProviderTimeout(f"Telegram request timed out: {exc}") from exc
    except httpx.HTTPError as exc:
        log.error("❌ Telegram async transport error: %s", type(exc).__name__)
        raise ProviderUnavailable(f"Telegram transport error: {exc}") from exc

    return _classify_response(resp)
