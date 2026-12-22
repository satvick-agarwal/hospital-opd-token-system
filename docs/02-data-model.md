# 02 — Data Model & Schema

> Section numbers match `PRD.md` (the full archive). Other docs and ROADMAP.md refer to them as §N.

## 5. Data Model & Schema Specification

PostgreSQL 16; SQLAlchemy 2.0 async; Alembic migrations. All PKs are UUID unless stated. All `*_at` are `TIMESTAMPTZ` (UTC). All `*_paise` are `BIGINT`. `slot_date` is a `DATE` in IST business time.

### 5.1 Enums

| Enum | Values |
|---|---|
| `token_status` | `BOOKED, MISSED, IN_CONSULTATION, SAME_DAY_FOLLOWUP, COMPLETED, CARRIED_FORWARD, CANCELLED, EXPIRED` |
| `token_source` | `PAID, PASS` |
| `outcome_type` | `COMPLETE, SAME_DAY_FOLLOWUP, MULTI_DAY_FOLLOWUP` |
| `pass_type` | `CARRIED_FORWARD, MULTI_DAY_FOLLOWUP` |
| `pass_status` | `ACTIVE, REDEEMED, EXPIRED, REVOKED` |
| `hold_status` | `ACTIVE, CONFIRMED, EXPIRED, RELEASED, FAILED` |
| `payment_status` | `CREATED, CAPTURED, FAILED, LATE_CAPTURE, REFUND_PENDING, REFUNDED, PARTIALLY_REFUNDED, REFUND_FAILED, AMOUNT_MISMATCH` |
| `ledger_event_type` | `PAYMENT_CAPTURED, PAYMENT_FAILED, LATE_CAPTURE, REFUND_PROCESSED, REFUND_FAILED, AMOUNT_MISMATCH` |
| `refund_reason` | `PATIENT_CANCEL, SESSION_CANCEL, CARRY_FORWARD_EXPIRY, LATE_CAPTURE, AMOUNT_MISMATCH` |
| `refund_status` | `PENDING, SUBMITTED, PROCESSED, FAILED` |
| `session_status` | `OPEN, CANCELLED, CLOSED` |
| `sex_type` | `MALE, FEMALE, OTHER` |
| `actor_type` | `PATIENT, DOCTOR, SYSTEM, ADMIN_CLI` |
| `audit_action` | `CLOSE_WITHOUT_SCAN, GRACE_REOPEN, MANUAL_PULL_IN, FOLLOWUP_PASS_ISSUED, SESSION_CANCEL, LATE_CAPTURE, AMOUNT_MISMATCH, POLICY_CHANGE, EOD_STEP` |

### 5.2 Tables

**`hospitals`** — PK `hospital_id`. Columns: `name`, `timezone` (default `Asia/Kolkata`), `eod_cutoff_time TIME`, `booking_horizon_days` (default 7), policy fields from §3.8. **CHECK** `expiry_deduction_pct BETWEEN 0 AND 50`, `expiry_max_deduction_pct <= 50`, `cancel_refund_pct BETWEEN 0 AND 100`, `carry_forward_days >= 0`.

**`doctors`** — PK `doctor_id`; FK `hospital_id`; `name`, `department` (text; becomes FK in scale-out), `email` **UNIQUE** (case-insensitive: `UNIQUE (lower(email))`), `password_hash` (Argon2id), `consult_fee_paise`, `avg_consult_minutes`, `is_active`.

**`doctor_sessions`** — PK `session_id`; FK `doctor_id`; `slot_date`, `start_time`, `end_time`, `window_minutes`, `capacity`, `tatkal_opens_at TIMESTAMPTZ`, `status session_status`. **UNIQUE (doctor_id, slot_date)**. (Windows are derived deterministically from these fields; capacity per window = `floor(window_minutes/avg_consult_minutes)`.)

**`daily_slot_counters`** — PK **(doctor_id, slot_date)**; `capacity`, `last_token_no INT NOT NULL DEFAULT 0`. CHECK `0 <= last_token_no <= capacity` (hard overbooking guardrail #2).

**`booking_holds`** — PK `hold_id`; `doctor_id`, `slot_date`, `soft_slot_start`, patient snapshot (`patient_name`, `patient_age`, `patient_sex`, `phone_number`), `amount_paise`, `status hold_status`, `expires_at`, `idempotency_key`, `redis_released_at TIMESTAMPTZ NULL`, `created_at`. **UNIQUE (phone_number, idempotency_key)**. Partial index `(expires_at) WHERE status='ACTIVE'` (sweeper). Partial index `(redis_released_at) WHERE status IN ('EXPIRED','RELEASED','FAILED') AND redis_released_at IS NULL`.

**`payments`** — PK `payment_id`; `hold_id` **UNIQUE**; `token_id` + `slot_date` (nullable until confirmed); `gateway_order_id` **UNIQUE**; `amount_paise`; `status payment_status`; `created_at`.

**`payments_ledger`** (append-only) — PK `ledger_id`; `payment_id`; `gateway_event_id TEXT NOT NULL` **UNIQUE** (webhook dedupe, Invariant 3); `event_type ledger_event_type`; `amount_paise`; `raw_payload JSONB`; `signature_valid BOOL`; `received_at`; `processed_at NULL`. Index `(payment_id, received_at)`.

**`tokens`** — PK **(slot_date, token_id)** (partition-ready; `token_id` is also globally unique by UUID). Columns: `hospital_id`, `doctor_id`, `token_number INT`, `soft_slot_start TIME`, `barcode_uid UUID NOT NULL` (UUIDv4), patient snapshot (`patient_name`, `patient_age`, `patient_sex`, `phone_number`), `status token_status`, `source token_source`, `source_pass_id NULL`, `payment_id NULL`, `amount_paise` (0 for pass), `pending_outcome outcome_type NULL`, `followup_days SMALLINT NULL`, timestamps `scan1_at`, `scan2_at`, `completed_at`, `grace_reopened_at`, `pulled_in_at`, `closed_without_scan BOOL`, `redis_released_at NULL`, `created_at`, `updated_at`.
- **UNIQUE (doctor_id, slot_date, token_number)** — legal overbooking guardrail #1 (Invariant 1).
- **UNIQUE (barcode_uid, slot_date)** — partition-compatible; scans always query with `slot_date = today_IST` (partition pruning).
- **CHECK** `token_number >= 1`, `patient_age BETWEEN 0 AND 120`, `(source='PASS') = (source_pass_id IS NOT NULL)`.
- Index `(doctor_id, slot_date, status, token_number)` — queue panels & position math.
- Partial index `(doctor_id, slot_date, token_number) WHERE status = 'BOOKED'` — main FIFO.
- Index `(phone_number, slot_date DESC)` — portal lookup. Partial `(phone_number) WHERE status IN ('BOOKED','MISSED','IN_CONSULTATION','SAME_DAY_FOLLOWUP')` — active tokens.
- Partial `(slot_date) WHERE status IN ('BOOKED','MISSED','SAME_DAY_FOLLOWUP')` — EOD scans.

**`entitlement_passes`** — PK `pass_id`; `pass_type`; `status pass_status`; `phone_number`; `doctor_id`; patient snapshot (`patient_name`, `patient_age`, `patient_sex`); `source_token_id` + `source_slot_date`; `valid_from DATE`, `valid_until DATE`; `redeemed_token_id` + `redeemed_slot_date` NULL; `created_at`, `updated_at`. CHECK `valid_from <= valid_until`. **UNIQUE (source_token_id, source_slot_date, pass_type)** (one pass per source per type → EOD idempotency; also enforces `PASS_ALREADY_ISSUED`). Partial index `(phone_number, doctor_id) WHERE status='ACTIVE'` (auto-detect). Partial index `(valid_until) WHERE status='ACTIVE'` (expiry jobs).

**`refunds`** — PK `refund_id`; `payment_id`; `token_id`+`slot_date` NULL; `reason refund_reason`; `gross_paise`, `deduction_paise`, `net_paise` (CHECK `net = gross − deduction`, `deduction <= gross*0.5` except 100% reasons where deduction = 0); `status refund_status`; `gateway_refund_id NULL`; timestamps. **UNIQUE (payment_id, reason)** (idempotent refund creation).

**`prescriptions`** — PK `(token_id, slot_date, revision)`; `doctor_id`; `content JSONB`; `content_sha256`; `signed_at NULL`; `created_at`. Revisions are immutable once signed.

**`token_events`** — PK `event_id`; `token_id`+`slot_date`; `from_status NULL`, `to_status`, `actor_type`, `actor_id NULL`, `reason NULL`, `at`. Index `(token_id, at)`.

**`audit_logs`** — PK `audit_id`; `action audit_action`; `actor_type`, `actor_id`; `doctor_id NULL`; `token_id`+`slot_date` NULL; `reason`, `details JSONB`; `at`. Append-only (no UPDATE/DELETE grants to app role). Index `(action, at)`, `(token_id)`.

**`eod_job_runs`** — PK `run_id`; `hospital_id`, `business_date`, `step SMALLINT (1..4)`, `status (PENDING|RUNNING|DONE|FAILED)`, `rows_affected`, `attempts`, `last_error`, `started_at`, `finished_at`. **UNIQUE (hospital_id, business_date, step)**.

### 5.3 Referential-Integrity & Partition-Readiness Rules

| ID | Rule |
|---|---|
| DM-1 | Every child of `tokens` stores **`slot_date` next to `token_id`** and uses a composite FK `(slot_date, token_id)`. This lets `tokens` convert to a partitioned table with no child-table redesign. |
| DM-2 | All token constraints include `slot_date`. Conversion plan: `PARTITION BY RANGE (slot_date)` monthly; partitions pre-created ≥ 3 months ahead by a maintenance job (scale-out, §10). |
| DM-3 | `token_events`, `audit_logs`, `payments_ledger` are append-only and range-partitionable by time. |
| DM-4 | The application DB role has no `DELETE` on `tokens`, `payments_ledger`, `audit_logs`, `token_events`, `prescriptions`. |
| DM-5 | Phone numbers are never unique in any table except as part of `booking_holds (phone_number, idempotency_key)`. There is no patient/user table. |
| DM-6 | Alembic is the only schema mechanism; migrations are forward-only in CI and reviewed for lock impact. |

**Acceptance criteria**

- AC-DM-1: Direct SQL inserting a second token with the same `(doctor_id, slot_date, token_number)` fails with unique violation.
- AC-DM-2: Direct SQL incrementing `last_token_no` above `capacity` fails the CHECK.
- AC-DM-3: Inserting a duplicate `gateway_event_id` fails.
- AC-DM-4: `EXPLAIN` of the main-queue query uses the partial `BOOKED` index; of the portal lookup uses the phone index.
- AC-DM-5: Migration test converts `tokens` to monthly partitions on a copy of seeded data with all constraints preserved and all application tests green (scale-out readiness gate).
