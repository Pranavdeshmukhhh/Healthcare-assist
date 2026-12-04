# Deterministic Regression Suite (Synthetic In-House Cases)

Generated: `2026-12-04T13:20:50.106108+00:00` (Zero-API-key deterministic regression evaluation)

> **Scope Note:** All 45 safety cases and 15 patient timelines below are synthetic in-house
> regression cases constructed against `data/drug_knowledge.json`, not an external clinical
> benchmark dataset.

## 1. Deterministic Safety Engine (45 Synthetic Indian Clinical Cases)

| Metric | Precision | Recall | F1 | Support |
|---|---:|---:|---:|---:|
| Overall Finding Detection | 1.0000 | 1.0000 | 1.0000 | 45 |
| Contraindicated (Blocking) Gate | 1.0000 | 1.0000 | 1.0000 | 22 |

- **Brand -> Generic Normalization Accuracy**: 6/6 (100.0%)

| Category | Passed | Total | Accuracy |
|---|---:|---:|---:|
| `direct_allergy` | 7 | 7 | 100.0% |
| `brand_normalization` | 6 | 6 | 100.0% |
| `cross_reactivity` | 5 | 5 | 100.0% |
| `contraindicated_interaction` | 8 | 8 | 100.0% |
| `major_moderate_interaction` | 5 | 5 | 100.0% |
| `duplicate_therapy` | 4 | 4 | 100.0% |
| `safe_control` | 10 | 10 | 100.0% |

## 2. Longitudinal Memory Ablation (15 Multi-Visit Timelines)

| Condition | Allergy Catch Rate | Contraindicated-Rx Prevention Rate | Control FP Rate |
|---|---:|---:|---:|
| **With Memory** | 100.0% | 100.0% | 0.0% |
| **Without Memory** | 0.0% | 0.0% | 0.0% |

## 3. End-to-End `POST /doctor/visit` Latency (`DEMO_MODE=true`)

| Requests | p50 (ms) | p95 (ms) | Mean (ms) | Min (ms) | Max (ms) |
|---:|---:|---:|---:|---:|---:|
| 25 | 47.52 | 54.77 | 57.90 | 41.39 | 271.74 |
