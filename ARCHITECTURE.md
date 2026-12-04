# Architecture — Healthcare Assist

## 1. System Overview

`healthcare-assist` is a modular-monolith FastAPI clinical decision-support backend connecting a **Doctor Desk** and a **Pharmacy Counter** over **PostgreSQL 16** (SQLAlchemy 2.x + Alembic + Repository/UnitOfWork, with SQLite WAL fallback for local demo runs), an explicit prescription state machine, a transactional outbox worker, deterministic pharmacological safety rules (`app/services/safety.py`), and typed external integrations (**Hindsight**, **Groq**, **NIH RxNorm + OpenFDA**).

```
Client (Browser / API)
  │
  ▼
HTTP Middleware (app/main.py)
  ├─ X-Request-ID propagation / UUID4 generation
  ├─ Security headers (nosniff, DENY, no-referrer, route-aware CSP)
  └─ Prometheus latency & request counter recording
  │
  ▼
JWT Auth + RBAC (app/services/auth.py) + SlowAPI Rate Limiter
  ├─ doctor     ──▶ POST /doctor/visit, /doctor/approve, /doctor/reject
  ├─ pharmacist ──▶ POST /pharmacy/dispense
  ├─ owner      ──▶ GET /admin/audit
  └─ all roles  ──▶ GET /inventory, /patients, /pharmacy/pending, /medicines/lookup
```

---

## 2. Consultation & Approval Request Lifecycle

1. **Encounter (`POST /doctor/visit`)**:
   - Recalls patient clinical history and allergy notes from Hindsight (`recall_patient()`).
   - Loads persisted `allergies_json` and `current_meds_json` from SQLite `patient_profiles` and merges them with explicit request inputs and regex-extracted memory allergies (`extract_allergies_from_memory()`).
   - Calls Groq LLM (or `app/services/llm.py`'s deterministic keyword heuristic for offline demos — not a diagnostic model — when `DEMO_MODE=true` / `GROQ_API_KEY` absent) to propose a `draft` prescription.
   - Runs `check_prescription()` on the proposed drug. If `NOT_IN_KB` triggers, optionally enriches `external_drug_info` via `lookup_drug_online()` without suppressing the `NOT_IN_KB` warning.
   - Persists the draft in `prescriptions` (including `allergies_json` and `current_meds_json`) and updates `patient_profiles`.

2. **Human-in-the-Loop State Machine (`POST /doctor/submit`, `/doctor/approve`, `/doctor/reject`, `/doctor/cancel`)**:
   - Enforces `app/domain/prescription.py` transitions (`DRAFT -> PENDING_APPROVAL | REJECTED`, `PENDING_APPROVAL -> APPROVED | REJECTED`, `APPROVED -> DISPENSED | CANCELLED`) with optimistic locking (`WHERE prescription_id=:id AND status=:expected AND version=:ver`, `version = version + 1`).
   - Any `contraindicated` finding returns **HTTP 409 Conflict** and increments `clinic_safety_blocks_total` unless `override_reason` (>= 10 characters) is supplied; `major` findings require explicit `acknowledge_major=true` (or `override_reason`). Both decisions are recorded in `audit_log`.
   - Commits prescription state, `audit_log`, and an `outbox_events` (`hindsight.retain`) row in ONE transaction.

3. **Atomic Pharmacy Dispense & Outbox Worker (`POST /pharmacy/dispense`, `app/workers/outbox_worker.py`)**:
   - Reserves `Idempotency-Key` in `idempotency_keys` bound to the canonical `(operation, prescription_id, request_hash)` fingerprint (replaying identical requests safely and returning HTTP `409` on cross-prescription or payload mismatch).
   - Locks `inventory` rows in deterministic medicine order (`SELECT ... FOR UPDATE` on PostgreSQL), decrements stock across all persisted `prescription_items`, appends per-item `-1` rows to `inventory_movements`, transitions `APPROVED -> DISPENSED` with optimistic locking, and commits `audit_log` + `outbox_events` (`hindsight.retain` + optional `alert.low_stock`) atomically.
   - `OutboxWorker` claims pending events via `SELECT ... FOR UPDATE SKIP LOCKED` (on PostgreSQL) using `lease_owner`, `lease_expires_at`, per-item lease renewal, and monotonic `fence_token`, retries transient errors (`408`/`429`/`5xx`/timeouts), moves permanent `4xx` failures directly to `dead_letter`, records unconfigured notifications as replayable `skipped_disabled` (`POST /admin/outbox/replay-skipped`), and persists multi-worker notification deduplication in `notification_dedup` (`0005_notification_dedup`) atomically after delivery succeeds.

---

## 3. Deterministic Safety Invariant

> **LLM explanations never override deterministic Python safety rules.**

`app/services/safety.py` loads `data/drug_knowledge.json` once at import time:
- **Normalization**: strips strengths (`500mg`), parentheticals (`(SR)`), lowercases, and maps Indian market brands (e.g. *Augmentin*, *Brufen*, *Taxim-O*, *Glycomet*, *Crocin*, *Ecosprin*) to canonical generic names.
- **Direct Allergies & Subclasses**: exact drug or subgroup matches (`penicillin -> amoxicillin/ampicillin/cloxacillin`) emit `contraindicated` `ALLERGY` findings.
- **Broad Superclass Handling**: `_BROAD_SUPERCLASSES = {"beta_lactam"}` prevents penicillin-subgroup allergies (e.g. `amoxicillin` / `Novamox`) from falsely triggering `contraindicated` direct allergies on cephalosporins (`cefixime` / `cephalexin`); instead, `_cross_reactivity` emits a `major` `CROSS_REACTIVITY` warning unless `"beta_lactam"` is explicitly documented as the patient's allergy.
- **Pairwise Interactions & Duplicate Therapy**: checks proposed vs. current medications for `contraindicated`/`major`/`moderate` interactions and proposed-vs-proposed duplicate drug classes.
- **Unknown Drugs**: missing KB entries always emit a `warning` (`NOT_IN_KB`), never silence.

---

## 4. Live Drug Lookup & SQLite TTL Cache (`app/services/drug_lookup.py`)

`lookup_drug_online(drug_name)` resolves in strict order:
1. **Local KB** (`data/drug_knowledge.json`) → `source="local_kb"`, `cached=False`, zero network calls.
2. **SQLite `drug_cache`** (`drug_key`, `payload_json`, `fetched_at`, `expires_at`, 7-day UTC TTL) → `cached=True`.
3. **Live External APIs** (when `allow_network=True` and `not DEMO_MODE or LIVE_DRUG_LOOKUP`):
   - **NIH NLM RxNorm** (`rxcui.json` + `properties.json`) with `httpx.AsyncClient(timeout=4.0)`.
   - **OpenFDA Drug Label API** (`drug/label.json`) extracting `generic_name`, `brand_names`, `pharm_class`, `boxed_warning`, `contraindications`, `drug_interactions`, and `warnings`.
4. **Graceful Degradation**: network timeouts, 404s, or disabled network mode return `source="unavailable"` and never raise HTTP 500.

---

## 5. Observability, Security & RBAC

- **Health & Probes**: `GET /health` (integration booleans), `GET /livez` (process liveness), `GET /readyz` (verifies SQLite `SELECT 1` + `kb_drug_count() > 0`, returning 200 or 503).
- **Prometheus Metrics (`GET /metrics`)**: low-cardinality counters (`clinic_requests_total`, `clinic_safety_blocks_total`, `clinic_drug_lookup_total`, `clinic_request_duration_ms_sum`, `clinic_request_duration_ms_count`).
- **Security Headers**: `X-Request-ID`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, strict `default-src 'none'` CSP on JSON API routes, and `script-src 'self'` CSP on static UI pages (with externalized `static/auth.js` login UI and zero inline `<script>` / event handlers).
- **RBAC & Tamper-Evident Audit**: `bcrypt`-hashed passwords, HS256 **PyJWT** tokens (`username` + `role` only, no PII), per-IP SlowAPI rate limiting, tamper-evident hash-chained `audit_log` (`prev_hash` + `SHA-256` `event_hash`, verified via `scripts/verify_audit.py`), typed non-blocking async provider wrappers (`app/integrations/`) with circuit breakers, and fail-closed startup validation when `DEMO_MODE=false`.

---

## 6. Explicit Clinical & Demo Limitations

- **Clinical Decision Support Only**: Not a medical device or autonomous prescriber; every draft prescription and substitution requires licensed clinician review.
- **Knowledge Base Scope**: `data/drug_knowledge.json` covers 45 curated drug entries (Indian-market pharmacology subset, plus 99 seeded inventory SKUs). Drugs outside the KB rely on `NOT_IN_KB` warnings and optional OpenFDA/RxNorm label excerpts, not automated pairwise interaction computation.
- **Regex Memory Extraction**: `extract_allergies_from_memory()` is a best-effort heuristic over free-text Hindsight recalls; structured `patient_profiles` entries remain the authoritative source of truth.
- **Demo Mode**: When `DEMO_MODE=true`, Hindsight calls are no-ops, Groq falls back to deterministic symptom rules, and default demo accounts (`doctor_demo`, `pharmacist_demo`, `owner_demo`) are seeded automatically. Never run `DEMO_MODE=true` in production.
- **Security & Evaluation Limitations**: Bearer JWTs are stateless until expiry (`JWT_EXPIRE_HOURS`, no server-side denylist); `benchmarks/` uses synthetic in-house test cases rather than external clinical validation; and OTLP trace span export requires a configured `OTEL_EXPORTER_OTLP_ENDPOINT` collector.
