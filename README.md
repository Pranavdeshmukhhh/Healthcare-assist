# Healthcare-assist

[![CI](https://github.com/Pranavdeshmukhhh/Healthcare-assist/actions/workflows/ci.yml/badge.svg)](https://github.com/Pranavdeshmukhhh/Healthcare-assist/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Multi-tenant FastAPI + PostgreSQL 16 clinical decision-support and pharmacy backend enforcing Row-Level Security (`NOSUPERUSER NOBYPASSRLS`), deterministic allergy/interaction safety gates, `Idempotency-Key` `409` guards, fenced `SKIP LOCKED` outbox dispatch, and SHA-256 hash-chained audit logs.

## 15-Second TL;DR

| Axis | Verified Result (`benchmarks/eval_results.json`) |
| :--- | :--- |
| **45-Case Synthetic Clinical Safety Suite** | **`1.0000` F1** overall (`1.0000` P/R, `35 TP / 10 TN / 0 FP / 0 FN`) and **`1.0000` F1** on `22/22` contraindicated blocking gates (`6/6` brand normalization) |
| **15-Timeline Memory Ablation** | **`100.0%`** allergy catch & contraindicated-Rx prevention with memory vs **`0.0% / 0.0%`** without memory (`0.0%` control FP) |
| **`POST /doctor/visit` Latency** | **`47.52 ms` p50** / `54.77 ms` p95 / `57.90 ms` mean (`DEMO_MODE=true`, `25` requests) |
| **Tenant & Transactional Integrity** | PostgreSQL 16 `NOSUPERUSER NOBYPASSRLS` + composite tenant FKs, `Idempotency-Key` `409` guards, leased/fenced `SKIP LOCKED` outbox, per-org SHA-256 `audit_log`, strict CSP |
| **Test Suite & Coverage** | **`186` passed** locally on SQLite (`82.82%` coverage; `2` native PostgreSQL `NOBYPASSRLS` & `alembic_version` lockout tests run against `postgres:16-alpine` in CI) |

## Why This Exists

Prompt-only clinical assistants cannot guarantee allergy or drug-interaction checks, and application-level `WHERE organization_id = ?` filters fail silently whenever one query omits the predicate. Concurrently, clinic-to-pharmacy backends suffer lost stock updates under simultaneous dispenses, duplicate restock alerts across worker restarts, and mutable audit tables. Healthcare-assist isolates safety rules in deterministic Python code, enforces tenant isolation inside PostgreSQL RLS and composite foreign keys, and commits prescriptions, inventory decrements, audit hashes, and outbox events in one atomic transaction.

## Architecture

```mermaid
flowchart LR
    UI["Strict-CSP Web UI (static/)"] -->|"Bearer JWT + X-Trace-ID"| API["FastAPI App (RBAC, SlowAPI, OTel Trace)"]
    API --> SAFE["Deterministic Safety Engine (app/services/safety.py)"]
    SAFE --> KB["Local Drug KB + 7-Day Cache (NIH RxNorm / OpenFDA)"]
    API <-->|"recall() / retain() / reflect()"| MEM["Hindsight Persistent Memory"]
    API <-->|"Draft Rationale Only"| LLM["Groq Cloud LLM"]
    API --> UOW["UnitOfWork + Version Locking + Idempotency-Key"]
    UOW --> PG[("PostgreSQL 16 (NOSUPERUSER NOBYPASSRLS, Composite Tenant FKs, SHA-256 audit_log, outbox_events)")]
    PG -->|"SELECT FOR UPDATE SKIP LOCKED"| OBX["OutboxWorker (Lease + Monotonic Fence Token)"]
    OBX -->|"HTTP Retry / Dead-Letter"| ALERTS["Async Alerts + notification_dedup"]
```

## Core Engineering Guarantees

### Deterministic Clinical Safety & Human-in-the-Loop Gates
* **Code-Enforced Safety (`app/services/safety.py`):** Evaluates normalized generic/brand names (`Augmentin`, `Brufen`, `Glycomet`, `Crocin`, `Taxim-O`), allergen cross-reactivity (`penicillin`, `sulfa`), duplicate therapies, and pairwise drug-drug interactions against `data/drug_knowledge.json` and persisted `patient_profiles`. The LLM only drafts rationales and cannot suppress or alter safety findings.
* **Approval & Dispense Failure Modes:** `/doctor/approve` blocks `contraindicated` prescriptions with HTTP `409` unless a clinician submits an audited `override_reason` (`>= 10` chars), gates `major` warnings behind `acknowledge_major=true` (`409` otherwise), and propagates `memory_degraded=true` + `memory_warnings` on recall failures. `POST /pharmacy/dispense` fails closed (`409`, `dispense_blocked_out_of_stock`) without auto-substituting out-of-stock drugs.
* **Live External Enrichment (`app/services/drug_lookup.py`):** Unknown (`NOT_IN_KB`) drugs query NIH RxNorm and OpenFDA with a 7-day SQLite `drug_cache` and `4.0s` timeout while preserving `NOT_IN_KB` warnings.

### Longitudinal Memory (`app/services/memory.py`)

| Operation | Trigger | Purpose |
| :--- | :--- | :--- |
| `recall()` | Start of `/doctor/visit` & pre-check | Retrieves prior diagnoses, treatments, and documented allergy facts into the safety engine. |
| `retain()` | `/doctor/visit`, `/approve`, `/reject`, `/dispense` | Stores clinical notes, audited approvals/rejections, and dispense/substitution records per `bank_id = patient_id`. |
| `reflect()` | `GET /patient/{id}/summary` | Synthesizes chronic trajectories and precautions across visits. |

### Multi-Tenant Isolation, Transactional Outbox & Observability
* **PostgreSQL RLS & Composite Keys:** Runtime DML connects as `clinic_app` (`NOSUPERUSER NOBYPASSRLS`, provisioned by [`deployment/postgres/init-roles.sh`](deployment/postgres/init-roles.sh) and [`scripts/provision_roles.py`](scripts/provision_roles.py)) separate from DDL owner `clinic`, with `alembic_version` DML locked down, composite tenant FKs (`prescriptions(organization_id, prescription_id)`), and RLS predicates bound to `app.current_org_id` without a bypass GUC (`auth_lookup_user` `SECURITY DEFINER` handles login resolution).
* **Atomic Ledger & Idempotency:** `UnitOfWork` executes explicit state transitions (`app/domain/prescription.py`) with `version` optimistic locking, request-bound `Idempotency-Key` hashes (`409` on cross-prescription reuse), `SELECT ... FOR UPDATE` inventory checks, `-1` `inventory_movements` rows, per-organization SHA-256 hash-chained `audit_log` entries, and `outbox_events` in one commit.
* **Fenced Outbox & Tracing:** `app/workers/outbox_worker.py` claims rows via `SELECT ... FOR UPDATE SKIP LOCKED` with lease renewal, monotonic `fence_token`, exponential backoff + jitter, `4xx` dead-lettering, replayable `skipped_disabled` state, DB `notification_dedup`, single authoritative W3C `trace_id` propagation across HTTP/logs/outbox, and zero-PHI `/metrics` histograms (`OTEL_EXPORTER_OTLP_ENDPOINT` optional).

---

## Synthetic Regression Suite (`benchmarks/eval_clinical.py`)

Zero-API-key deterministic regression run ([`benchmarks/eval_results.md`](benchmarks/eval_results.md), [`benchmarks/eval_results.json`](benchmarks/eval_results.json)) against in-house synthetic Indian clinical cases (`data/drug_knowledge.json`):

| Evaluation Axis | Metric | Result |
| :--- | :--- | ---: |
| **45-Case Safety Engine** | Overall Detection Precision / Recall / F1 | **1.0000 / 1.0000 / 1.0000** |
| **45-Case Safety Engine** | Contraindicated (Blocking) Gate Precision / Recall / F1 (`22` cases) | **1.0000 / 1.0000 / 1.0000** |
| **Brand -> Generic Normalization** | Indian Brand Mapping (`Brufen`, `Augmentin`, `Taxim-O`, `Glycomet`, `Crocin`, `Ecosprin`) | **6/6 (100.0%)** |
| **15-Timeline Memory Ablation** | With-Memory Allergy Catch / Contraindicated-Rx Prevention | **100.0% / 100.0%** (`0.0%` control FP) |
| **15-Timeline Memory Ablation** | Without-Memory Allergy Catch / Contraindicated-Rx Prevention | **0.0% / 0.0%** |
| **`POST /doctor/visit` Latency** | `DEMO_MODE=true` TestClient (`p50 / p95 / mean`, `25` reqs) | **47.52 ms / 54.77 ms / 57.90 ms** |

---

## Quickstart & 1-Command Reproducibility

### Zero-Config Local Demo (`DEMO_MODE=true`)

```bash
git clone https://github.com/Pranavdeshmukhhh/Healthcare-assist.git
cd Healthcare-assist
pip install -r requirements.txt
cp .env.example .env

python scripts/seed_demo.py
DEMO_MODE=true python -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
# Windows PowerShell:
# $env:DEMO_MODE="true"; python -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

Or run PostgreSQL 16 + Alembic migrations + role provisioning + App + Outbox Worker via Docker Compose:

```bash
docker compose up --build
```

<details>
<summary>Demo Accounts, Live Env Keys & API Surface</summary>

**Seeded Demo Accounts (`DEMO_MODE=true`):** `doctor_demo` / `demo1234` (`doctor`), `pharmacist_demo` / `demo1234` (`pharmacist`), `owner_demo` / `demo1234` (`owner`).

**Live Cloud Env Vars (`.env` when `DEMO_MODE=false`):** `HINDSIGHT_API_KEY`, `HINDSIGHT_BASE_URL`, `GROQ_API_KEY`, `JWT_SECRET` (missing production secrets fail closed at startup), plus `DATABASE_URL` / `MIGRATION_DATABASE_URL` for PostgreSQL 16.

| Method | Endpoint | Role | Behavior |
| :--- | :--- | :--- | :--- |
| `POST` | `/auth/login` | Public | Returns organization-scoped Bearer JWT (rate-limited). |
| `GET` | `/health`, `/livez`, `/readyz`, `/metrics` | Public | Liveness, readiness (`200`/`503`), and zero-PHI Prometheus exposition. |
| `POST` | `/doctor/visit`, `/submit`, `/approve`, `/reject`, `/cancel` | `doctor` | Memory recall, LLM draft/offline heuristic, deterministic safety check, state transitions (`409` safety gate). |
| `GET` | `/pharmacy/pending` | `doctor`, `pharmacist`, `owner` | Lists approved prescriptions queued for dispensing. |
| `POST` | `/pharmacy/dispense` | `pharmacist` | Request-bound `Idempotency-Key` + `SELECT ... FOR UPDATE` dispense (`409` out-of-stock guard). |
| `GET` | `/patient/{id}/summary`, `/patients`, `/inventory`, `/medicines/lookup` | Role-gated | Longitudinal risk synthesis (`reflect`), patient/stock views, RxNorm + OpenFDA cache lookup. |
| `GET` / `POST` | `/admin/audit`, `/admin/outbox/replay-skipped` | `owner` | Reverse-chronological SHA-256 audit query and outbox `skipped_disabled` replay. |

</details>

### Verification Commands

```bash
pytest --cov=app --cov-fail-under=75 -v
python benchmarks/eval_clinical.py --verify
python scripts/verify_audit.py
make test && make lint && make bench
```

Artifacts & Architecture: [`ARCHITECTURE.md`](ARCHITECTURE.md) | [`benchmarks/eval_results.md`](benchmarks/eval_results.md) | [`benchmarks/eval_results.json`](benchmarks/eval_results.json)

---

## Engineering Trade-Offs & Known Limitations

* **Synthetic Regression & KB Scope:** The `45` safety cases, `15` multi-visit timelines, and local pharmacological KB (`data/drug_knowledge.json`) are deterministic in-house regression fixtures rather than prospective clinical trials or an authoritative national formulary.
* **Stateless JWT & Single-Region Deployment Assumptions:** Authentication issues stateless HS256 JWTs valid until `exp` (`JWT_EXPIRE_HOURS`, default `24` hours) with no server-side revocation denylist in Postgres or Redis; PostgreSQL RLS and in-process `/metrics` histograms assume a single primary Postgres region and single-worker scraping unless multiprocess metrics are configured.
* **External OTLP Collector Requirement:** Setting `OTEL_EXPORTER_OTLP_ENDPOINT` enables remote span export over OTLP/HTTP (`BatchSpanProcessor`); without a running collector, root `trace_id` correlation still propagates across headers, JSON logs, and `outbox_events`, but spans are not exported off-host.

---

## Clinical Disclaimer

> Healthcare-assist is a **clinical decision-support prototype**, not a certified medical device. It does not diagnose disease or autonomously prescribe medication. All prescriptions, dosages, and substitutions must be reviewed and approved by a licensed clinician before dispensing. All seeded patient histories and evaluation fixtures are synthetic.

## License

MIT License ([`LICENSE`](LICENSE)).
