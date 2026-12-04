"""Tests for app/services/drug_lookup.py, GET /medicines/lookup, and NOT_IN_KB enrichment."""
import httpx
import pytest

from app.config import settings
from app.services.drug_lookup import lookup_drug_online


def _mock_async_client(handler):
    """Build a fake httpx.AsyncClient factory backed by httpx.MockTransport."""
    transport = httpx.MockTransport(handler)

    class _MockAsyncClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    return _MockAsyncClient


@pytest.mark.asyncio
async def test_local_kb_hit_makes_no_network_calls(monkeypatch):
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    monkeypatch.setattr("app.services.drug_lookup.httpx.AsyncClient", _mock_async_client(handler))
    res = await lookup_drug_online("Brufen 400mg")

    assert called is False
    assert res["source"] == "local_kb"
    assert res["cached"] is False
    assert res["generic_name"] == "ibuprofen"
    assert "Brufen" in res["brand_names"]


@pytest.mark.asyncio
async def test_rxnorm_openfda_live_fetch_and_sqlite_cache_hit(monkeypatch):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "rxnav.nlm.nih.gov" in url and "rxcui.json" in url:
            return httpx.Response(200, json={"idGroup": {"rxnormId": ["1049502"]}})
        if "rxnav.nlm.nih.gov" in url and "properties.json" in url:
            return httpx.Response(200, json={"properties": {"name": "apixaban"}})
        if "api.fda.gov" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "openfda": {
                                "generic_name": ["APIXABAN"],
                                "brand_name": ["ELIQUIS"],
                                "pharm_class_epc": ["Factor Xa Inhibitor [EPC]"],
                            },
                            "boxed_warning": ["Premature discontinuation increases thrombotic risk."],
                            "contraindications": ["Active pathological bleeding."],
                            "drug_interactions": ["Strong dual inhibitors of CYP3A4 and P-gp."],
                            "warnings": ["Increased risk of bleeding."],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(settings, "LIVE_DRUG_LOOKUP", True)
    monkeypatch.setattr("app.services.drug_lookup.httpx.AsyncClient", _mock_async_client(handler))

    # First call hits RxNorm + OpenFDA
    first = await lookup_drug_online("Eliquis 5mg")
    assert first["source"] == "openfda_rxnorm"
    assert first["cached"] is False
    assert first["rxcui"] == "1049502"
    assert first["generic_name"] == "APIXABAN"
    assert "ELIQUIS" in first["brand_names"]
    assert first["boxed_warning"]
    assert first["contraindications"]
    assert len(calls) == 3

    # Second call hits SQLite drug_cache with zero additional HTTP calls
    second = await lookup_drug_online("Eliquis 5mg")
    assert second["source"] == "openfda_rxnorm"
    assert second["cached"] is True
    assert second["rxcui"] == "1049502"
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_timeout_degrades_gracefully(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated network timeout", request=request)

    monkeypatch.setattr(settings, "LIVE_DRUG_LOOKUP", True)
    monkeypatch.setattr("app.services.drug_lookup.httpx.AsyncClient", _mock_async_client(handler))

    res = await lookup_drug_online("totally_novel_drug_999")
    assert res["source"] == "unavailable"
    assert res["cached"] is False
    assert res["boxed_warning"] == []


def test_medicines_lookup_endpoint_and_rbac(
    client, doctor_headers, pharmacist_headers, owner_headers
):
    unauth = client.get("/medicines/lookup?name=Crocin")
    assert unauth.status_code == 401

    for headers in (doctor_headers, pharmacist_headers, owner_headers):
        resp = client.get("/medicines/lookup?name=Crocin", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["source"] == "local_kb"
        assert body["generic_name"] == "paracetamol"


def test_doctor_visit_not_in_kb_attaches_external_drug_info(
    client, doctor_headers, monkeypatch
):
    # Force LLM to propose a drug absent from data/drug_knowledge.json
    monkeypatch.setattr(
        "app.routers.doctor.groq_chat",
        lambda _sys, _usr: (
            '{"alert": "", "summary": "Anticoagulation review.", '
            '"prescription": [{"drug": "Rivaroxaban 20mg", "dose": "20mg", "frequency": "OD", "duration": "30 days"}], '
            '"memory_used": [], "advice": [], "follow_up": "2 weeks"}'
        ),
    )

    async def fake_lookup(name: str, *, allow_network: bool = True):
        return {
            "query": name,
            "drug_key": "rivaroxaban",
            "source": "openfda_rxnorm",
            "cached": False,
            "rxcui": "1114195",
            "generic_name": "RIVAROXABAN",
            "brand_names": ["XARELTO"],
            "pharm_class": ["Factor Xa Inhibitor [EPC]"],
            "allergen_groups": [],
            "boxed_warning": ["Spinal/epidural hematoma risk."],
            "contraindications": ["Active pathological bleeding."],
            "drug_interactions": ["Combined P-gp and strong CYP3A4 inhibitors."],
            "warnings": ["Risk of bleeding."],
        }

    monkeypatch.setattr("app.routers.doctor.lookup_drug_online", fake_lookup)

    resp = client.post(
        "/doctor/visit",
        json={"patient_id": "test_not_in_kb_enrich", "symptoms": "DVT follow-up", "use_memory": False},
        headers=doctor_headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert any(f["type"] == "not_in_kb" for f in data["safety_findings"])
    assert data["external_drug_info"] is not None
    assert data["external_drug_info"]["source"] == "openfda_rxnorm"
    assert data["external_drug_info"]["rxcui"] == "1114195"
