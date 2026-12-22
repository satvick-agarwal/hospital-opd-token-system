# 05 — EOD Jobs, Non-Functional Requirements & Load Test

> Section numbers match `PRD.md` (the full archive). Other docs and ROADMAP.md refer to them as §N.

## 8. Automated Nightly EOD Jobs

### 8.1 Orchestration

- ARQ cron `eod_dispatcher` ticks **every 5 minutes**. For each hospital with `now_IST ≥ eod_cutoff_time` and no `DONE` run for `business_date = today_IST`, it enqueues `eod_run(hospital_id, business_date)`.
- `eod_run` executes **steps 1→4 strictly in order**; step *n+1* starts only when step *n* is `DONE` (tracked in `eod_job_runs`, `UNIQUE (hospital_id, business_date, step)`).
- Each step processes in **batches** (≤ 500 rows, ordered by `(doctor_id, slot_date, token_number)`), each batch in its own transaction using the standard `FOR UPDATE` + state-machine validation (SM-1..SM-3). Each token transition writes `token_events` (`actor_type=SYSTEM`). Each step completion writes an `audit_logs` row (`EOD_STEP`).

### 8.2 Steps

| # | Step | Selection | Action | Idempotency |
|---|---|---|---|---|
| 1 | Close open Same-Day Follow-Ups | `status='SAME_DAY_FOLLOWUP' AND slot_date <= business_date` | → `COMPLETED` (`completed_at=now`, no pass) | Re-run finds none |
| 2 | Convert unused tokens | `status IN ('BOOKED','MISSED') AND slot_date <= business_date` | → `CARRIED_FORWARD`; insert pass `CARRIED_FORWARD` with `valid_from = slot_date+1`, `valid_until = slot_date + carry_forward_days` | `UNIQUE (source_token_id, source_slot_date, pass_type)` + `ON CONFLICT DO NOTHING`; status guard |
| 3 | Expire overdue Carry-Forwards & refund | passes `pass_type='CARRIED_FORWARD' AND status='ACTIVE' AND valid_until < business_date` | Pass → `EXPIRED`; source token `CARRIED_FORWARD → EXPIRED`; if token has a payment: insert `refunds` (`CARRY_FORWARD_EXPIRY`, `net = gross − deduction` per policy, deduction ≤ 50%) and enqueue `execute_refund` | `UNIQUE (payment_id, reason)`; status guards |
| 4 | Expire unused Multi-Day passes | `pass_type='MULTI_DAY_FOLLOWUP' AND status='ACTIVE' AND valid_until < business_date` | Pass → `EXPIRED`; **no refund** (₹0) | Status guard |

`slot_date <= business_date` (rather than `=`) gives self-healing catch-up if a prior night failed. Passes always take `valid_until` from the token's own `slot_date`, never from the run date, so catch-up runs produce identical results.

Because step 3/4 evaluate `valid_until < business_date` at the cutoff of `business_date`, a pass is marked `EXPIRED` (and refunded) up to ~one day after its last valid day. This lag is intentional and harmless: redemption always enforces `valid_until ≥ today_IST` independently (FR-PS-6).

### 8.3 Failure Recovery

| ID | Rule |
|---|---|
| EOD-1 | A failing step is retried by ARQ with exponential backoff (max 5 tries); `eod_job_runs.status=FAILED`, `last_error` stored, alert emitted. Later steps do not run. |
| EOD-2 | Batch transactions are independent; a crash mid-step leaves committed batches intact and the next attempt resumes naturally (selection excludes already-transitioned rows). |
| EOD-3 | On worker startup, `eod_dispatcher` also scans the last **7** business dates for missing/FAILED runs and executes them in chronological order. |
| EOD-4 | Concurrency control: `eod_run` takes a Postgres advisory lock `pg_try_advisory_lock(hash(hospital_id, business_date))`; a second concurrent run exits without effect. |
| EOD-5 | Refund dispatch failures never fail the EOD step: refund rows are created transactionally and executed by `execute_refund` with its own retries. |

**Acceptance criteria**

- AC-EOD-1: Running the full EOD twice yields identical DB state (row counts, statuses, one pass per source token, one refund per `(payment, reason)`).
- AC-EOD-2: Killing the worker mid-step 2 and restarting converges to the same final state as an uninterrupted run.
- AC-EOD-3: Seed 4 tokens (unscanned `BOOKED`, `MISSED`, open `SAME_DAY_FOLLOWUP`, expired carry-forward) → after EOD: `CARRIED_FORWARD` ×2 with passes, `COMPLETED`, `EXPIRED` with refund row respectively.
- AC-EOD-4: A `MULTI_DAY_FOLLOWUP` pass with `valid_until < business_date` becomes `EXPIRED` with zero refund rows.
- AC-EOD-5: Timestamps near midnight IST/UTC boundary (e.g. 18:45 UTC = 00:15 IST) resolve to the correct IST `business_date`.

## 9. Non-Functional Requirements & Verification Criteria

### 9.1 Security

| ID | Requirement |
|---|---|
| NFR-S1 | JWT cookies `HttpOnly; Secure; SameSite=Strict`; CSRF double-submit on mutating cookie-auth routes (AUTH-8). |
| NFR-S2 | Secrets (`JWT_PATIENT_KEY`, `JWT_DOCTOR_KEY`, `OTP_PEPPER`, `PAYMENT_WEBHOOK_SECRET`, DB/Redis creds) come from environment/secret store, never from code or logs. |
| NFR-S3 | PII (name, age, sex, phone) is never written to logs unmasked (phones masked `+91XXXXXX3210`); barcodes contain no PHI. |
| NFR-S4 | Webhook signature check is constant-time; invalid signature never touches business tables. |
| NFR-S5 | Argon2id parameters ≥ `m=64 MiB, t=3, p=1` (tunable); passwords never logged. |
| NFR-S6 | CORS limited to the configured web origin; strict security headers (CSP, `X-Content-Type-Options`, `Referrer-Policy`); SSE routes require auth. |
| NFR-S7 | All doctor/patient queries are scoped (AUTH-4/6); IDOR tests are part of CI. |
| NFR-S8 | Audit rows are append-only; app DB role cannot update or delete them. |

### 9.2 Idempotency & Consistency

| ID | Requirement |
|---|---|
| NFR-I1 | `POST /bookings`, `/bookings/redeem-pass`, `/me/tokens/{id}/cancel`: `Idempotency-Key` mandatory; Redis cache **10 min**; scoped per phone; request-hash mismatch → `422`. |
| NFR-I2 | Webhooks: dedupe by `UNIQUE (gateway_event_id)`; processing job idempotent. |
| NFR-I3 | Refund creation idempotent by `UNIQUE (payment_id, reason)`; gateway refund call idempotent by `refund_id`. |
| NFR-I4 | Capacity release idempotent via `rel:` markers. |
| NFR-I5 | Token numbering exclusively via `UPDATE daily_slot_counters … RETURNING` inside the confirmation transaction; `MAX(token_number)+1` is forbidden (lint/grep check in CI). |
| NFR-I6 | Every token state change uses `SELECT … FOR UPDATE` + server-side state machine. |

### 9.3 Timezone Discipline

| ID | Requirement |
|---|---|
| NFR-T1 | All timestamps stored as UTC `TIMESTAMPTZ`; the DB session timezone is UTC. |
| NFR-T2 | `slot_date`, Tatkal opening (`tatkal_opens_at`), EOD cutoff, `business_date`, pass validity, and "today" are evaluated in `Asia/Kolkata` via one shared helper (`ist_today()`, `ist_now()`); no module may call naive `date.today()`/`datetime.now()`. |
| NFR-T3 | UI displays IST; APIs return UTC ISO-8601 plus `slot_date` (IST date) as a string. |
| NFR-T4 | Tests freeze time across IST midnight and DST-less boundaries to prove date logic. |

### 9.4 Performance Targets (reference node: 4 vCPU / 8 GB, Docker Compose)

| Path | Target |
|---|---|
| Overflow rejection (`409 SLOT_SOLD_OUT`/`WINDOW_FULL`) | **< 50 ms** server-side (p99) during the Tatkal burst |
| Successful reservation (`POST /bookings`) | p95 ≤ 250 ms |
| Webhook acknowledge | p95 ≤ 100 ms |
| Webhook → token `CONFIRMED` (end-to-end) | p95 ≤ 2 s |
| Doctor scan endpoint | p95 ≤ 150 ms |
| DB commit → patient SSE delivery | p95 ≤ 1 s |
| Concurrent SSE connections (MVP) | ≥ 1,000 |
| HTTP 5xx on expected business conditions | **0** |

### 9.5 Observability

Structured JSON logs with `request_id`; metrics: reservation outcomes (`reserved/sold_out/window_full`), hold gauge, sweeper lag, webhook duplicates, `late_capture_total`, `token_illegal_transition_total`, refund queue depth, EOD step durations, Redis↔Postgres capacity drift gauge. Health endpoints `/healthz` (liveness) and `/readyz` (Postgres, Redis, counter-readiness).

### 9.6 Exact 500-User Locust Load-Test Pass Criteria

**Scenario:** one doctor, one `slot_date`, `capacity = 50` (single arrival window of capacity 50 so day-level exhaustion is the binding constraint), `tatkal_opens_at = 10:00:00 IST`. **500 concurrent Locust users** are pre-authenticated (OTP via simulator) and begin spawning requests at **10:00:00**. After a `SLOT_SOLD_OUT`, a user retries every 1–3 s (jittered) for the test duration (≥ `hold_ttl + 60 s`, default profile ≈ 7 min) so released capacity is re-contested.

**Behavior quotas** (applied by the harness to users who **obtain a hold**, deterministic with a fixed seed; rounding up for the 2% cohort so ≥ 1 occurs): **10 % abandon** (never pay), **2 % `DELAYED_SUCCESS`**, remainder `INSTANT_SUCCESS`. The full-profile run uses the real 300 s hold TTL; a fast profile (TTL 20 s, `MOCK_DELAYED_SECONDS=25`) MAY run in CI smoke but does not replace the full-profile acceptance run.

| # | Criterion (all MUST pass) | How verified |
|---|---|---|
| LT-1 | `COUNT(tokens) ≤ 50` at **every** sampling instant (5 s cadence) and `= 50` at test end | SQL sampler |
| LT-2 | Token numbers are exactly `{1..50}`, contiguous, **zero duplicates** | SQL: `COUNT(DISTINCT token_number) = MAX = COUNT = 50` |
| LT-3 | **Zero HTTP 5xx** (no 500s) across all endpoints | Locust failure report + API logs |
| LT-4 | Overflow responses are `409 SLOT_SOLD_OUT` with server-side latency **< 50 ms** (p99) | `X-Process-Time` header / metrics histogram |
| LT-5 | Every abandoned hold is `EXPIRED` in Postgres **and** its capacity back in Redis within **30 s after `expires_at`** | Per-hold timestamps: `redis_released_at − expires_at ≤ 30 s` |
| LT-6 | Capacity invariant `redis_rem + tokens(not CANCELLED) + active_holds = 50` holds at every sample | Sampler |
| LT-7 | Every `DELAYED_SUCCESS` payment has a ledger `LATE_CAPTURE`, a `refunds` row (`LATE_CAPTURE`, 100%), `payments.status = REFUNDED`, and **zero** additional token for it | SQL |
| LT-8 | Zero double charges: `captured_payments − refunded_payments = 50 × fee` | SQL ledger sum |
| LT-9 | Each user receives at most one token per successful payment; duplicate webhook deliveries produce 0 extra rows | SQL |
| LT-10 | Final Redis `slot:rem = 0`, no `ACTIVE` holds remain, no orphan Redis hold keys | Post-test check |

### 10.2 Scale-Out Mapping (no domain rewrite)

| Concern | MVP | Scale-out (already designed-for) |
|---|---|---|
| API | 1–2 uvicorn workers, stateless | N pods behind LB; HPA on CPU/RPS; no sticky sessions (JWT cookie) |
| Redis | Single node | **Redis Cluster**; all `slot:*`, `hold:*`, `rel:*`, `queue:*` keys use `{doctor_id}` → each Lua script is single-slot; doctors spread across shards |
| PostgreSQL | One primary | **PgBouncer** (transaction pooling; no session-state reliance — advisory locks use `pg_try_advisory_xact_lock`); read replicas for `/me/*`, catalog, doctor panels; **monthly range partitions** on `tokens` (PK `(slot_date, token_id)`, composite child FKs already in place), time-partitioned ledgers/audits |
| Webhooks | HTTP → ledger → ARQ | Same HTTP handler; ledger insert + **Kafka topic** `payment-events` keyed by `order_id`; consumers replace the ARQ job body unchanged |
| Cron | ARQ cron | Leader-elected scheduler; EOD sharded per hospital/department; advisory locks retained |
| SSE | Per-worker Redis subscription | Dedicated SSE gateway tier; channel fan-out per `(doctor, date)`; patient streams sharded by phone-hash |
| Tatkal windows | Per-session `tatkal_opens_at` | Department-staggered windows via `doctor_sessions.tatkal_opens_at` set per department (data/config only) |
| Observability | Logs + metrics | Central metrics, tracing, alerting on drift, late-capture rate, refund backlog |

**Scale-readiness gates (verified in MVP):** (1) no module reads or writes Redis keys without a hash tag; (2) FastAPI process holds no per-request state; (3) every token constraint contains `slot_date` (AC-DM-5); (4) webhook processing is only ever invoked through the job interface; (5) no `MAX()+1` numbering; (6) no advisory session-level locks.

### 10.4 Definition of Done (MVP)

1. All FR/AC items in §3–§8 have automated tests (unit, integration with real Postgres + Redis, and property tests for the state machine) and pass in CI.
2. `docker compose up` brings up `web, api, worker, postgres, redis` with seeded demo hospital/doctors/sessions.
3. The full-profile Locust run (§9.6) passes LT-1…LT-10 and its report is archived.
4. Scale-readiness gates (§10.2) pass static/CI checks.
