"""
Concurrency proof tests for PatientProfile lost-update elimination.

Verifies:
  1. 60 concurrent threads adding distinct allergies + current meds (plus case-variant
     duplicates) to the same patient converge with ZERO lost updates and ZERO duplicates.
  2. Rollback inside an in-flight profile upsert leaves zero partial state.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from app.infrastructure.unit_of_work import UnitOfWork


def test_60_concurrent_profile_upserts_zero_lost_updates(client):
    pid = "conc_profile_lost_update_p1"
    n_workers = 60

    def _update(idx: int) -> None:
        allergies = [f"Allergen_{idx:02d}"]
        meds = [f"ConcurrentMed_{idx:02d} 10mg"]
        if idx % 5 == 0:
            allergies.append("penicillin")
            meds.append("Metformin 500mg")
        elif idx % 5 == 1:
            allergies.append("PENICILLIN")
            meds.append("metformin 500mg")

        with UnitOfWork(immediate_write=True) as uow:
            uow.patients.upsert_profile(pid, allergies, meds)
            uow.commit()

    with ThreadPoolExecutor(max_workers=20) as pool:
        list(pool.map(_update, range(n_workers)))

    with UnitOfWork() as uow:
        final_allergies, final_meds = uow.patients.get_profile(pid)

    lower_allergies = [a.lower() for a in final_allergies]
    lower_meds = [m.lower() for m in final_meds]

    # Zero duplicates (case-insensitive)
    assert len(lower_allergies) == len(set(lower_allergies))
    assert len(lower_meds) == len(set(lower_meds))

    # Zero lost updates: every single worker's distinct entry must be present
    for idx in range(n_workers):
        assert f"allergen_{idx:02d}" in lower_allergies, f"Lost Allergen_{idx:02d}"
        assert f"concurrentmed_{idx:02d} 10mg" in lower_meds, f"Lost ConcurrentMed_{idx:02d}"
    assert "penicillin" in lower_allergies
    assert "metformin 500mg" in lower_meds


def test_profile_upsert_rollback_leaves_zero_partial_state(client):
    pid = "conc_profile_rollback_p1"
    with UnitOfWork(immediate_write=True) as uow:
        uow.patients.upsert_profile(pid, ["sulfa"], ["Lisinopril 5mg"])
        uow.commit()

    with pytest.raises(RuntimeError, match="forced failure"):
        with UnitOfWork(immediate_write=True) as uow:
            uow.patients.upsert_profile(pid, ["aspirin"], ["Warfarin 5mg"])
            raise RuntimeError("forced failure")

    with UnitOfWork() as uow:
        allergies, meds = uow.patients.get_profile(pid)
    assert allergies == ["sulfa"]
    assert meds == ["Lisinopril 5mg"]
