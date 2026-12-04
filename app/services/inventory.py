"""Tenant-scoped inventory queries and DB-deduplicated outbox restock alerting."""
import asyncio
import datetime
import logging
from typing import Any

from app.infrastructure.unit_of_work import UnitOfWork
from app.services.alerts import DeliveryOutcome, send_telegram, send_telegram_async

log = logging.getLogger("clinic.inventory")


def low_stock_dedup_key(medicine_name: str) -> str:
    """Canonical per-organization notification dedup key for low-stock alerts."""
    return f"low_stock:{medicine_name.strip().lower()}"


def get_inventory_list(*, organization_id: str | None = None) -> list[dict[str, Any]]:
    """Return the tenant inventory as a list of dicts."""
    with UnitOfWork(organization_id=organization_id) as uow:
        return uow.inventory.list_all()


def get_in_stock_medicines(*, organization_id: str | None = None) -> list[str]:
    """Return medicine names that have quantity > 0 for the active tenant."""
    with UnitOfWork(organization_id=organization_id) as uow:
        return uow.inventory.get_in_stock_names()


def _prepare_low_stock_alert(
    medicine_name: str,
    organization_id: str | None = None,
) -> tuple[str, str, str] | None:
    """
    Check threshold & DB `notification_dedup` without writing yet.
    Returns `(org_id, dedup_key, telegram_message)` when alerting is needed.
    """
    dedup_key = low_stock_dedup_key(medicine_name)
    with UnitOfWork(organization_id=organization_id) as uow:
        org_id = uow.organization_id
        row = uow.inventory.get_item(medicine_name)
        if not row or row["quantity"] >= row["reorder_threshold"]:
            return None
        if uow.outbox.has_notification_dedup(dedup_key):
            return None

    qty = row["quantity"]
    threshold = row["reorder_threshold"]
    now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M UTC")
    msg = (
        f"⚠️ *Low Stock Alert* ({org_id})\n\n"
        f"💊 *{medicine_name}*\n"
        f"📉 Current qty: {qty}\n"
        f"🔻 Threshold: {threshold}\n"
        f"🕐 {now}"
    )
    return org_id, dedup_key, msg


def _persist_low_stock_dedup(org_id: str, dedup_key: str) -> bool:
    """Record DB dedup row ONLY after delivery succeeds (concurrency-safe)."""
    with UnitOfWork(immediate_write=True, organization_id=org_id) as uow:
        inserted = uow.outbox.record_notification_dedup(dedup_key)
        uow.commit()
    if inserted:
        log.warning("📋 RESTOCK DEDUP │ org=%s │ key=%s", org_id, dedup_key)
    return inserted


def check_restock(
    medicine_name: str,
    *,
    organization_id: str | None = None,
    persist_dedup: bool = True,
) -> DeliveryOutcome | None:
    """Synchronous restock check: deliver Telegram first, record DB dedup ONLY if delivered."""
    prepared = _prepare_low_stock_alert(medicine_name, organization_id)
    if prepared is None:
        return None
    org_id, dedup_key, msg = prepared
    outcome = send_telegram(msg)
    if outcome == DeliveryOutcome.DELIVERED and persist_dedup:
        _persist_low_stock_dedup(org_id, dedup_key)
    return outcome


async def check_restock_async(
    medicine_name: str,
    *,
    organization_id: str | None = None,
    persist_dedup: bool = True,
) -> DeliveryOutcome | None:
    """Async restock check: deliver Telegram first, record DB dedup ONLY if delivered."""
    prepared = await asyncio.to_thread(_prepare_low_stock_alert, medicine_name, organization_id)
    if prepared is None:
        return None
    org_id, dedup_key, msg = prepared
    outcome = await send_telegram_async(msg)
    if outcome == DeliveryOutcome.DELIVERED and persist_dedup:
        await asyncio.to_thread(_persist_low_stock_dedup, org_id, dedup_key)
    return outcome
