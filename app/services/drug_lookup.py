"""
Live drug lookup service: Local KB -> DB 7-day cache -> NIH RxNorm + OpenFDA.

Uses `drug_lookup_provider` (`app/integrations/drug_provider.py`) with circuit
breaker and typed exceptions, and stores cached labels in SQLAlchemy `DrugCacheModel`
so caching works identically on PostgreSQL and SQLite.
"""
from __future__ import annotations

import datetime
import json
import logging
from typing import Any

import httpx
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.config import settings
from app.infrastructure.database import is_postgres
from app.infrastructure.models import DrugCacheModel
from app.infrastructure.unit_of_work import UnitOfWork
from app.integrations.base import ProviderError
from app.integrations.drug_provider import drug_lookup_provider
from app.services.metrics import record_drug_lookup
from app.services.safety import get_kb_entry, normalise

log = logging.getLogger("clinic.drug_lookup")

_CACHE_TTL_DAYS = 7


def _read_cache(drug_key: str) -> dict[str, Any] | None:
    """Return unexpired cached payload for drug_key, or None."""
    now_iso = datetime.datetime.now(datetime.UTC).isoformat()
    try:
        with UnitOfWork() as uow:
            row = uow.session.get(DrugCacheModel, drug_key)
    except Exception as exc:
        log.warning("drug_cache read failed for %s: %s", drug_key, exc)
        return None

    if row is None or str(row.expires_at) <= now_iso:
        return None

    try:
        payload = json.loads(row.payload_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    payload["cached"] = True
    return payload


def _write_cache(drug_key: str, payload: dict[str, Any]) -> None:
    """Persist lookup result in `drug_cache` with 7-day TTL."""
    now = datetime.datetime.now(datetime.UTC)
    expires = now + datetime.timedelta(days=_CACHE_TTL_DAYS)
    to_store = dict(payload)
    to_store["cached"] = False
    vals = {
        "drug_key": drug_key,
        "payload_json": json.dumps(to_store),
        "fetched_at": now.isoformat(),
        "expires_at": expires.isoformat(),
    }
    try:
        with UnitOfWork(immediate_write=True) as uow:
            if is_postgres(uow.session):
                stmt_pg = pg_insert(DrugCacheModel).values(**vals).on_conflict_do_update(
                    index_elements=[DrugCacheModel.drug_key],
                    set_={
                        "payload_json": vals["payload_json"],
                        "fetched_at": vals["fetched_at"],
                        "expires_at": vals["expires_at"],
                    },
                )
                uow.session.execute(stmt_pg)
            else:
                stmt_sq = sqlite_insert(DrugCacheModel).values(**vals).on_conflict_do_update(
                    index_elements=[DrugCacheModel.drug_key],
                    set_={
                        "payload_json": vals["payload_json"],
                        "fetched_at": vals["fetched_at"],
                        "expires_at": vals["expires_at"],
                    },
                )
                uow.session.execute(stmt_sq)
            uow.commit()
    except Exception as exc:
        log.warning("drug_cache write failed for %s: %s", drug_key, exc)


def _unavailable_response(query: str, drug_key: str, reason: str) -> dict[str, Any]:
    return {
        "query": query,
        "drug_key": drug_key,
        "source": "unavailable",
        "cached": False,
        "rxcui": None,
        "generic_name": drug_key or query,
        "brand_names": [],
        "pharm_class": [],
        "allergen_groups": [],
        "boxed_warning": [],
        "contraindications": [],
        "drug_interactions": [],
        "warnings": [],
        "message": reason,
    }


async def lookup_drug_online(drug_name: str, *, allow_network: bool = True) -> dict[str, Any]:
    """
    Look up structured clinical safety metadata for `drug_name`.

    Resolution order:
      1. Local KB (`data/drug_knowledge.json`, `source="local_kb"`)
      2. DB `drug_cache` (7-day TTL, `cached=True`)
      3. NIH RxNorm + OpenFDA Drug Label API (`timeout=4.0s`)
      4. Graceful degradation (`source="unavailable"`, never raises)
    """
    result = await _resolve_drug(drug_name, allow_network=allow_network)
    record_drug_lookup(str(result.get("source", "unavailable")))
    return result


async def _resolve_drug(drug_name: str, *, allow_network: bool = True) -> dict[str, Any]:
    cleaned = drug_name.strip()
    drug_key = normalise(cleaned)
    if not drug_key:
        return _unavailable_response(drug_name, "", "Empty drug name")

    # 1. Local deterministic KB
    norm_key, kb_entry = get_kb_entry(cleaned)
    if kb_entry is not None:
        interactions = [
            f"{partner}: [{info.get('severity', 'unknown')}] {info.get('reason', '')}"
            for partner, info in (kb_entry.get("interactions") or {}).items()
        ]
        return {
            "query": cleaned,
            "drug_key": norm_key,
            "source": "local_kb",
            "cached": False,
            "rxcui": None,
            "generic_name": norm_key,
            "brand_names": list(kb_entry.get("brands") or []),
            "pharm_class": [kb_entry["class"]] if kb_entry.get("class") else [],
            "allergen_groups": list(kb_entry.get("allergen_groups") or []),
            "boxed_warning": [],
            "contraindications": [],
            "drug_interactions": interactions,
            "warnings": [],
        }

    # 2. DB 7-day cache
    cached_payload = _read_cache(drug_key)
    if cached_payload is not None:
        cached_payload["query"] = cleaned
        return cached_payload

    # 3. Live NIH RxNorm + OpenFDA (only if network allowed & enabled)
    network_enabled = allow_network and (not settings.DEMO_MODE or settings.LIVE_DRUG_LOOKUP)
    if not network_enabled:
        return _unavailable_response(
            cleaned,
            drug_key,
            "External lookup disabled in DEMO_MODE (set LIVE_DRUG_LOOKUP=true to enable).",
        )

    try:
        ext = await drug_lookup_provider.fetch_external(
            drug_key,
            client_cls=httpx.AsyncClient,
        )
    except ProviderError as exc:
        log.warning("External drug lookup failed for %s: %s", drug_key, exc)
        return _unavailable_response(cleaned, drug_key, "External drug lookup unavailable.")
    except Exception as exc:
        log.warning("Unexpected drug lookup error for %s: %s", drug_key, exc)
        return _unavailable_response(cleaned, drug_key, "External drug lookup unavailable.")

    rxcui = ext.get("rxcui")
    rx_generic = ext.get("rx_generic")
    fda_data = ext.get("fda_data")

    if not rxcui and not fda_data:
        return _unavailable_response(
            cleaned,
            drug_key,
            f"No external RxNorm or OpenFDA label found for '{cleaned}'.",
        )

    if rxcui and fda_data:
        source = "openfda_rxnorm"
    elif fda_data:
        source = "openfda"
    else:
        source = "rxnorm"

    payload: dict[str, Any] = {
        "query": cleaned,
        "drug_key": drug_key,
        "source": source,
        "cached": False,
        "rxcui": rxcui,
        "generic_name": (fda_data or {}).get("generic_name") or rx_generic or drug_key,
        "brand_names": (fda_data or {}).get("brand_names", []),
        "pharm_class": (fda_data or {}).get("pharm_class", []),
        "allergen_groups": [],
        "boxed_warning": (fda_data or {}).get("boxed_warning", []),
        "contraindications": (fda_data or {}).get("contraindications", []),
        "drug_interactions": (fda_data or {}).get("drug_interactions", []),
        "warnings": (fda_data or {}).get("warnings", []),
    }
    _write_cache(drug_key, payload)
    return payload
