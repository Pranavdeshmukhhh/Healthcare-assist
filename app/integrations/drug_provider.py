"""NIH RxNorm + OpenFDA drug lookup provider with circuit breaker and retries."""
from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from app.integrations.base import (
    CircuitBreaker,
    InvalidProviderResponse,
    ProviderTimeout,
    ProviderUnavailable,
    retry_async,
)

log = logging.getLogger("clinic.integrations.drug")

_HTTP_TIMEOUT_S = 4.0
_RXNAV_BASE = "https://rxnav.nlm.nih.gov/REST"
_OPENFDA_LABEL_URL = "https://api.fda.gov/drug/label.json"


def _truncate_bullets(raw_sections: Any, max_items: int = 3, max_chars: int = 240) -> list[str]:
    """Convert OpenFDA text arrays into concise, single-line bullet strings."""
    if not raw_sections:
        return []
    items = raw_sections if isinstance(raw_sections, list) else [str(raw_sections)]
    bullets: list[str] = []
    for raw in items:
        cleaned = re.sub(r"\s+", " ", str(raw)).strip()
        if not cleaned:
            continue
        if len(cleaned) > max_chars:
            cleaned = cleaned[: max_chars - 3].rstrip() + "..."
        bullets.append(cleaned)
        if len(bullets) >= max_items:
            break
    return bullets


async def _query_rxnorm(client: httpx.AsyncClient, drug_name: str) -> tuple[str | None, str | None]:
    resp = await client.get(
        f"{_RXNAV_BASE}/rxcui.json",
        params={"name": drug_name, "search": "2"},
    )
    if resp.status_code >= 500:
        raise ProviderUnavailable(f"RxNorm HTTP {resp.status_code}")
    if resp.status_code != 200:
        return None, None
    data = resp.json()
    if not isinstance(data, dict):
        raise InvalidProviderResponse("RxNorm response is not a JSON object")
    ids = data.get("idGroup", {}).get("rxnormId") or []
    if not ids:
        return None, None
    rxcui = str(ids[0])

    prop_resp = await client.get(f"{_RXNAV_BASE}/rxcui/{rxcui}/properties.json")
    if prop_resp.status_code != 200:
        return rxcui, None
    props = prop_resp.json().get("properties", {})
    official_name = props.get("name")
    return rxcui, str(official_name) if official_name else None


async def _query_openfda(client: httpx.AsyncClient, query_name: str) -> dict[str, Any] | None:
    safe_q = re.sub(r'["\\]', "", query_name).strip()
    if not safe_q:
        return None
    resp = await client.get(
        _OPENFDA_LABEL_URL,
        params={
            "search": f'openfda.generic_name:"{safe_q}" OR openfda.brand_name:"{safe_q}"',
            "limit": "1",
        },
    )
    if resp.status_code >= 500:
        raise ProviderUnavailable(f"OpenFDA HTTP {resp.status_code}")
    if resp.status_code != 200:
        return None
    payload = resp.json()
    if not isinstance(payload, dict):
        raise InvalidProviderResponse("OpenFDA response is not a JSON object")
    results = payload.get("results") or []
    if not results or not isinstance(results[0], dict):
        return None
    label = results[0]
    openfda = label.get("openfda") or {}
    generic_names = openfda.get("generic_name") or []
    brand_names = openfda.get("brand_name") or []
    pharm_class = openfda.get("pharm_class_epc") or openfda.get("pharm_class_moa") or []
    return {
        "generic_name": generic_names[0] if generic_names else None,
        "brand_names": [str(b) for b in brand_names[:5]],
        "pharm_class": [str(c) for c in pharm_class[:3]],
        "boxed_warning": _truncate_bullets(label.get("boxed_warning")),
        "contraindications": _truncate_bullets(label.get("contraindications")),
        "drug_interactions": _truncate_bullets(label.get("drug_interactions")),
        "warnings": _truncate_bullets(label.get("warnings") or label.get("warnings_and_cautions")),
    }


class RxNormOpenFDAProvider:
    def __init__(self) -> None:
        self.breaker = CircuitBreaker("drug_lookup", failure_threshold=5, recovery_timeout_s=30.0)

    async def fetch_external(
        self,
        drug_key: str,
        *,
        client_cls: type[httpx.AsyncClient] = httpx.AsyncClient,
    ) -> dict[str, Any]:
        self.breaker.before_call()

        async def _call() -> dict[str, Any]:
            rxcui: str | None = None
            rx_generic: str | None = None
            fda_data: dict[str, Any] | None = None
            try:
                async with client_cls(timeout=_HTTP_TIMEOUT_S) as client:
                    try:
                        rxcui, rx_generic = await _query_rxnorm(client, drug_key)
                    except httpx.TimeoutException as exc:
                        raise ProviderTimeout("RxNorm lookup timed out") from exc
                    except httpx.HTTPError as exc:
                        raise ProviderUnavailable(f"RxNorm HTTP error: {type(exc).__name__}") from exc

                    fda_query = rx_generic or drug_key
                    try:
                        fda_data = await _query_openfda(client, fda_query)
                    except httpx.TimeoutException as exc:
                        raise ProviderTimeout("OpenFDA lookup timed out") from exc
                    except httpx.HTTPError as exc:
                        raise ProviderUnavailable(f"OpenFDA HTTP error: {type(exc).__name__}") from exc
            except (ProviderTimeout, ProviderUnavailable, InvalidProviderResponse):
                raise
            except ValueError as exc:
                raise InvalidProviderResponse("Malformed JSON from external drug API") from exc

            return {
                "rxcui": rxcui,
                "rx_generic": rx_generic,
                "fda_data": fda_data,
            }

        try:
            res = await retry_async(_call, max_attempts=2)
            self.breaker.record_success()
            return res
        except Exception:
            self.breaker.record_failure()
            raise


drug_lookup_provider = RxNormOpenFDAProvider()
