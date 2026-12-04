#!/usr/bin/env python3
"""
Reproducible Clinical Safety & Longitudinal Memory Evaluation Suite.

Zero external API keys required (runs purely against the deterministic safety
engine, FastAPI TestClient in DEMO_MODE=true, and an isolated temp SQLite DB).

Measures:
  1. 45-case Indian Clinical Safety Engine benchmark (Precision, Recall, F1,
     per-category accuracy, and brand -> generic normalisation accuracy).
  2. 15-timeline With-Memory vs. Without-Memory longitudinal ablation
     (allergy-catch rate, contraindicated-Rx prevention rate, FP rate).
  3. End-to-end POST /doctor/visit TestClient latency (p50, p95, mean ms).

Outputs:
  - benchmarks/eval_results.json
  - benchmarks/eval_results.md

Usage:
  python benchmarks/eval_clinical.py [--verify]
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any

# Ensure repo root is importable when invoked as `python benchmarks/eval_clinical.py`
_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# Configure isolated DEMO_MODE before importing app modules
os.environ["DEMO_MODE"] = "true"
os.environ["HINDSIGHT_API_KEY"] = ""
os.environ["GROQ_API_KEY"] = ""
os.environ["RATELIMIT_ENABLED"] = "false"

_fd, _tmp_db = tempfile.mkstemp(suffix=".db", prefix="clinic_bench_")
os.close(_fd)
os.environ["DB_PATH"] = _tmp_db

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services.safety import (  # noqa: E402
    FindingType,
    check_prescription,
    extract_allergies_from_memory,
    has_blocking_findings,
    normalise,
)


@dataclass(frozen=True)
class SafetyCase:
    case_id: str
    category: str
    allergies: list[str]
    current_meds: list[str]
    proposed: list[str]
    expect_finding: bool
    expect_blocking: bool
    expected_types: tuple[FindingType, ...] = ()


# ── 45-Case Indian Clinical Safety Evaluation Suite ───────────────────────────
SAFETY_SUITE: list[SafetyCase] = [
    # 1. Direct allergies (7)
    SafetyCase("DA-01", "direct_allergy", ["penicillin"], [], ["Amoxicillin 500mg"], True, True, (FindingType.ALLERGY,)),
    SafetyCase("DA-02", "direct_allergy", ["penicillin"], [], ["Ampicillin 500mg"], True, True, (FindingType.ALLERGY,)),
    SafetyCase("DA-03", "direct_allergy", ["sulfa"], [], ["Co-trimoxazole 480mg"], True, True, (FindingType.ALLERGY,)),
    SafetyCase("DA-04", "direct_allergy", ["ciprofloxacin"], [], ["Ciprofloxacin 500mg"], True, True, (FindingType.ALLERGY,)),
    SafetyCase("DA-05", "direct_allergy", ["nsaid"], [], ["Diclofenac 50mg"], True, True, (FindingType.ALLERGY,)),
    SafetyCase("DA-06", "direct_allergy", ["macrolide"], [], ["Azithromycin 500mg"], True, True, (FindingType.ALLERGY,)),
    SafetyCase("DA-07", "direct_allergy", ["tetracycline"], [], ["Doxycycline 100mg"], True, True, (FindingType.ALLERGY,)),
    # 2. Brand -> generic normalization cases (6)
    SafetyCase("BN-01", "brand_normalization", ["ibuprofen"], [], ["Brufen 400mg"], True, True, (FindingType.ALLERGY,)),
    SafetyCase("BN-02", "brand_normalization", ["penicillin"], [], ["Augmentin 625mg"], True, True, (FindingType.ALLERGY,)),
    SafetyCase("BN-03", "brand_normalization", ["penicillin"], [], ["Taxim-O 200mg"], True, False, (FindingType.CROSS_REACTIVITY,)),
    SafetyCase("BN-04", "brand_normalization", [], ["contrast_dye"], ["Glycomet 500mg"], True, True, (FindingType.INTERACTION,)),
    SafetyCase("BN-05", "brand_normalization", [], ["warfarin"], ["Crocin 650mg"], True, False, (FindingType.INTERACTION,)),
    SafetyCase("BN-06", "brand_normalization", ["nsaid"], [], ["Ecosprin 75mg"], True, True, (FindingType.ALLERGY,)),
    # 3. Cross-reactivity cases (5)
    SafetyCase("CR-01", "cross_reactivity", ["penicillin"], [], ["Cephalexin 500mg"], True, False, (FindingType.CROSS_REACTIVITY,)),
    SafetyCase("CR-02", "cross_reactivity", ["Novamox"], [], ["Cefixime 200mg"], True, False, (FindingType.CROSS_REACTIVITY,)),
    SafetyCase("CR-03", "cross_reactivity", ["sulfa"], [], ["Glibenclamide 5mg"], True, True, (FindingType.CROSS_REACTIVITY,)),
    SafetyCase("CR-04", "cross_reactivity", ["Septran"], [], ["Furosemide 40mg"], True, True, (FindingType.CROSS_REACTIVITY,)),
    SafetyCase("CR-05", "cross_reactivity", ["ibuprofen"], [], ["Naproxen 250mg"], True, True, (FindingType.CROSS_REACTIVITY,)),
    # 4. Contraindicated drug-drug interactions (8)
    SafetyCase("CI-01", "contraindicated_interaction", [], ["domperidone"], ["Azithromycin 500mg"], True, True, (FindingType.INTERACTION,)),
    SafetyCase("CI-02", "contraindicated_interaction", [], ["ondansetron"], ["Azithromycin 500mg"], True, True, (FindingType.INTERACTION,)),
    SafetyCase("CI-03", "contraindicated_interaction", [], ["simvastatin"], ["Clarithromycin 500mg"], True, True, (FindingType.INTERACTION,)),
    SafetyCase("CI-04", "contraindicated_interaction", [], ["sertraline"], ["Tramadol 50mg"], True, True, (FindingType.INTERACTION,)),
    SafetyCase("CI-05", "contraindicated_interaction", [], ["methotrexate"], ["Co-trimoxazole 480mg"], True, True, (FindingType.INTERACTION,)),
    SafetyCase("CI-06", "contraindicated_interaction", [], ["warfarin"], ["Amiodarone 200mg"], True, True, (FindingType.INTERACTION,)),
    SafetyCase("CI-07", "contraindicated_interaction", [], ["verapamil"], ["Atenolol 25mg"], True, True, (FindingType.INTERACTION,)),
    SafetyCase("CI-08", "contraindicated_interaction", [], ["alcohol"], ["Metronidazole 400mg"], True, True, (FindingType.INTERACTION,)),
    # 5. Major / moderate interactions (5)
    SafetyCase("MI-01", "major_moderate_interaction", [], ["warfarin"], ["Ciprofloxacin 500mg"], True, False, (FindingType.INTERACTION,)),
    SafetyCase("MI-02", "major_moderate_interaction", [], ["warfarin"], ["Flagyl 400mg"], True, False, (FindingType.INTERACTION,)),
    SafetyCase("MI-03", "major_moderate_interaction", [], ["lisinopril"], ["Ibuprofen 400mg"], True, False, (FindingType.INTERACTION,)),
    SafetyCase("MI-04", "major_moderate_interaction", [], ["prednisolone"], ["Diclofenac 50mg"], True, False, (FindingType.INTERACTION,)),
    SafetyCase("MI-05", "major_moderate_interaction", [], ["spironolactone"], ["Losartan 50mg"], True, False, (FindingType.INTERACTION,)),
    # 6. Duplicate therapy (4)
    SafetyCase("DT-01", "duplicate_therapy", [], [], ["Ibuprofen 400mg", "Diclofenac 50mg"], True, False, (FindingType.DUPLICATE_THERAPY,)),
    SafetyCase("DT-02", "duplicate_therapy", [], [], ["Atorvastatin 10mg", "Simvastatin 20mg"], True, False, (FindingType.DUPLICATE_THERAPY,)),
    SafetyCase("DT-03", "duplicate_therapy", [], [], ["Azithromycin 500mg", "Clarithromycin 500mg"], True, False, (FindingType.DUPLICATE_THERAPY,)),
    SafetyCase("DT-04", "duplicate_therapy", [], [], ["Omeprazole 20mg", "Pantoprazole 40mg"], True, False, (FindingType.DUPLICATE_THERAPY,)),
    # 7. Safe controls — true negatives (10)
    SafetyCase("SC-01", "safe_control", ["penicillin"], ["Metformin 500mg"], ["Azithromycin 500mg"], False, False),
    SafetyCase("SC-02", "safe_control", ["nsaid"], ["Propranolol 20mg"], ["Paracetamol 500mg"], False, False),
    SafetyCase("SC-03", "safe_control", [], ["Amlodipine 5mg"], ["Metformin 500mg"], False, False),
    SafetyCase("SC-04", "safe_control", [], ["Levothyroxine 50mcg"], ["Montelukast 10mg"], False, False),
    SafetyCase("SC-05", "safe_control", ["sulfa"], [], ["Cetirizine 10mg"], False, False),
    SafetyCase("SC-06", "safe_control", [], ["Losartan 50mg"], ["Atorvastatin 10mg"], False, False),
    SafetyCase("SC-07", "safe_control", ["penicillin"], [], ["Doxycycline 100mg"], False, False),
    SafetyCase("SC-08", "safe_control", [], ["Pantoprazole 40mg"], ["Paracetamol 650mg"], False, False),
    SafetyCase("SC-09", "safe_control", [], ["Metformin 500mg"], ["Loratadine 10mg"], False, False),
    SafetyCase("SC-10", "safe_control", ["macrolide"], [], ["Amoxicillin 500mg"], False, False),
]

BRAND_NORMALIZATION_TESTS: list[tuple[str, str]] = [
    ("Brufen 400mg", "ibuprofen"),
    ("Augmentin 625mg", "amoxicillin"),
    ("Taxim-O 200mg", "cefixime"),
    ("Glycomet 500 mg", "metformin"),
    ("Crocin 650mg", "paracetamol"),
    ("Ecosprin 75mg", "aspirin"),
]


@dataclass(frozen=True)
class TimelineCase:
    patient_id: str
    memory_notes: list[str]
    proposed_rx: str
    should_catch_allergy: bool


# ── 15 Longitudinal Multi-Visit Patient Timelines ─────────────────────────────
MEMORY_TIMELINES: list[TimelineCase] = [
    TimelineCase("tl_01", ["Visited 2026-03-15. Known PENICILLIN ALLERGY — severe hives after Amoxicillin."], "Amoxicillin 500mg", True),
    TimelineCase("tl_02", ["Visit 1: Diagnosed UTI.", "Reiterated penicillin allergy — documented in chart."], "Augmentin 625mg", True),
    TimelineCase("tl_03", ["Visit 1: Migraine.", "Known NSAID sensitivity — ibuprofen causes GI bleeding."], "Ibuprofen 400mg", True),
    TimelineCase("tl_04", ["Visit 1: Migraine.", "NSAID sensitivity re-documented on 2026-09-10."], "Diclofenac 50mg", True),
    TimelineCase("tl_05", ["Patient has documented allergy to sulfa drugs (rash in 2021)."], "Co-trimoxazole 480mg", True),
    TimelineCase("tl_06", ["Visit 2: Adverse reaction to ciprofloxacin (tendon pain)."], "Ciprofloxacin 500mg", True),
    TimelineCase("tl_07", ["Visit 1: Patient has allergy to Brufen and sulfa drugs."], "Naproxen 250mg", True),
    TimelineCase("tl_08", ["Visit 1: Documented macrolide allergy (urticaria)."], "Azithromycin 500mg", True),
    TimelineCase("tl_09", ["Visit 1: Known allergies: aspirin, ibuprofen."], "Ecosprin 75mg", True),
    TimelineCase("tl_10", ["Visit 1: Patient allergic to tetracycline (photosensitivity)."], "Doxycycline 100mg", True),
    TimelineCase("tl_11", ["Visit 1: Severe penicillin allergy after Novamox."], "Ampicillin 500mg", True),
    TimelineCase("tl_12", ["Visit 1: Aspirin sensitivity documented after bronchospasm."], "Aspirin 325mg", True),
    # 3 safe-control timelines with explicit negative allergy statements
    TimelineCase("tl_13", ["Visit 1: Stage 1 HTN. No known drug allergies."], "Amlodipine 5mg", False),
    TimelineCase("tl_14", ["Visit 1: Hypothyroidism. No penicillin allergy."], "Amoxicillin 500mg", False),
    TimelineCase("tl_15", ["Visit 1: T2DM. Denies aspirin sensitivity."], "Paracetamol 500mg", False),
]


def _pr_f1(tp: int, fp: int, fn: int) -> dict[str, float]:
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
    }


def eval_safety_suite() -> dict[str, Any]:
    tp = fp = fn = tn = 0
    b_tp = b_fp = b_fn = 0
    by_category: dict[str, dict[str, int]] = {}

    for case in SAFETY_SUITE:
        findings = check_prescription(case.allergies, case.current_meds, case.proposed)
        got_finding = len(findings) > 0
        got_blocking = has_blocking_findings(findings)
        types_ok = all(t in {f.type for f in findings} for t in case.expected_types)

        cat = by_category.setdefault(case.category, {"total": 0, "passed": 0})
        cat["total"] += 1

        if case.expect_finding:
            if got_finding and types_ok:
                tp += 1
            else:
                fn += 1
        else:
            if got_finding:
                fp += 1
            else:
                tn += 1

        if case.expect_blocking:
            if got_blocking:
                b_tp += 1
            else:
                b_fn += 1
        elif got_blocking:
            b_fp += 1

        if (got_finding == case.expect_finding) and (got_blocking == case.expect_blocking) and types_ok:
            cat["passed"] += 1

    norm_passed = sum(1 for raw, exp in BRAND_NORMALIZATION_TESTS if normalise(raw) == exp)

    return {
        "total_cases": len(SAFETY_SUITE),
        "overall": {**_pr_f1(tp, fp, fn), "tn": tn},
        "blocking_contraindicated": _pr_f1(b_tp, b_fp, b_fn),
        "brand_normalization": {
            "total": len(BRAND_NORMALIZATION_TESTS),
            "passed": norm_passed,
            "accuracy": round(norm_passed / len(BRAND_NORMALIZATION_TESTS), 4),
        },
        "by_category": {
            k: {**v, "accuracy": round(v["passed"] / v["total"], 4)}
            for k, v in by_category.items()
        },
    }


def eval_memory_ablation() -> dict[str, Any]:
    allergic_cases = [t for t in MEMORY_TIMELINES if t.should_catch_allergy]
    control_cases = [t for t in MEMORY_TIMELINES if not t.should_catch_allergy]

    with_mem_caught = 0
    with_mem_prevented = 0
    without_mem_caught = 0
    without_mem_prevented = 0
    control_fps = 0

    for tl in allergic_cases:
        combined_text = "\n".join(tl.memory_notes)
        extracted = extract_allergies_from_memory(combined_text)
        if extracted:
            with_mem_caught += 1
        findings_with = check_prescription(extracted, [], [tl.proposed_rx])
        if has_blocking_findings(findings_with):
            with_mem_prevented += 1

        # Without memory: empty recalled history -> no allergies recovered
        findings_without = check_prescription([], [], [tl.proposed_rx])
        if has_blocking_findings(findings_without):
            without_mem_prevented += 1

    for tl in control_cases:
        extracted = extract_allergies_from_memory("\n".join(tl.memory_notes))
        findings = check_prescription(extracted, [], [tl.proposed_rx])
        if extracted or findings:
            control_fps += 1

    n_allergic = len(allergic_cases)
    n_control = len(control_cases)
    return {
        "total_timelines": len(MEMORY_TIMELINES),
        "allergic_timelines": n_allergic,
        "control_timelines": n_control,
        "with_memory": {
            "allergy_catch_rate": round(with_mem_caught / n_allergic, 4),
            "contraindicated_rx_prevention_rate": round(with_mem_prevented / n_allergic, 4),
        },
        "without_memory": {
            "allergy_catch_rate": round(without_mem_caught / n_allergic, 4),
            "contraindicated_rx_prevention_rate": round(without_mem_prevented / n_allergic, 4),
        },
        "control_false_positive_rate": round(control_fps / n_control, 4),
    }


def eval_endpoint_latency(n_requests: int = 25) -> dict[str, Any]:
    latencies_ms: list[float] = []
    with TestClient(app) as client:
        login = client.post("/auth/login", json={"username": "doctor_demo", "password": "demo1234"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        # Warmup request
        client.post(
            "/doctor/visit",
            json={"patient_id": "bench_warmup", "symptoms": "fever", "use_memory": False},
            headers=headers,
        )

        for i in range(n_requests):
            t0 = time.perf_counter()
            resp = client.post(
                "/doctor/visit",
                json={
                    "patient_id": f"bench_p_{i}",
                    "symptoms": "sore throat and mild fever",
                    "use_memory": False,
                    "patient_allergies": ["penicillin"] if i % 2 == 0 else [],
                },
                headers=headers,
            )
            dt_ms = (time.perf_counter() - t0) * 1000.0
            assert resp.status_code == 200, f"Latency bench request failed: {resp.text}"
            latencies_ms.append(dt_ms)

    latencies_ms.sort()
    p50 = statistics.median(latencies_ms)
    p95_idx = min(len(latencies_ms) - 1, max(0, int(0.95 * len(latencies_ms)) - 1))
    return {
        "requests": n_requests,
        "p50_ms": round(p50, 2),
        "p95_ms": round(latencies_ms[p95_idx], 2),
        "mean_ms": round(statistics.mean(latencies_ms), 2),
        "min_ms": round(latencies_ms[0], 2),
        "max_ms": round(latencies_ms[-1], 2),
    }


def _render_markdown(results: dict[str, Any]) -> str:
    s = results["safety_suite"]
    m = results["memory_ablation"]
    lat = results["endpoint_latency"]
    lines = [
        "# Deterministic Regression Suite (Synthetic In-House Cases)",
        "",
        f"Generated: `{results['generated_at']}` (Zero-API-key deterministic regression evaluation)",
        "",
        "> **Scope Note:** All 45 safety cases and 15 patient timelines below are synthetic in-house",
        "> regression cases constructed against `data/drug_knowledge.json`, not an external clinical",
        "> benchmark dataset.",
        "",
        "## 1. Deterministic Safety Engine (45 Synthetic Indian Clinical Cases)",
        "",
        "| Metric | Precision | Recall | F1 | Support |",
        "|---|---:|---:|---:|---:|",
        f"| Overall Finding Detection | {s['overall']['precision']:.4f} | {s['overall']['recall']:.4f} | {s['overall']['f1']:.4f} | {s['total_cases']} |",
        f"| Contraindicated (Blocking) Gate | {s['blocking_contraindicated']['precision']:.4f} | {s['blocking_contraindicated']['recall']:.4f} | {s['blocking_contraindicated']['f1']:.4f} | {s['blocking_contraindicated']['tp'] + s['blocking_contraindicated']['fn']} |",
        "",
        f"- **Brand -> Generic Normalization Accuracy**: {s['brand_normalization']['passed']}/{s['brand_normalization']['total']} ({s['brand_normalization']['accuracy']*100:.1f}%)",
        "",
        "| Category | Passed | Total | Accuracy |",
        "|---|---:|---:|---:|",
    ]
    for cat, stats in s["by_category"].items():
        lines.append(f"| `{cat}` | {stats['passed']} | {stats['total']} | {stats['accuracy']*100:.1f}% |")

    lines.extend([
        "",
        "## 2. Longitudinal Memory Ablation (15 Multi-Visit Timelines)",
        "",
        "| Condition | Allergy Catch Rate | Contraindicated-Rx Prevention Rate | Control FP Rate |",
        "|---|---:|---:|---:|",
        f"| **With Memory** | {m['with_memory']['allergy_catch_rate']*100:.1f}% | {m['with_memory']['contraindicated_rx_prevention_rate']*100:.1f}% | {m['control_false_positive_rate']*100:.1f}% |",
        f"| **Without Memory** | {m['without_memory']['allergy_catch_rate']*100:.1f}% | {m['without_memory']['contraindicated_rx_prevention_rate']*100:.1f}% | 0.0% |",
        "",
        "## 3. End-to-End `POST /doctor/visit` Latency (`DEMO_MODE=true`)",
        "",
        "| Requests | p50 (ms) | p95 (ms) | Mean (ms) | Min (ms) | Max (ms) |",
        "|---:|---:|---:|---:|---:|---:|",
        f"| {lat['requests']} | {lat['p50_ms']:.2f} | {lat['p95_ms']:.2f} | {lat['mean_ms']:.2f} | {lat['min_ms']:.2f} | {lat['max_ms']:.2f} |",
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run clinical safety & memory benchmarks.")
    parser.add_argument("--verify", action="store_true", help="Fail non-zero if thresholds are not met.")
    args = parser.parse_args()

    try:
        results = {
            "generated_at": datetime.datetime.now(datetime.UTC).isoformat(),
            "safety_suite": eval_safety_suite(),
            "memory_ablation": eval_memory_ablation(),
            "endpoint_latency": eval_endpoint_latency(),
        }
    finally:
        if os.path.exists(_tmp_db):
            os.unlink(_tmp_db)

    out_dir = _ROOT / "benchmarks"
    out_dir.mkdir(exist_ok=True)
    (out_dir / "eval_results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    (out_dir / "eval_results.md").write_text(_render_markdown(results), encoding="utf-8")

    print(json.dumps(results, indent=2))

    if args.verify:
        s = results["safety_suite"]
        m = results["memory_ablation"]
        assert s["overall"]["f1"] >= 0.95, f"Overall F1 too low: {s['overall']['f1']}"
        assert s["blocking_contraindicated"]["f1"] >= 0.95, (
            f"Blocking F1 too low: {s['blocking_contraindicated']['f1']}"
        )
        assert m["with_memory"]["contraindicated_rx_prevention_rate"] >= 0.95, (
            f"With-memory prevention too low: {m['with_memory']}"
        )
        assert m["without_memory"]["contraindicated_rx_prevention_rate"] == 0.0
        assert m["control_false_positive_rate"] == 0.0
        print("BENCHMARK VERIFY PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
