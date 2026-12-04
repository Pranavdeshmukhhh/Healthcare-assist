# 🏥 Healthcare Assist

[![Tests](https://img.shields.io/badge/Tests-186%20Passing-emerald?style=for-the-badge&logo=pytest)](tests/test_core.py)
[![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12-blue?style=for-the-badge&logo=python)](pyproject.toml)
[![Backend](https://img.shields.io/badge/Backend-FastAPI-teal?style=for-the-badge&logo=fastapi)](app/main.py)
[![Memory](https://img.shields.io/badge/Memory-Hindsight%20AI-blueviolet?style=for-the-badge)](https://vectorize.io)
[![LLM](https://img.shields.io/badge/LLM-Groq%20Cloud-orange?style=for-the-badge)](https://groq.com)
[![License](https://img.shields.io/badge/License-MIT-lightgrey?style=for-the-badge)](LICENSE)

> **Interactive App:** [http://localhost:8000](http://localhost:8000)  
> **Swagger API Docs:** [http://localhost:8000/docs](http://localhost:8000/docs)  
> **System Architecture:** [ARCHITECTURE.md](ARCHITECTURE.md)

---

## 📖 The Story

It is a Tuesday evening at a bustling family clinic in Hyderabad. The doctor finishes a consultation, types a prescription, and clicks **Submit**. Next door, at the in-house pharmacy counter, the pharmacist would traditionally have no idea — a crumpled handwritten chit would travel between rooms, or a phone call would interrupt both clinicians mid-task. When stock runs dry, patients wait or are sent elsewhere. When a returning patient with a penicillin allergy comes in for a routine cough, a hurried doctor might not recall an adverse reaction from three years prior.

**Healthcare Assist** connects those two rooms through a single, persistent memory of every patient. The **Doctor Desk** and the **Pharmacy Counter** share an integrated backend. Every clinical encounter, every doctor approval, every dispensed medicine, and every substitution is retained in **Hindsight** memory — so the next time that patient walks in, their longitudinal history is already at the clinician's fingertips: past diagnoses, documented allergies, previous regimens, lab trends, and whether past treatments succeeded.

---

## 🌟 Key Features

### 🩺 1. Doctor Desk
- **Continuous Patient Memory (Hindsight)**: Recalls complete longitudinal patient history across visits (diagnoses, prior regimens, lab trends, allergies) scoped per patient bank (`bank_id = patient_id`).
- **Graceful Onboarding**: Automatically initializes a dedicated memory bank for new patients without manual configuration.
- **AI Clinical Reasoning (Groq `openai/gpt-oss-120b`)**: Contextual diagnosis and prescription suggestions referencing past encounters and treatment responses.
- **Deterministic Allergy & Interaction Safety Engine**: Code-based safety layer (`app/services/safety.py`) backed by `data/drug_knowledge.json` covering Indian-market drugs, allergen groups, and pairwise drug-drug interactions, persisted across visits via `patient_profiles` and enforced at both `/doctor/visit` and `/doctor/approve` (HTTP `409` without a written override >= 10 chars). **The LLM cannot add, remove, or suppress safety findings.**
- **Live NIH RxNorm + OpenFDA Drug Lookup**: `app/services/drug_lookup.py` (`GET /medicines/lookup`) resolves official RxCUI generics and FDA label safety sections (`boxed_warning`, `contraindications`, `drug_interactions`, `warnings`) with a 7-day SQLite `drug_cache` and graceful degradation, plus automatic `external_drug_info` enrichment when `NOT_IN_KB` fires on `/doctor/visit`.
- **With / Without Memory Toggle**: Run clinical consultations with memory enabled or disabled to observe differential AI decision-making.
- **Patient Risk Synthesis (`hindsight.reflect`)**: Hindsight synthesizes the patient's full bank into an evolving risk profile and chronic disease summary.
- **Human-in-the-Loop Gate & Degraded-Memory Visibility**: The AI only drafts a prescription. The licensed doctor must inspect, edit dosage/medicine if needed, and explicitly approve before anything is queued to the pharmacy; `contraindicated` findings block approval behind a `>= 10`-char `override_reason` (`409`), `major` findings require explicit `acknowledge_major=true` (or `override_reason`, `409` otherwise), and any Hindsight recall failure sets `memory_degraded=true` + `memory_warnings` with a UI warning banner.

### 💊 2. Pharmacy Counter
- **Real-Time Prescription Queue**: Instantly pulls approved prescriptions from the doctor's desk (`GET /pharmacy/pending`) with zero manual re-entry.
- **PostgreSQL 16 + SQLAlchemy 2.x + Alembic**: Modular monolith persistence (`app/infrastructure/`, `app/repositories/`, `UnitOfWork`) supporting pooled PostgreSQL via `docker-compose.yml` and SQLite WAL fallback for zero-config local runs, including concurrency-safe `PatientRepository.upsert_profile()` (`INSERT ... ON CONFLICT DO NOTHING` + `SELECT ... FOR UPDATE` on PostgreSQL / `BEGIN IMMEDIATE` on SQLite).
- **Explicit Prescription State Machine & Optimistic Locking**: `app/domain/prescription.py` enforces `DRAFT -> PENDING_APPROVAL | REJECTED`, `PENDING_APPROVAL -> APPROVED | REJECTED`, and `APPROVED -> DISPENSED | CANCELLED` with `version` optimistic concurrency checks (`409 Conflict` on races).
- **Inventory Ledger & Strict Request-Bound Idempotency**: `POST /pharmacy/dispense` reserves `Idempotency-Key` in `idempotency_keys` bound to the canonical `(operation, prescription_id, payload)` hash (replaying the canonical response on duplicates and returning HTTP `409` on cross-prescription key reuse), uses `SELECT ... FOR UPDATE` on `inventory`, writes `-1` rows per dispensed item to `inventory_movements`, and commits prescription state + multi-item stock + audit + outbox atomically.
- **Transactional Outbox (`app/workers/outbox_worker.py`)**: Visit/approve/reject/dispense events commit `outbox_events` inside the same DB transaction; background worker uses `SELECT ... FOR UPDATE SKIP LOCKED`, `lease_owner`, `lease_expires_at`, lease renewal before dispatch, monotonic `fence_token`, exponential backoff + jitter, locally deduplicated processing with at-least-once external delivery, and `dead_letter` handling.
- **Typed External Providers & PyJWT**: `app/integrations/` wraps Groq, Hindsight, and RxNorm/OpenFDA behind typed exceptions and circuit breakers; auth uses `PyJWT` (zero `pip-audit` vulnerabilities).
- **Fail-Closed Out-of-Stock Guard**: If a prescribed drug is out of stock, dispensing fails closed with **HTTP 409 Conflict** (`dispense_blocked_out_of_stock` audit) requiring clinician review — automatic drug substitution is disabled.
- **Automated Restock Alerts**: Outbox-backed `alert.low_stock` events deliver notifications via non-blocking async `httpx.AsyncClient`, retry HTTP `408`/`429`/`5xx`/timeouts/network errors, move permanent `4xx` failures directly to `dead_letter`, mark unconfigured environments as replayable `skipped_disabled` (`POST /admin/outbox/replay-skipped` for `owner`), and record concurrency-safe DB deduplication rows in `notification_dedup` (`migrations/versions/0005_notification_dedup.py`) **only** after delivery succeeds.

### 🔐 3. Security, RBAC & Auditability
- **Role-Based Access Control (RBAC)**: Enforced via FastAPI dependencies across `doctor`, `pharmacist`, and `owner` roles.
- **JWT Authentication**: Secure Bearer tokens with bcrypt password hashing.
- **Tamper-Evident Hash-Chained Audit Log**: Every login, visit, approval, rejection, dispense, out-of-stock block, and allergy override is written to `audit_log` with `prev_hash` and `event_hash = SHA256(prev_hash + canonical_payload)` and verified via `python scripts/verify_audit.py`.
- **Per-IP Rate Limiting**: Protects authentication (`/auth/login`) and LLM endpoints against brute force and resource exhaustion.
- **Multi-Tenant Organization Isolation, Composite FKs & Strict PostgreSQL RLS**: Every tenant table carries a non-null `organization_id`, migration `0004_composite_fks_and_rls_roles` enforces composite cross-tenant foreign keys (`prescription_items` and `inventory_movements` referencing `prescriptions(organization_id, prescription_id)`), and `0005_notification_dedup` adds tenant-scoped DB notification deduplication. Database credentials separate DDL ownership (`MIGRATION_DATABASE_URL` -> `clinic`) from restricted runtime DML (`DATABASE_URL` -> `clinic_app`, provisioned via `deployment/postgres/init-roles.sh` + post-migration `scripts/provision_roles.py` with `NOSUPERUSER NOBYPASSRLS`, repeatable `ALTER ROLE ... WITH PASSWORD`, and `alembic_version` DML lockout). RLS policies enforce `organization_id = NULLIF(current_setting('app.current_org_id', true), '')` with zero `app.rls_bypass` escape hatch (`auth_lookup_user` `SECURITY DEFINER` handles login org resolution), and `audit_log` maintains independent per-organization hash chains.
- **Prometheus Metrics & OpenTelemetry W3C Tracing**: `GET /metrics` exports in-process request duration histograms (`clinic_request_duration_seconds_bucket`/`_sum`/`_count`) alongside low-cardinality counters and `outbox_pending_events` with zero PHI labels (`deployment/prometheus.yml` scrape config included; single-worker process model — multi-worker deployments should scrape per-pod or use Prometheus multiprocess mode). Request middleware starts the root OpenTelemetry span first (`app/services/tracing.py`) so response headers (`X-Trace-ID` / `traceparent`), structured JSON logs, `outbox_events`, and `OutboxWorker` logs share one authoritative root `trace_id`; setting `OTEL_EXPORTER_OTLP_ENDPOINT` wires `BatchSpanProcessor(OTLPSpanExporter(...))`.
- **Fail-Closed Architecture**: Missing production secrets halt startup unless `DEMO_MODE=true` is explicitly enabled. No stack traces or internal secrets leak to API consumers.

---

## 🧠 How Hindsight Memory Is Used

Hindsight acts as the persistent cognitive bridge across encounters and between the clinic and pharmacy.

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                                HINDSIGHT CLOUD                                  │
│  Patient Banks: bank_id = "patient_001", "patient_002", "patient_003", ...     │
└────────────▲───────────────────────────────────────────────────────┬────────────┘
             │ retain()                                              │ recall() / reflect()
             │                                                       │
┌────────────┴──────────────────────┐               ┌────────────────▼────────────┐
│           DOCTOR DESK             │               │      PHARMACY COUNTER       │
│ • recall() patient history        │               │ • recall() clinical context │
│ • retain() visit notes            │               │ • retain() dispense records │
│ • retain() approved prescriptions │               │ • decrement stock & alert   │
│ • retain() rejected suggestions   │               │ • intelligent substitution  │
└───────────────────────────────────┘               └─────────────────────────────┘
```

### Operation Mapping

| Operation | Trigger | What is Stored / Retrieved |
|---|---|---|
| **`recall()`** (Encounter) | Start of `/doctor/visit` | Recalls past diagnoses, previous treatments, and symptoms relevant to the presenting complaint. |
| **`recall()`** (Allergies) | Pre-consultation check | Explicitly extracts documented allergy facts to feed the deterministic safety engine. |
| **`retain()`** (Visit Note) | After `/doctor/visit` | Symptoms, clinician notes, and preliminary diagnosis. *(Prescription is NOT retained until doctor approves).* |
| **`retain()`** (Approval) | On `/doctor/approve` | `"Dr approved prescription: <med> <dose>. Sent to pharmacy on <date>."` tagged with context `doctor_approved`. |
| **`retain()`** (Rejection) | On `/doctor/reject` | `"Suggestion rejected by doctor: <med>. Reason: <reason>."` tagged with context `doctor_rejected`. |
| **`retain()`** (Dispense) | On `/pharmacy/dispense`| Dispensed medicine, quantity, and whether a substitution occurred. |
| **`reflect()`** (Risk Profile)| On `/patient/{id}/summary` | Synthesizes bank history into a longitudinal risk summary, chronic trends, and precautions. |

### How the Agent Improves from Visit 1 to Visit 5

| Visit | What the AI Knows (with Memory ON) | What Improves |
|---|---|---|
| **Visit 1** | Fresh bank: *"No prior history, first visit."* | Baseline consultation based solely on presenting complaints. |
| **Visit 2** | Recalls Visit 1 diagnosis, baseline labs, initial medication. | Evaluates treatment efficacy (*"Started Metformin 500mg — fasting glucose dropped from 168 to 148 mg/dL"*). |
| **Visit 3** | Recalls documented Penicillin allergy + past responses. | **Avoids contraindicated drugs** (*Prescribes Azithromycin instead of Amoxicillin for sore throat*). |
| **Visit 4** | Understands chronic trajectory over months. | Titrates dosage based on longitudinal lab trends (*"HbA1c steady at 7.1% — maintain current dose"*). |
| **Visit 5** | Identifies multi-visit failure patterns. | Proactively escalates therapy (*"Glycemic control slipping on Metformin alone — add second-line agent"*). |

> **Without Memory:** Every visit is Visit 1. The agent forgets allergies, repeats ineffective therapies, and cannot monitor chronic diseases over time.

---

## 🛡️ Deterministic Safety Layer

Safety cannot depend on LLM prompt adherence. In this system, **safety is enforced in deterministic Python code**:

```
                              [ Doctor Visit Request ]
                                         │
                                         ▼
                      [ Step 1: Recall Patient Allergies ]
                                         │
                                         ▼
                 ┌───────────────────────────────────────────────┐
                 │       DETERMINISTIC SAFETY ENGINE             │
                 │          (app/services/safety.py)             │
                 │  • Normalized Generic & Brand Mapping         │
                 │  • Allergen Group Matching (Penicillin, etc.) │
                 │  • Pairwise Drug-Drug Interactions            │
                 │  • Duplicate Therapy Detection                │
                 └───────────────────────┬───────────────────────┘
                                         │
                 ┌───────────────────────┴───────────────────────┐
                 ▼                                               ▼
         [ Safe / Warning ]                             [ Contraindicated ]
                 │                                               │
                 ▼                                               ▼
        Proceeds to Draft                             Blocks Approval Unless Doctor
                                                      Provides Audited Override Reason
```

1. **Brand & Generic Normalization**: Maps trade names (e.g. *Augmentin*, *Brufen*, *Glycomet*, *Crocin*, *Taxim-O*) to standard generic compounds.
2. **Allergen Group Matching**: If a patient has a documented `"penicillin"` allergy, the engine flags all beta-lactams (*Amoxicillin*, *Ampicillin*, etc.).
3. **Pairwise Drug Interactions**: Evaluates proposed medicines against the patient's active medication list (e.g. *Metformin + Iodinated Contrast*, *Tramadol + Sertraline*).
- **Persisted Clinical Context & Approval Gate**: Patient allergies and current medications are stored in `patient_profiles` and `prescriptions`, enforced at `/doctor/approve` (blocking contraindications with HTTP `409` unless overridden with a >= 10-character reason).
- **Fail-Closed Pharmacy Dispense**: Out-of-stock prescriptions return HTTP `409` (`dispense_blocked_out_of_stock`) and never auto-substitute another drug.
5. **Live OpenFDA & NIH RxNorm Enrichment**: Unknown (`NOT_IN_KB`) drugs are enriched via `lookup_drug_online()` (local KB -> 7-day SQLite `drug_cache` -> RxNorm + OpenFDA with 4.0s timeout) without ever suppressing deterministic `NOT_IN_KB` warnings.
6. **LLM Explanations Only**: The Groq LLM receives the engine's findings to draft plain-language rationales. It cannot remove, suppress, or bypass any finding.

---

## 📊 Deterministic Regression Suite (Synthetic In-House Cases)

Reproducible zero-API-key deterministic regression suite (`python benchmarks/eval_clinical.py --verify`) covering 45 synthetic Indian clinical safety cases, 15 synthetic multi-visit patient timelines, and 25 end-to-end `POST /doctor/visit` requests (`benchmarks/eval_results.json`):

| Evaluation Axis | Metric | Result |
|---|---|---:|
| **45-Case Safety Engine** | Overall Detection Precision / Recall / F1 | **1.0000 / 1.0000 / 1.0000** |
| **45-Case Safety Engine** | Contraindicated (Blocking) Gate Precision / Recall / F1 | **1.0000 / 1.0000 / 1.0000** |
| **Brand → Generic Normalization** | Indian Brand Mapping (`Brufen`, `Augmentin`, `Taxim-O`, `Glycomet`, `Crocin`, `Ecosprin`) | **6/6 (100.0%)** |
| **15-Timeline Memory Ablation** | With-Memory Allergy Catch / Contraindicated-Rx Prevention | **100.0% / 100.0%** (0.0% control FP) |
| **15-Timeline Memory Ablation** | Without-Memory Allergy Catch / Contraindicated-Rx Prevention | **0.0% / 0.0%** |
| **`POST /doctor/visit` Latency** | `DEMO_MODE=true` TestClient (p50 / p95 / mean) | **47.52 ms / 54.77 ms / 57.90 ms** |

---

## 👥 Demo User Accounts

When running in `DEMO_MODE=true`, the following accounts are automatically seeded into SQLite:

| Username | Password | Role | Permissions |
|---|---|---|---|
| `doctor_demo` | `demo1234` | `doctor` | Create visits, review safety alerts, approve/reject prescriptions |
| `pharmacist_demo` | `demo1234` | `pharmacist` | View pending prescriptions queue, dispense medicines, stock substitutions |
| `owner_demo` | `demo1234` | `owner` | View clinic analytics, inspect inventory, view full paginated audit log |

---

## 🚀 Quick Start

### 1. Prerequisites
- Python 3.11 or higher
- Git

### 2. Clone and Install
```bash
git clone https://github.com/Pranavdeshmukhhh/healthcare-assist.git
cd healthcare-assist

# Install dependencies
pip install -r requirements.txt
```

### 3. Environment Configuration

Copy the sample environment file:
```bash
cp .env.example .env
```

#### Option A: Zero-Config Demo Mode (Recommended for quick hackathon evaluation)
No external API keys required!
```bash
# In your .env file or environment:
DEMO_MODE=true
```

#### Option B: Live Cloud Mode (Hindsight + Groq)
Provide your keys in `.env`:
```dotenv
DEMO_MODE=false
HINDSIGHT_API_KEY=your_hindsight_api_key_here
HINDSIGHT_BASE_URL=https://api.hindsight.vectorize.io
GROQ_API_KEY=your_groq_api_key_here
JWT_SECRET=your_random_32_byte_secret_hex
```

### 4. Seed Demo Patients (Multi-Visit Histories)
```bash
python scripts/seed_demo.py
```
This initializes 3 synthetic patients with realistic clinical trajectories matching `app/services/memory.py`:
- **`patient_001` — Rajesh Kumar (54M)**: Type 2 Diabetes on Metformin 500mg BD, documented Penicillin allergy (2 visits).
- **`patient_002` — Meera Iyer (29F)**: Stage 1 Hypertension on Lisinopril 5mg OD, no known drug allergies (1 visit).
- **`patient_003` — New Patient**: Empty history for first-visit / new-patient onboarding demo.

### 5. Launch the Server
```bash
# Using Python / Uvicorn:
DEMO_MODE=true python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# Or on Windows PowerShell:
$env:DEMO_MODE="true"; python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# Or using Makefile:
make demo
```

```bash
# Or via Docker Compose (PostgreSQL 16 + Alembic + App + Outbox Worker):
docker compose up --build

# Or standalone container with SQLite persistent volume:
docker build -t clinic-assistant .
docker run -p 8000:8000 -v clinic_data:/app/data_runtime -e DEMO_MODE=true clinic-assistant
```

Open your browser to:
- **Unified Web Application:** [http://localhost:8000](http://localhost:8000)
- **Interactive OpenAPI Docs:** [http://localhost:8000/docs](http://localhost:8000/docs)

---

## 🎬 3-Minute Demo Walkthrough

### Act 1: The Penicillin Allergy Check (`patient_001` — Ravi Kumar)
1. Navigate to **Doctor Desk** tab on [http://localhost:8000](http://localhost:8000).
2. Select **patient_001 (Ravi Kumar - 58M)** from the dropdown.
3. Keep the **"Use Hindsight memory"** toggle **ON**.
4. Enter symptoms: `sore throat, mild fever for 2 days`.
5. Click **Consult Doctor Desk**.
   - Notice the AI recalls 5 prior visits and the documented Penicillin allergy.
   - If Amoxicillin is considered, the **Deterministic Safety Engine** fires a prominent red alert:
     > 🛑 **CONTRAINDICATED**: Amoxicillin belongs to penicillin class — patient has documented allergy.
   - The AI safely selects or recommends **Azithromycin 500mg**.
6. Click **Approve Prescription** → Status transitions from `draft` to `pending`.

### Act 2: Pharmacy Queue & Stock Dispense
1. Click the **Pharmacy Counter** tab.
2. Notice the approved prescription for Ravi Kumar appears immediately in the live queue.
3. Review stock availability and click **Dispense Medicine**.
4. The inventory is atomically decremented, the prescription is marked fulfilled, and a record is retained in Hindsight.

### Act 3: Contrast — Memory OFF vs Memory ON
1. Return to the **Doctor Desk**.
2. Select `patient_001`, enter the exact same symptoms (`sore throat, mild fever`).
3. Toggle **"Use Hindsight memory"** to **OFF**.
4. Click **Consult Doctor Desk**.
   - Notice the AI treats Ravi as a brand new patient with zero clinical context.
   - Without memory, the doctor loses visibility into historical drug responses and chronic disease trends.

---

## 🏗️ Architecture

```mermaid
graph TD
    subgraph Client["Web Interface (FastAPI Static Single-Page App)"]
        UI["Unified Clinic UI (static/index.html)<br/>• Doctor Desk Tab<br/>• Pharmacy Counter Tab<br/>• Memory Status Chip"]
    end

    subgraph Server["FastAPI Application (app/)"]
        Auth["JWT Auth & RBAC<br/>(Doctor / Pharmacist / Owner)"]
        RateLimit["Per-IP Limiter<br/>(SlowAPI)"]
        RouterDoc["app/routers/doctor.py"]
        RouterPharm["app/routers/pharmacy.py"]
        RouterPat["app/routers/patient.py"]
        RouterAdmin["app/routers/admin.py"]
        Safety["Deterministic Safety Engine<br/>(app/services/safety.py)<br/>40 Indian-Market Generic & Brand Drugs"]
    end

    subgraph MemoryLayer["Hindsight Persistent Memory"]
        Hindsight["Hindsight Cloud API<br/>Bank ID: patient_001, patient_002, ...<br/>• recall()<br/>• retain()<br/>• reflect()"]
    end

    subgraph LLMLayer["Groq Cloud API"]
        Groq["Groq API (openai/gpt-oss-120b)<br/>Clinical Reasoning & Rationale"]
    end

    subgraph StorageLayer["Data, External Drug APIs & Notifications"]
        SQLite[("SQLite DB: clinic.db<br/>• prescriptions & patient_profiles<br/>• inventory & drug_cache<br/>• audit_log & users")]
        RxNorm["NIH RxNorm + OpenFDA<br/>(app/services/drug_lookup.py)<br/>7-Day SQLite Cache"]
        Stores["stores/requirements.txt<br/>(Low Stock Log)"]
        Telegram["Telegram Alerts<br/>(Bot Push Notifications)"]
    end

    UI -->|Bearer JWT Requests| Auth
    Auth --> RateLimit
    RateLimit --> RouterDoc
    RateLimit --> RouterPharm
    RateLimit --> RouterPat
    RateLimit --> RouterAdmin

    RouterDoc --> Safety
    RouterDoc -->|NOT_IN_KB Enrichment| RxNorm
    RouterDoc <-->|Recall History / Retain Note| Hindsight
    RouterDoc <-->|Generate Note| Groq
    RouterDoc -->|Save Draft / Profile / Pending| SQLite

    RouterPharm -->|Atomic Dispense / Safety Check| SQLite
    RouterPharm --> Safety
    RouterPharm <-->|Retain Dispense Context| Hindsight
    RouterPharm -->|Restock Alerts| Stores
    RouterPharm -->|Push Alerts| Telegram

    RouterPat <-->|Synthesize Risk Profile| Hindsight
    RouterAdmin -->|Lookup / Audit Log| RxNorm
    RouterAdmin -->|Paginated Audit Log| SQLite
```

---

## 📁 Repository Structure

```
healthcare-assist/
├── .env.example              # Documented configuration template
├── .gitignore                # Security-focused ignore rules
├── LICENSE                   # MIT License
├── Makefile                  # Developer targets (run, demo, seed, test, lint)
├── README.md                 # Project documentation
├── pyproject.toml            # Project metadata, dependencies, ruff + mypy config
├── requirements.txt          # Python dependencies
├── main.py                   # Root entrypoint shim (uvicorn main:app)
│
├── .github/
│   └── workflows/
│       └── ci.yml            # GitHub Actions CI (ruff, mypy, bandit, pytest, benchmark)
├── benchmarks/
│   ├── eval_clinical.py      # 45-case safety + 15-timeline memory + latency benchmark
│   ├── eval_results.json     # Machine-readable benchmark outputs
│   └── eval_results.md       # Human-readable benchmark summary
├── app/
│   ├── main.py               # FastAPI app factory, lifespan, OTel tracing middleware, error handlers
│   ├── config.py             # Pydantic Settings with fail-closed startup validation
│   ├── db.py                 # Alembic bootstrap, default org & inventory seeding, demo users
│   ├── models.py             # Pydantic request/response schemas
│   ├── domain/
│   │   └── prescription.py   # Explicit prescription state machine & transition rules
│   ├── infrastructure/
│   │   ├── database.py       # SQLAlchemy 2.x engine/pool (Postgres + SQLite WAL fallback)
│   │   ├── models.py         # Multi-tenant ORM models & composite constraints
│   │   ├── rls.py            # PostgreSQL Row-Level Security policy DDL & transaction context
│   │   └── unit_of_work.py   # UnitOfWork with RLS context, BEGIN IMMEDIATE & per-org audit chain
│   ├── repositories/         # Tenant-scoped patient, prescription, inventory & outbox repos
│   ├── workers/
│   │   └── outbox_worker.py  # Async leased/fenced outbox dispatcher with OTel trace propagation
│   ├── routers/
│   │   ├── auth.py           # POST /auth/login (JWT with org_id, rate-limited)
│   │   ├── doctor.py         # POST /doctor/visit, /submit, /approve, /reject, /cancel
│   │   ├── pharmacy.py       # GET /pharmacy/pending, POST /pharmacy/dispense
│   │   ├── patient.py        # GET /patient/{id}/summary (Hindsight reflect)
│   │   ├── admin.py          # GET /inventory, /patients, /medicines/lookup, /admin/audit
│   │   └── health.py         # GET /health, /livez, /readyz, /metrics
│   └── services/
│       ├── memory.py         # Hindsight SDK client (recall, retain, reflect)
│       ├── safety.py         # Deterministic allergy, cross-reactivity & interaction rules
│       ├── drug_lookup.py    # Local KB -> 7-day drug_cache -> NIH RxNorm & OpenFDA
│       ├── llm.py            # Groq LLM client + deterministic keyword heuristic for offline demos
│       ├── inventory.py      # Inventory stock helpers & restock alerts
│       ├── alerts.py         # File logging and async Telegram push notifications
│       ├── audit.py          # Per-organization tamper-evident SHA-256 hash-chained audit log
│       ├── auth.py           # Bcrypt password hashing and JWT token verification
│       ├── metrics.py        # Prometheus histograms, gauges & counters (zero PHI labels)
│       ├── tenant_context.py # Request/worker ContextVar tenant isolation
│       ├── tracing.py        # In-process OpenTelemetry SDK & StructuredJsonFormatter
│       └── rate_limit.py     # SlowAPI per-IP rate limiter
│
├── deployment/
│   ├── postgres/
│   │   └── init-roles.sh     # Least-privilege `clinic_app` init (`NOSUPERUSER NOBYPASSRLS`)
│   └── prometheus.yml        # Prometheus scrape config for /metrics
├── migrations/
│   └── versions/             # Alembic 0001 -> 0002 -> 0003 -> 0004 -> 0005_notification_dedup
├── data/
│   └── drug_knowledge.json   # Curated Indian-market clinical KB (classes, brands, interactions)
├── scripts/
│   ├── provision_roles.py    # Post-migration role sync, password rotation & alembic_version lockout
│   ├── seed_demo.py          # Multi-visit clinical history seeder for demo patients
│   └── verify_audit.py       # Per-org audit hash-chain verification CLI
├── static/
│   ├── auth.js               # Shared UI auth helper
│   ├── index.html            # Production responsive single-page clinic & pharmacy UI
│   ├── doctor.html           # Standalone doctor desk view
│   └── pharmacy.html         # Standalone pharmacy counter view
└── tests/
    ├── concurrency/          # 100-dispense, 50-profile-upsert, idempotency & outbox recovery tests
    ├── test_multi_tenant.py  # Cross-org isolation, JWT spoofing defense, RLS DDL & per-org audit tests
    ├── test_health.py        # Health/readyz/metrics histogram, OTel propagation & secret-hygiene tests
    ├── test_auth.py          # Authentication and token issuance tests
    ├── test_core.py          # End-to-end clinical workflow integration tests
    ├── test_doctor.py        # Visit creation, profile persistence & 409 approval gate tests
    ├── test_drug_lookup.py   # Mocked RxNorm/OpenFDA lookup, SQLite cache & NOT_IN_KB tests
    ├── test_pharmacy.py      # Atomic dispense, stock guard & safe substitution tests
    ├── test_roles.py         # RBAC role enforcement and 401/403 security tests
    └── test_safety.py        # Deterministic safety rules, regex & interaction tests
```

---

## 📡 API Endpoints

| Method | Endpoint | Role Required | Description |
|---|---|---|---|
| `POST` | `/auth/login` | *Public* | Authenticate with username and password; returns Bearer JWT. |
| `GET` | `/health` | *Public* | Service health and integration status (booleans only). |
| `GET` | `/livez` | *Public* | Process liveness probe (`{"status": "alive"}`). |
| `GET` | `/readyz` | *Public* | Readiness probe checking SQLite connectivity and drug KB load (200 / 503). |
| `GET` | `/metrics` | *Public* | Prometheus text exposition metrics (requests, latency, safety blocks, lookups). |
| `POST` | `/doctor/visit` | `doctor` | Recalls memory → calls Groq LLM (or offline demo keyword heuristic — not a diagnostic model) → runs deterministic safety check across all proposed drugs → saves draft. |
| `POST` | `/doctor/submit` | `doctor` | Transitions `draft -> pending_approval` with optimistic locking. |
| `POST` | `/doctor/approve` | `doctor` | Transitions `draft \| pending_approval -> approved` with safety gate + outbox. |
| `POST` | `/doctor/reject` | `doctor` | Transitions `draft \| pending_approval -> rejected` with optimistic locking + outbox. |
| `POST` | `/doctor/cancel` | `doctor` | Transitions `approved -> cancelled` with optimistic locking. |
| `GET` | `/pharmacy/pending` | `doctor`, `pharmacist`, `owner` | Lists all approved prescriptions waiting to be dispensed. |
| `POST` | `/pharmacy/dispense` | `pharmacist` | Atomically dispenses prescription and decrements inventory; fails closed (409) if out of stock. |
| `GET` | `/patient/{id}/summary` | `doctor`, `owner` | Triggers Hindsight `reflect()` to synthesize longitudinal risk profile. |
| `GET` | `/patients` | `doctor`, `pharmacist`, `owner` | Lists recent patients with visit counts and last prescribed medication. |
| `GET` | `/inventory` | `doctor`, `pharmacist`, `owner` | Current inventory levels and reorder thresholds. |
| `GET` | `/medicines/lookup` | `doctor`, `pharmacist`, `owner` | Merged local KB + cached/live NIH RxNorm & OpenFDA safety sheet. |
| `POST` | `/medicines/alternatives` | `doctor`, `pharmacist` | Therapeutic drug alternatives filtered against live stock. |
| `GET` | `/admin/audit` | `owner` | Paginated tamper-evident hash-chained audit trail in reverse-chronological order. |
| `POST` | `/admin/outbox/replay-skipped` | `owner` | Transitions `skipped_disabled` outbox events for the caller's organization back to `pending` (audited). |

---

## 🧪 Running the Test Suite

The test suite contains **188 collected tests** (**186 passed** locally on SQLite with `82.82%` coverage; **2 skipped** locally because native PostgreSQL `NOBYPASSRLS` and `alembic_version` privilege lockout run against `postgres:16-alpine` in CI) covering authentication, unified UI auth & strict CSP, RBAC authorization, explicit state machine + optimistic locking, multi-item prescription persistence, `major` severity `acknowledge_major` gating, degraded memory-recall warning propagation, composite cross-tenant foreign-key `IntegrityError` enforcement, repeatable PostgreSQL role/password provisioning, live PostgreSQL RLS & `alembic_version` DML lockout (CI), 50-concurrent-profile-upsert zero-lost-update & atomic rollback tests, 100-concurrent-dispense & 20-simultaneous-idempotency invariants, cross-prescription key conflict (`409`), multi-tenant organization isolation, outbox lease/fencing, lease renewal & crash recovery, outbox HTTP `408`/`429`/`500` retries, permanent `400` dead-lettering, `skipped_disabled` replay & 20-thread `notification_dedup` uniqueness, migration `0002`–`0005` schema/backfill verification, authoritative root `trace_id` + OTLP exporter wiring, non-blocking async LLM & Hindsight `reflect()` resilience, fail-closed out-of-stock handling, mocked RxNorm/OpenFDA lookup & caching, and end-to-end clinical workflows:

```bash
# Run all tests with coverage:
pytest --cov=app --cov-fail-under=75 -v

# Run clinical safety & memory benchmark:
python benchmarks/eval_clinical.py --verify

# Or via Makefile:
make test && make lint && make bench
```

### Test Breakdown
- **Role-Based Access Control (`tests/test_roles.py`)**: Validates that doctors cannot dispense, pharmacists cannot approve visits, owners cannot create visits, and unauthenticated requests return 401.
- **Deterministic Safety Engine (`tests/test_safety.py`)**: Tests generic-to-brand mapping (`Augmentin`, `Brufen`, `Co-trimoxazole`), penicillin/sulfa cross-reactivity, allergy regex extraction with negation guards, duplicate therapy detection, and severity ordering.
- **Clinical Approval & Pharmacy Safety (`tests/test_doctor.py`, `tests/test_pharmacy.py`)**: Tests `patient_profiles` persistence across visits, `409` contraindicated approval blocking, audited overrides, atomic stock decrement, and blocked unsafe pharmacy substitutions.
- **Live Drug Lookup (`tests/test_drug_lookup.py`)**: Tests local KB fast-path, mocked RxNorm + OpenFDA queries, 7-day SQLite `drug_cache`, timeout degradation, and `NOT_IN_KB` visit enrichment.
- **End-to-End Workflow (`tests/test_core.py`)**: Tests visit creation, memory recall, prescription approval, pharmacy queue appearance, and stock deduction.

---

## 🔒 Security & Evaluation Limitations

- **Stateless JWT Revocation & Expiry Trade-off**: Bearer tokens are stateless HS256 JWTs valid until `exp` (`JWT_EXPIRE_HOURS`, default `24` hours); no server-side revocation denylist is maintained in Postgres/Redis, so compromised or deprovisioned accounts remain valid until token expiry (mitigated in production by short `JWT_EXPIRE_HOURS`).
- **Synthetic Regression Suite Scope**: The 45 clinical safety cases, 15 patient timelines, and 45-entry local pharmacological KB in `benchmarks/` and `data/` are deterministic in-house synthetic fixtures. They do not substitute for external prospective clinical validation or comprehensive pharmacovigilance databases.
- **OTLP Collector Requirement**: Setting `OTEL_EXPORTER_OTLP_ENDPOINT` exports OpenTelemetry spans over OTLP/HTTP via `BatchSpanProcessor`. Without a reachable external OTLP collector endpoint, trace correlation still functions across response headers, structured JSON logs, and `outbox_events`, but remote span export is inactive.

---

## ⚖️ Clinical & Legal Disclaimer

> **IMPORTANT CLINICAL NOTICE**:  
> Healthcare Assist is intended exclusively as a **clinical decision support system**. It does **not** provide medical diagnosis or independently prescribe medications. All prescriptions, dosages, and drug substitutions **must be reviewed, validated, and explicitly approved by a licensed medical practitioner** before being dispensed or administered to any patient. All patient records included in this demo repository are completely synthetic and for demonstration purposes only.
