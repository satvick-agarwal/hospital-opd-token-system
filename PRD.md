# PRD — Hospital Tokenizing & Direct-to-Doctor OPD Queue System

## 1. Document Control & Executive Summary

### 1.1 Document Control

| Field | Value |
|---|---|
| Document | `PRD.md` — Product Requirements Document |
| Version | 1.0 (Locked Baseline) |
| Status | Approved for engineering; single source of truth for `AGENTS.md`, `ROADMAP.md` and autonomous AI coding sessions |
| Authors | Principal Product Manager; Staff Backend Architect |
| Normative language | **MUST / MUST NOT / SHOULD / MAY** per RFC 2119. Every MUST is testable. |
| Money | Integer **paise** (INR). No floating point anywhere in money paths. |
| Time | Stored as UTC `TIMESTAMPTZ`; business time evaluated in `Asia/Kolkata` (IST). See §9.3. |

**Notation used in this document**

- In Redis key templates, `{doctor_id}` means **literal curly braces around the doctor's UUID** (a Redis Cluster hash tag), e.g. `slot:rem:{7c1e…}:2026-12-22`. Angle brackets (`<slot_date>`) are ordinary placeholders.
- `jwt.sub` = patient phone number (E.164). `jwt.doctor_id` = doctor UUID.
- "Hold" = a 5-minute capacity reservation prior to payment confirmation.

### 1.2 Vision & Core Flow

A hospital OPD token system that removes the reception bottleneck. A patient (or family member) books online, and walks directly to the doctor's cabin.

**Core flow:** `Book → OTP Verify → Pay (or Redeem ₹0 Pass) → Receive Dynamic Barcode → Bypass Reception → Direct-to-Doctor Consultation`.

Built for realistic Indian hospital OPD workflows: diagnostic / blood-report return loops, ad-hoc interruptions, several family members booking from one phone number, and IRCTC-Tatkal-style morning booking bursts when slots open.

**Hard product constraints (non-negotiable)**

1. There are **no patient accounts, user IDs or passwords**. Patient identity is an OTP-verified mobile number only.
2. `phone_number` is a **lookup key**, never a unique patient profile.
3. **One barcode per token.** No second ("closing") barcode is ever issued.
4. **Only the doctor scans.** Patients never scan anything.
5. **No rigid automated re-entry/insertion math** for latecomers or returning report patients. The doctor manually manages the Missed Pool and Side Queue.
6. Zero paid external APIs: payment and OTP delivery are simulated by in-repo components that behave like production integrations (§7.5).

### 1.3 Dual-Scope Strategy — "Build Small, Architect Large"

| Dimension | Executable MVP (built & verified) | Enterprise Scale-Out Path (designed-for, not built) |
|---|---|---|
| Deployment | Single-node **Docker Compose**: `web` (React), `api` (FastAPI), `worker` (ARQ), `postgres`, `redis`, `mock-gateway` mounted inside `api` | Kubernetes; N stateless API pods; dedicated worker pools |
| Scale target | 1 reference doctor × 50 slots, **500 concurrent Tatkal users** (Locust) | **500 doctors × 100–150 patients/day = 50,000–75,000 daily tokens**, department-staggered Tatkal windows |
| Redis | Single Redis 7 instance | Redis Cluster; all slot/hold keys already carry `{doctor_id}` hash tag |
| Postgres | Single PostgreSQL 16 | PgBouncer (transaction pooling), read replicas for portal/queue reads, monthly range partitions on `slot_date` |
| Webhooks | HMAC-verified → persisted → **ARQ job** | Same contract; ARQ queue swapped for **Kafka** buffering |
| Opening windows | Per-doctor-session `tatkal_opens_at` | Department-staggered windows (config only; same code path) |
| Code changes to scale | — | **None to domain logic.** Only infra, config and migration of partitions (§10) |

### 1.4 Resolved Ambiguities & Explicit Assumptions

These are the only places this PRD makes a decision the source specs left open. Each is minimal and conflicts with no locked rule.

| ID | Assumption / Resolution |
|---|---|
| A-1 | Refund/cancellation policy lives in **columns on `hospitals`** (the "`hospital_policies`" name in the functional spec is realized as these columns; no separate table). |
| A-2 | **Soft-window capacity** (`floor(window_minutes / avg_consult_minutes)`) is enforced by a secondary Redis counter decremented in the *same atomic Lua script* as the day counter. The day-level counter remains the authoritative hard cap; `UNIQUE (doctor_id, slot_date, token_number)` remains the legal guardrail. |
| A-3 | Token numbers are minted at confirmation in confirmation order (Invariant 5). Queue order is by `token_number`. Arrival windows are guidance; absent patients go to the Missed Pool. |
| A-4 | **Grace Reopen does not change token status.** `COMPLETED` stays terminal. Reopen opens an audited edit window (≤ 30 min after `completed_at`) for prescription revisions and an optional follow-up pass. |
| A-5 | A Multi-Day pass has `valid_from = slot_date + 1 day`, `valid_until = slot_date + N days`, where `N` is doctor-specified (1…`hospitals.max_followup_days`, default 14). Carry-Forward pass: `valid_from = slot_date + 1`, `valid_until = slot_date + carry_forward_days`. |
| A-6 | Cancelling a token that was minted from a ₹0 pass (no money moved) returns the pass to `ACTIVE` if still within validity; otherwise the entitlement is forfeited. |
| A-7 | Patient self-cancel inside the 2-hour cutoff is rejected (`409 CANCEL_WINDOW_CLOSED`); the token continues normally (and carries forward if unused). |
| A-8 | "Free reschedule" for doctor/hospital session cancellation is **out of MVP**; MVP default is 100% auto-refund (`REFUND` mode). |
| A-9 | `NETWORK_DROP` mock mode = the browser never receives the checkout result, but the gateway **does** deliver the signed webhook (at-least-once, possibly duplicated). It proves confirmation is independent of the frontend and that dedupe works. |
| A-10 | Hospital-level operations without a UI in scope (seeding hospitals/doctors/sessions, hospital-initiated session cancel, policy edits) are performed via a protected admin CLI in the MVP. No admin web surface is built. |

### 1.5 Glossary

| Term | Meaning |
|---|---|
| Token | One confirmed booking: a queue number for (doctor, date) with exactly one barcode. |
| Pass (Entitlement) | A ₹0 right to book one fresh token with a given doctor. Types: `CARRIED_FORWARD`, `MULTI_DAY_FOLLOWUP`. |
| Hold | Time-boxed (5 min) capacity reservation created before payment. |
| Soft slot / window | Arrival-guidance window (e.g. 30 min = 3 patients at 10 min each). |
| Side Queue | Doctor panel of `SAME_DAY_FOLLOWUP` tokens awaiting the patient's return. |
| Missed Pool | Doctor panel of `MISSED` tokens (patient absent when called). |
| Scan 1 / Scan 2 | Consultation start (Rx auto-fill) / wrap-up (outcome lock-in) by the doctor. |

---

## 2. System Surfaces & User Personas

### 2.1 Personas

| Persona | Description | Needs |
|---|---|---|
| **Patient / Family Member** ("Ramesh, booking for his mother and son from one phone") | Non-technical, mobile-first, often on poor networks. | Fast booking, one phone → many patients clearly labeled, no password, live queue position, no accidental double payment. |
| **Doctor** | Works in a cabin with a USB HID barcode scanner and a PC. Time-pressured. | Zero-friction scanning, auto-filled Rx pad, a queue that never stalls, manual control of Missed Pool / Side Queue. |
| **Hospital Operator** (MVP: CLI only) | Configures hospital policy, doctors, sessions. | Safe defaults, configurable refund/carry-forward rules. |
| **Platform Engineer** | Runs and verifies the system. | Deterministic invariants, observable failure modes, reproducible load test. |

### 2.2 Surface Matrix

| # | Surface | Primary User | Authentication | Core Responsibilities |
|---|---|---|---|---|
| 1 | **Public Booking Page** | Patients / Family | Inline mobile OTP at checkout (issues a patient session) | Select doctor, date, soft slot; enter Name, Age, Sex, Mobile; verify OTP; auto-detect free passes; pay or redeem ₹0 pass; receive the single dynamic barcode. |
| 2 | **Patient Phone Portal — "My Tokens & Follow-Ups"** | Patients / Family | Stateless Mobile Number + OTP | View active barcodes and live "Now Serving Token #X" for every patient under the number; cancel eligible tokens; rebook Carry-Forward tokens; book ₹0 Multi-Day Follow-Ups. |
| 3 | **Doctor's Workspace** | Doctors only | Email + Password (Argon2id) → doctor JWT | Main FIFO Queue, Side Queue, Missed Pool panels; Scan 1 / Scan 2; digital Rx; outcome selection; audited "Close Without Scan"; 30-minute Grace Reopen. |

### 2.3 Authentication & Access-Isolation Rules

| ID | Requirement |
|---|---|
| AUTH-1 | Patient OTP: 6 digits, stored in Redis as **HMAC-SHA256(pepper, phone‖otp)** via `SETEX 300`. Plaintext OTP is never stored or logged outside the dev-console simulator. |
| AUTH-2 | OTP limits (defaults, configurable): max 3 sends per phone / 10 min; max 10 sends per IP / hour; 30 s resend cooldown; 5 verification attempts per OTP, after which the OTP is invalidated. Violations → `429` with `Retry-After`. |
| AUTH-3 | Successful verification issues a **patient JWT** (`aud=patient`, `sub=<E.164 phone>`, TTL **30 min**) in an `HttpOnly; Secure; SameSite=Strict` cookie. Same cookie serves Surface 1 (post-OTP) and Surface 2. No refresh token; expiry requires a new OTP. |
| AUTH-4 | **Every** patient-scoped query MUST filter by `phone_number = jwt.sub`. Accessing another number's token/pass returns `404` (never `403`) to avoid existence leaks. |
| AUTH-5 | Doctor login: Email + Password verified with **Argon2id**. Issues **doctor JWT** (`aud=doctor`, `doctor_id`, TTL 8 h default) in an `HttpOnly; Secure; SameSite=Strict` cookie. Login rate-limit: 5 failures / 15 min per (IP, email); then lockout 15 min. |
| AUTH-6 | Every doctor endpoint MUST scope by `jwt.doctor_id`. A barcode/token belonging to another doctor returns `404`. |
| AUTH-7 | Patient and doctor JWTs use **separate signing keys and distinct `aud`**; a token of one audience MUST be rejected by the other's endpoints. |
| AUTH-8 | Mutating endpoints authenticated by cookie require a double-submit CSRF header (`X-CSRF-Token`). Webhook endpoints are exempt (HMAC-authenticated). |
| AUTH-9 | There is **no patient registration, password, profile or user table**. |

**Acceptance criteria**

- AC-AUTH-1: *Given* a patient JWT for phone P1, *when* it requests a token owned by P2, *then* response is `404`.
- AC-AUTH-2: *Given* a patient JWT, *when* it calls any `/doctor/*` endpoint, *then* response is `401`.
- AC-AUTH-3: *Given* OTP request #4 for the same phone within 10 min, *then* `429`.
- AC-AUTH-4: *Given* 6 wrong OTP attempts, *then* the OTP is invalid even if the 6th is correct.
- AC-AUTH-5: *Given* Doctor A's JWT and Doctor B's barcode, *when* scanned, *then* `404` and no state change.

---
## 3. Functional Requirements & Acceptance Criteria

Requirement IDs: `FR-<area>-<n>`. Acceptance criteria (AC) are binary pass/fail.

### 3.1 Surface 1 — Booking & Free-Pass Auto-Detection

**FR-BK-1 Mandatory fields.** A booking MUST capture `patient_name`, `patient_age`, `patient_sex`, `phone_number` (OTP-verified), `doctor_id`, `slot_date`, `soft_slot_start`. Validation: name 2–80 chars; age 0–120 integer; sex ∈ {`MALE`,`FEMALE`,`OTHER`}; phone normalized to E.164 (`+91…`); `slot_date` ≥ today (IST) and inside the booking horizon; `soft_slot_start` MUST be a valid window of that doctor's session and its end MUST be in the future.

**FR-BK-2 OTP before money.** The server MUST reject `POST /bookings` and `POST /bookings/redeem-pass` unless a valid patient JWT exists and `jwt.sub == phone_number` in the request.

**FR-BK-3 Tatkal gating.** Reservation MUST be rejected with `403 BOOKING_NOT_OPEN` before the session's `tatkal_opens_at` (evaluated in IST). Slot counters are provisioned *before* opening, so opening is purely a time check, never a counter mutation.

**FR-BK-4 Free-pass auto-detection.** Immediately after OTP verification on the Public Booking Page, the client MUST call `GET /bookings/eligible-passes?doctor_id=` . The server returns every `ACTIVE` pass for `(jwt.sub, doctor_id)` with `valid_from ≤ today_IST ≤ valid_until`. If ≥ 1 exists, the UI MUST show for each: *"You have a free pass for [Patient Name] with Dr. [Name] — apply it for ₹0?"*. Accepting calls redeem-pass (₹0, no payment). Declining proceeds to paid checkout.

**FR-BK-5 Pass patient identity is immutable.** A redeemed pass uses the pass's stored patient snapshot (name/age/sex); the client cannot substitute another patient.

**FR-BK-6 Single barcode.** On confirmation exactly one `barcode_uid` (UUIDv4, opaque, no PHI) is created; the QR encodes `barcode_uid` only. The barcode is static in value, **dynamic in behavior** (what a scan does is decided by server-side token state).

**FR-BK-7 Paid flow.**
1. `POST /bookings` (+`Idempotency-Key`) → atomic Redis reservation (§6.2) → Postgres hold + `payments` row → mock gateway order → response `{hold_id, expires_at, payment: {order_id, checkout_url}}`.
2. Patient pays at the (mock) gateway.
3. Gateway sends a signed webhook → ARQ job confirms (§6.4). The frontend callback is **informational only**.
4. Frontend shows "Confirming payment…" and reads `GET /bookings/{hold_id}` (and the booking SSE hint) until `CONFIRMED`, `FAILED` or `EXPIRED`.

**FR-BK-8 Pass flow (₹0).** `POST /bookings/redeem-pass` runs the same Redis reservation, then — in one Postgres transaction — locks the pass, mints the token, marks the pass `REDEEMED`. On any failure the reservation is released.

**Acceptance criteria**

- AC-BK-1: *Given* no JWT, *when* `POST /bookings`, *then* `401` and Redis counters unchanged.
- AC-BK-2: *Given* now < `tatkal_opens_at`, *when* reserving, *then* `403 BOOKING_NOT_OPEN` and no hold row exists.
- AC-BK-3: *Given* an `ACTIVE` carry-forward pass for (P, Dr X) and P verifies OTP on Surface 1 choosing Dr X, *then* the eligible-passes response includes it and the UI shows the prompt text above.
- AC-BK-4: *Given* a pass for Dr X, *when* redeeming with Dr Y, *then* `409 PASS_DOCTOR_MISMATCH`.
- AC-BK-5: *Given* a frontend "payment success" call without a valid webhook, *then* no token exists (token only from verified webhook).
- AC-BK-6: *Given* two concurrent redemptions of one pass, *then* exactly one token is minted and the other receives `409 PASS_NOT_ACTIVE`.
- AC-BK-7: *Given* confirmation, *then* the response contains exactly one `barcode_uid` and the DB has exactly one token row for the hold.

### 3.2 Soft Time Slots & FIFO Queue

**FR-Q-1** Each doctor session defines `start_time`, `end_time`, `avg_consult_minutes`, `window_minutes` (default 30). Windows are generated as contiguous blocks; window capacity = `floor(window_minutes / avg_consult_minutes)`; day capacity = sum of window capacities (or explicit `capacity` ≤ that sum).

**FR-Q-2** Queue order is strictly FIFO by `token_number` per (doctor, date). Token numbers start at 1, are monotonic, **never reused**, and are minted only at confirmation (§6.4, Invariant 5).

**FR-Q-3** Soft windows give arrival guidance only. No clock-based cutoff rejects a patient who arrives late; the doctor decides via the Missed Pool.

**FR-Q-4 "Now Serving" definition.** `now_serving` = `token_number` of the doctor's token in `IN_CONSULTATION`; if none, the lowest-numbered `BOOKED` token; if none, `null`. A patient's **position** = count of `BOOKED` tokens with a lower `token_number` for the same (doctor, date) + 1. `SAME_DAY_FOLLOWUP`, `MISSED`, and terminal tokens are excluded from position math.

**FR-Q-5 Live queue is push-only.** Waiting patients receive updates via SSE backed by Redis Pub/Sub (§6.6). Clients MUST NOT poll the database or a queue endpoint for live position.

**Acceptance criteria**

- AC-Q-1: Tokens 1..N for one (doctor, date) are unique and contiguous when no cancellations occur.
- AC-Q-2: A cancelled token's number is never assigned to another token.
- AC-Q-3: *Given* token #7 `IN_CONSULTATION` and #8,#9 `BOOKED`, *then* `now_serving=7`; position(#9)=2.
- AC-Q-4: Window with capacity 3 rejects the 4th reservation with `409 WINDOW_FULL` even if day capacity remains.
- AC-Q-5: A state change is reflected on a connected patient SSE stream ≤ 1 s (p95) after DB commit, with zero polling requests.

### 3.3 Surface 2 — Patient Phone Portal

**FR-PP-1** Login: `POST /auth/otp/request` + `POST /auth/otp/verify` (same as AUTH-1..3). No user ID/password fields exist.

**FR-PP-2 Multi-patient disambiguation.** `GET /me/tokens` returns all of the number's tokens (statuses `BOOKED`, `MISSED`, `IN_CONSULTATION`, `SAME_DAY_FOLLOWUP`, plus today's/recent completed) **and** all `ACTIVE` passes. Each item MUST include **Patient Name, Age, Doctor Name, Status** (plus date, soft slot, token number, and — for active tokens — barcode).

**FR-PP-3 Live position.** For each active token the portal shows "Now Serving Token #X" and the patient's position, fed by SSE.

**FR-PP-4 Cancel.** Allowed for `BOOKED` tokens only, per §3.8. Server decides eligibility; UI only reflects it.

**FR-PP-5 Rebook Carry-Forward / book Multi-Day Follow-Up.** Patient picks a pass → picks an available date and soft slot **within `[valid_from, valid_until]`** → redeem-pass → fresh token number + barcode.

**Acceptance criteria**

- AC-PP-1: *Given* phone P has tokens for "Asha, 62" and "Rohan, 8", *then* both are listed with distinct name/age/doctor/status labels.
- AC-PP-2: Redeeming a pass for a date outside its validity window returns `409 PASS_OUT_OF_WINDOW`.
- AC-PP-3: A redeemed pass yields a token whose `token_number` differs from the source token and whose `barcode_uid` is new.
- AC-PP-4: After 30 min the JWT is rejected (`401`) and a new OTP is required.

### 3.4 Surface 3 — Doctor's Workspace: Scan 1 / Scan 2 & Rx

**FR-DR-1 Panels.** Three live panels: **Main FIFO Queue** (`BOOKED`, ordered by token number, with the `IN_CONSULTATION` token pinned on top), **Side Queue** (`SAME_DAY_FOLLOWUP`), **Missed Pool** (`MISSED`). Updated via doctor SSE; no polling.

**FR-DR-2 Scanner input.** Primary: USB HID keyboard-emulating scanner; the workspace keeps a focus-trapped hidden input that captures a scan terminated by `Enter`. Fallback: `html5-qrcode` webcam scan. Client debounces identical consecutive reads (≤ 2 s); the server MUST still handle duplicates safely (409, no double effect).

**FR-DR-3 Scan 1 — Start & Rx auto-fill.** `POST /doctor/scan {barcode_uid}` on a `BOOKED` or `MISSED` token owned by this doctor and dated today (IST) → `IN_CONSULTATION`; response returns Name, Age, Sex, Mobile Number, and server timestamp for the prescription pad. A doctor MAY have only one `IN_CONSULTATION` token at a time (`409 DOCTOR_BUSY` otherwise).

**FR-DR-4 Prescription & signing.** The pad supports draft autosave (`PUT …/prescription`) and signing (`POST …/prescription/sign`). Signing stores an immutable revision with `content_sha256`, `doctor_id`, `signed_at`. Signing is allowed only while the token is `IN_CONSULTATION` (or within Grace Reopen).

**FR-DR-5 Outcome prompt.** After signing, UI MUST require exactly one outcome: `COMPLETE`, `SAME_DAY_FOLLOWUP`, or `MULTI_DAY_FOLLOWUP` (with `followup_days` N, 1…`max_followup_days`). Selection (`POST …/outcome`) stores `pending_outcome`; it does **not** change token status.

**FR-DR-6 Scan 2 — Wrap-up.** `POST /doctor/scan` with the same barcode on an `IN_CONSULTATION` token that has a signed Rx and a `pending_outcome` applies the outcome atomically:
- `COMPLETE` → `COMPLETED`.
- `SAME_DAY_FOLLOWUP` → `SAME_DAY_FOLLOWUP` (moves to Side Queue).
- `MULTI_DAY_FOLLOWUP` → `COMPLETED` **and** creates a `MULTI_DAY_FOLLOWUP` pass (₹0).

Scan on `IN_CONSULTATION` without Rx/outcome → `409 OUTCOME_NOT_SELECTED`.

**FR-DR-7 Close Without Scan.** `POST …/close-without-scan` (requires `reason`) applies the same outcome logic as Scan 2 and writes an `audit_logs` row (`CLOSE_WITHOUT_SCAN`, doctor, token, reason). If no `pending_outcome` exists it defaults to `COMPLETE`.

**FR-DR-8 Missed handling.** `POST …/mark-missed` (`BOOKED → MISSED`). The doctor pulls a patient back by scanning their barcode or via `POST …/pull-in` (manual, audited `MANUAL_PULL_IN`). The main queue pointer simply pauses while the doctor consults the pulled-in patient. **No automated insertion math.**

**Acceptance criteria**

- AC-DR-1: Scan 1 on `BOOKED` returns patient snapshot and sets `IN_CONSULTATION`, `scan1_at` set.
- AC-DR-2: Scan of a `COMPLETED` token returns `409 ILLEGAL_TRANSITION` (body includes current state and hint `GRACE_REOPEN_AVAILABLE` when applicable) and mutates nothing.
- AC-DR-3: Scan 2 before outcome selection → `409 OUTCOME_NOT_SELECTED`.
- AC-DR-4: Outcome `MULTI_DAY_FOLLOWUP`, N=5 on slot_date D → token `COMPLETED` + pass with `valid_from=D+1`, `valid_until=D+5`, `status=ACTIVE`, same phone, doctor, patient snapshot.
- AC-DR-5: Close Without Scan produces exactly one `audit_logs` row and the same resulting state as Scan 2 with the same outcome.
- AC-DR-6: Two simultaneous scans of one `BOOKED` barcode → exactly one succeeds; the other `409`.
- AC-DR-7: Starting a second consultation while one is `IN_CONSULTATION` → `409 DOCTOR_BUSY`.

### 3.5 Same-Day Follow-Up & Side Queue

**FR-SQ-1** Outcome `SAME_DAY_FOLLOWUP` at Scan 2 / Close Without Scan moves the token to the Side Queue and removes it from Main-queue position math. Primary numbering is untouched.

**FR-SQ-2** When the patient returns, the doctor opens them from the Side Queue (click or rescan). A rescan of a `SAME_DAY_FOLLOWUP` token **opens the resolution panel and changes nothing** until the doctor chooses.

**FR-SQ-3** Resolution (`POST …/resolve-side-queue`): `COMPLETED` or `COMPLETED_WITH_PASS` (with N days → Multi-Day pass). Both end in `COMPLETED`.

**FR-SQ-4** EOD auto-close (§8): any still-open `SAME_DAY_FOLLOWUP` for the business date → `COMPLETED` (no pass).

**Acceptance criteria**

- AC-SQ-1: After move to Side Queue, positions of later `BOOKED` tokens decrease accordingly and the token appears in the Side panel only.
- AC-SQ-2: Rescan of a Side-Queue barcode returns the resolution payload and `status` remains `SAME_DAY_FOLLOWUP`.
- AC-SQ-3: `COMPLETED_WITH_PASS` creates exactly one pass.
- AC-SQ-4: EOD job leaves zero `SAME_DAY_FOLLOWUP` tokens for the business date.

### 3.6 Unified Entitlement Passes: Multi-Day Follow-Up & Carry-Forward

**FR-PS-1 Unified model.** Both pass types live in one `entitlement_passes` table, are priced ₹0, are keyed to `(phone_number, doctor_id)` with a patient snapshot, and are redeemed through the same endpoint and code path.

**FR-PS-2 Multi-Day Follow-Up pass.** Created on Scan 2 / Close Without Scan / Side-Queue resolution / Grace Reopen with N days (A-5).

**FR-PS-3 Carry-Forward pass.** An unscanned paid token (`BOOKED` or `MISSED` at EOD) → `CARRIED_FORWARD` and a pass with `valid_until = slot_date + carry_forward_days` (default 2) at no extra charge. Only tokens that were **paid** hold a refund claim; the claim stays attached to the source token's payment.

**FR-PS-4 Fresh token rule.** Redeeming either pass picks an available date/window inside validity and mints a **brand-new** `token_number` and `barcode_uid`. Old numbers/barcodes are never reused or revived. The source `CARRIED_FORWARD` token remains `CARRIED_FORWARD` (state machine: "redeemed into new BOOKED token"); the pass moves `ACTIVE → REDEEMED` and records `redeemed_token_id`.

**FR-PS-5 Redemption eligibility** (all checked under `FOR UPDATE`): pass `ACTIVE`; `jwt.sub == pass.phone_number`; `doctor_id` matches; chosen `slot_date ∈ [max(valid_from, today_IST), valid_until]`; session open; window capacity available.

**FR-PS-6 Expiry.** See §8 (EOD jobs 3 and 4). Redemption MUST additionally check `valid_until ≥ today_IST` so job lag never permits a stale redemption.

**Acceptance criteria**

- AC-PS-1: *Given* paid token T (D) unscanned, *after EOD*, T=`CARRIED_FORWARD` and pass `valid_until = D+2`.
- AC-PS-2: Redeemed token has `source_pass_id` set, `payment_id` null, `amount_paise = 0`.
- AC-PS-3: Pass on `valid_until` day is redeemable that day; the next day returns `409 PASS_EXPIRED` even if the EOD job has not yet run.
- AC-PS-4: Redeeming a `MULTI_DAY_FOLLOWUP` pass never triggers any payment/refund record.

### 3.7 Missed Pool & Grace Reopen

**FR-MG-1 Missed Pool** behavior per FR-DR-8. Unscanned `MISSED` at EOD → `CARRIED_FORWARD`.

**FR-MG-2 Grace Reopen.** `POST …/grace-reopen` is allowed only if `status = COMPLETED` and `now ≤ completed_at + hospitals.grace_reopen_minutes` (default 30). Effects: writes `audit_logs` (`GRACE_REOPEN`), sets `grace_reopened_at`, opens an edit window that **ends at the original `completed_at + 30 min`** (not extended by reopening). Inside the window the doctor MAY (a) add prescription revisions (`revision+1`, previous revisions immutable) and (b) add a follow-up flag, i.e. issue a Multi-Day pass **if none exists for that token**. Token status remains `COMPLETED`; the patient is **not** re-queued and no new token is issued.

**Acceptance criteria**

- AC-MG-1: Reopen at completed_at+29:59 succeeds; at +30:01 returns `409 GRACE_WINDOW_CLOSED`.
- AC-MG-2: After reopen and Rx edit, `prescriptions` has revision 2 and revision 1 is unchanged; one `audit_logs` row exists.
- AC-MG-3: A second pass issuance for the same token returns `409 PASS_ALREADY_ISSUED`.
- AC-MG-4: Token status is `COMPLETED` before, during and after reopen.

### 3.8 Hospital-Configurable Cancellation, Expiry & Refund Policy

Policy fields on `hospitals` (defaults in parentheses):

| Field | Meaning |
|---|---|
| `cancel_cutoff_hours` (2) | Patient may self-cancel only if `now ≤ slot_start − cutoff`. |
| `cancel_refund_pct` (100) | Refund % on valid patient cancel. |
| `session_cancel_resolution` (`REFUND`) | Doctor/hospital session cancel; 100% refund. |
| `carry_forward_days` (2) | Carry-forward validity. |
| `expiry_deduction_type` (`PERCENT`) / `expiry_deduction_pct` (20) / `expiry_deduction_flat_paise` (5000–10000) | Deduction on expired carry-forward; effective deduction MUST NOT exceed `expiry_max_deduction_pct` (50, hard CHECK ≤ 50). |
| `grace_reopen_minutes` (30), `max_followup_days` (14), `eod_cutoff_time` (e.g. 21:00 IST), `hold_ttl_seconds` (300) | Operational config. |

| Scenario | Rule |
|---|---|
| Patient cancels ≥ 2 h before Day-1 soft-slot start | 100% refund to original payment mode (`reason=PATIENT_CANCEL`) |
| Patient cancels < 2 h before | `409 CANCEL_WINDOW_CLOSED` (A-7) |
| Doctor/hospital cancels session | All `BOOKED` tokens → `CANCELLED`; 100% auto-refund (`SESSION_CANCEL`); pass-minted tokens restore their pass (A-6) |
| Missed Day 1, rebooked within window | ₹0 extra |
| Unused past carry-forward expiry | Token & pass → `EXPIRED`; refund = gross − deduction (`reason=CARRY_FORWARD_EXPIRY`) |
| Consultation completed (Scan 1 + Scan 2 / EOD close) | Non-refundable |
| Late webhook after hold expiry | 100% refund (`reason=LATE_CAPTURE`) |

**Refund settlement:** always to the **original payment instrument** via the gateway; settlement timelines (3–7 business days) are communicated in UI copy, not simulated.

**Acceptance criteria**

- AC-RF-1: Cancel at slot−2h00m00s → `CANCELLED` + refund row `net = gross`; at slot−1h59m → `409`.
- AC-RF-2: Expiry with PERCENT 20 on ₹500 → refund ₹400, deduction ₹100; with deduction config > 50% the DB rejects the policy row.
- AC-RF-3: `COMPLETED` token cancel attempt → `409 ILLEGAL_TRANSITION`; no refund row.
- AC-RF-4: Exactly one refund row per `(payment_id, reason)` even if the job runs twice.

### 3.9 Business-Rule Edge-Case Matrix

| # | Situation | Required behavior |
|---|---|---|
| E-1 | One phone, 3 family members, 3 tokens, same doctor/day | Allowed; each token independent; portal labels each |
| E-2 | Same phone has pass for "Asha" and books paid for "Rohan" same doctor | Prompt lists Asha's pass; declining proceeds to payment; never auto-applied |
| E-3 | Patient pays, closes browser | Webhook still confirms; token visible in portal after OTP login |
| E-4 | Patient pays twice (double-click) | Same `Idempotency-Key` → cached response; different key → second hold; no auto-merge |
| E-5 | Webhook duplicates (at-least-once) | Dedupe by `gateway_event_id`; second delivery `200` no-op |
| E-6 | Webhook arrives after hold expiry | `LATE_CAPTURE` + 100% refund; no token (§6.5) |
| E-7 | Hold expires while gateway attempt in flight, then `payment.failed` | No-op on capacity (already released; release is idempotent) |
| E-8 | Patient leaves cabin before Scan 2 | Close Without Scan (audited) |
| E-9 | Patient returns 10 min after `COMPLETED` for a quick doubt | No new token; doctor uses Grace Reopen if edits needed |
| E-10 | Patient absent when called | `BOOKED→MISSED`; manual pull-in later; EOD `→CARRIED_FORWARD` |
| E-11 | Doctor scans a barcode dated yesterday | `409 TOKEN_NOT_TODAY` |
| E-12 | Pass-minted (₹0) token is unscanned on its day | Follows EOD job 2 literally: → `CARRIED_FORWARD` + new pass. It holds **no refund claim** (no payment); at expiry token/pass → `EXPIRED` with no refund record |
| E-13 | Redis restarts and loses counters | Provisioner/reconciler rebuilds counters from Postgres (§6.7) before sessions reopen to traffic |
| E-14 | Clock skew on webhook timestamp | Reject if `|now − t| > 5 min` for replay protection; the DELAYED_SUCCESS mock stamps `t` at send time |

---
## 4. Master Token State Machine

### 4.1 States

`BOOKED`, `MISSED`, `IN_CONSULTATION`, `SAME_DAY_FOLLOWUP`, `COMPLETED`, `CARRIED_FORWARD`, `CANCELLED`, `EXPIRED`. Stored in Postgres enum `token_status`.

### 4.2 Allowed Transitions

| From | To | Trigger / Actor | Guards | Side effects (same transaction unless noted) |
|---|---|---|---|---|
| *(none)* | `BOOKED` | Verified payment webhook job, or pass redemption | Hold `ACTIVE` & unexpired (paid); pass `ACTIVE` & valid (pass) | Mint `token_number` (atomic counter), mint `barcode_uid`, hold→`CONFIRMED` / pass→`REDEEMED`, `token_events`; after commit: publish queue update, remove Redis hold key |
| `BOOKED` | `IN_CONSULTATION` | Doctor Scan 1 | owner doctor; `slot_date = today_IST`; no other `IN_CONSULTATION` | `scan1_at`; Rx pad payload returned |
| `BOOKED` | `MISSED` | Doctor "Mark Missed" | owner doctor | Removed from main position math; publish |
| `BOOKED` | `CARRIED_FORWARD` | EOD job 2 | `slot_date ≤ business_date`, never scanned | Create `CARRIED_FORWARD` pass; refund claim stays on payment |
| `BOOKED` | `CANCELLED` | Patient cancel (≥ cutoff) / session cancel | Policy guards (§3.8) | Refund row (if paid) → refund job; pass restore (if pass-minted); release Redis capacity (idempotent) |
| `MISSED` | `IN_CONSULTATION` | Doctor scan or manual pull-in | owner doctor; today | `scan1_at` (or `pulled_in_at`); audit for manual |
| `MISSED` | `CARRIED_FORWARD` | EOD job 2 | never scanned | Same as `BOOKED→CARRIED_FORWARD` |
| `IN_CONSULTATION` | `SAME_DAY_FOLLOWUP` | Scan 2 / Close Without Scan with outcome `SAME_DAY_FOLLOWUP` | Rx signed; `pending_outcome` set (Close Without Scan defaults to `COMPLETE`) | Moves to Side Queue; publish |
| `IN_CONSULTATION` | `COMPLETED` | Scan 2 / Close Without Scan with outcome `COMPLETE` or `MULTI_DAY_FOLLOWUP` | Same | `completed_at`, `scan2_at` or `closed_without_scan=true` + audit; Multi-Day pass if outcome says so; refund claim extinguished (non-refundable) |
| `SAME_DAY_FOLLOWUP` | `COMPLETED` | Side-Queue resolve, rescan→resolve, or EOD job 1 | owner doctor (manual) | `completed_at`; optional Multi-Day pass (manual only) |
| `COMPLETED` | *(terminal)* | — | — | **Grace Reopen** is an audited edit window, not a status change (A-4) |
| `CARRIED_FORWARD` | *(new `BOOKED` token)* | Pass redemption | pass `ACTIVE`, within window | Source token stays `CARRIED_FORWARD`; pass→`REDEEMED`; a **new** token row is minted |
| `CARRIED_FORWARD` | `EXPIRED` | EOD job 3 | pass `valid_until < business_date` and pass still `ACTIVE` | Pass→`EXPIRED`; policy-deducted refund row (if paid) → refund job |
| `CANCELLED` | terminal | — | — | Triggers automated refund job (if paid) |
| `EXPIRED` | terminal | — | — | Triggers automated refund job (if paid) |

All other `(from, to)` pairs are **illegal**.

### 4.3 State Diagram

```mermaid
stateDiagram-v2
    [*] --> BOOKED: webhook-confirmed / pass redeemed
    BOOKED --> IN_CONSULTATION: Scan 1
    BOOKED --> MISSED: doctor marks absent
    BOOKED --> CARRIED_FORWARD: EOD unscanned
    BOOKED --> CANCELLED: patient/session cancel
    MISSED --> IN_CONSULTATION: scan / manual pull-in
    MISSED --> CARRIED_FORWARD: EOD
    IN_CONSULTATION --> SAME_DAY_FOLLOWUP: Scan 2 outcome=same-day
    IN_CONSULTATION --> COMPLETED: Scan 2 outcome=complete|multi-day
    SAME_DAY_FOLLOWUP --> COMPLETED: Side Queue resolve / EOD auto-close
    CARRIED_FORWARD --> EXPIRED: window elapsed
    CARRIED_FORWARD --> [*]: redeemed into NEW BOOKED token
    COMPLETED --> [*]
    CANCELLED --> [*]
    EXPIRED --> [*]
```

### 4.4 Enforcement Rules

| ID | Rule |
|---|---|
| SM-1 | The transition table is encoded **once** in server code (`TRANSITIONS: dict[Status, set[Status]]`) and used by every mutation path. No endpoint writes `status` directly. |
| SM-2 | Every transition runs in a transaction that begins with `SELECT … FROM tokens WHERE (slot_date, token_id) = … FOR UPDATE`, re-reads `status`, validates against `TRANSITIONS`, then updates. |
| SM-3 | Illegal transition → **`409 Conflict`**, RFC 9457 body `{code:"ILLEGAL_TRANSITION", from, requested, allowed:[…]}`; **no mutation**; WARN log + metric `token_illegal_transition_total`. |
| SM-4 | Every successful transition appends a `token_events` row (`from`, `to`, `actor_type`, `actor_id`, `reason`, `at`). |
| SM-5 | **Lock order** (deadlock avoidance): `daily_slot_counters` → `entitlement_passes` → `tokens` → `payments`/`refunds`. |
| SM-6 | Side effects that touch Redis/SSE happen **after commit** and are idempotent; failures are retried by sweepers (§6.7), never rolled into the DB transaction. |

**Acceptance criteria**

- AC-SM-1: A property-based test enumerates all 8×8 pairs; only those in §4.2 succeed, every other returns `409` and leaves the row (and `token_events`) unchanged.
- AC-SM-2: 100 concurrent conflicting transitions on one token yield exactly one winner and 99 × `409`; `token_events` contains one new row.
- AC-SM-3: Every status change in the DB has a matching `token_events` row.

---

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

---
## 6. Tatkal Concurrency, Redis & Webhook Protocol

### 6.1 Principles

1. **Redis is the gatekeeper** (fast, atomic, absorbs the burst). **PostgreSQL is the legal source of truth** (constraints make overbooking mathematically impossible even if Redis is wrong).
2. Capacity is consumed at **reservation**, kept at **confirmation**, and returned on **expiry / failure / cancel**, always through idempotent paths.
3. The frontend is untrusted. Only an HMAC-verified webhook (or a server-validated pass redemption) can create a token.

### 6.2 Redis Key Schema

Notation: `{doctor_id}` = literal hash-tag braces (§1.1). All keys touched by one Lua script share the same hash tag → same Cluster slot.

| Key | Type | TTL | Purpose |
|---|---|---|---|
| `slot:rem:{doctor_id}:<slot_date>` | int | `slot_date + 3 days` | Remaining day capacity (authoritative gate) |
| `slot:win:{doctor_id}:<slot_date>:<HHMM>` | int | same | Remaining capacity of a soft window (A-2) |
| `hold:{doctor_id}:<hold_id>` | string (JSON: window, phone-hash, order ref) | `hold_ttl_seconds` (300) | Presence marker of a live hold; self-expires |
| `rel:{doctor_id}:<ref_id>` | string | 1 h | **Release marker** (SETNX) making capacity release idempotent; `ref_id` = `hold_id` or `token_id` |
| `queue:state:{doctor_id}:<slot_date>` | hash (`now_serving`, `booked` CSV, `version`) | `slot_date + 2 days` | Latest queue snapshot for SSE-on-connect |
| `queue:pub:{doctor_id}:<slot_date>` | Pub/Sub channel | — | Queue change fan-out |
| `bk:pub:<hold_id>` | Pub/Sub channel | — | Booking status hint (optional SSE) |
| `otp:<sha256(phone)>` | string (HMAC of OTP) | 300 s | OTP |
| `otp:att:<sha256(phone)>` | int | 300 s | Verification attempts |
| `rl:otp:p:<sha256(phone)>`, `rl:otp:ip:<ip>`, `rl:login:<ip>:<sha256(email)>`, `rl:book:<sha256(phone)>` | int (fixed/sliding window) | window | Rate limits |
| `idem:<sha256(phone)>:<key>` | JSON {req_hash, status, response} | **600 s (10 min)** | Idempotency replay cache |
| `idem:lock:<sha256(phone)>:<key>` | string | 30 s | In-flight guard (`SET NX`) |
| `evt:dedupe:<gateway_event_id>` | string | 24 h | Fast-path webhook dedupe (Postgres UNIQUE remains authoritative) |

Counters are provisioned (`SET key value NX`) by the session provisioner **before** `tatkal_opens_at`, from Postgres values; they are never created lazily by a booking request.

### 6.3 Atomic Reservation (Lua) — the Tatkal Gate

```lua
-- reserve.lua
-- KEYS[1]=slot:rem:{doc}:date  KEYS[2]=slot:win:{doc}:date:HHMM  KEYS[3]=hold:{doc}:hold_id
-- ARGV[1]=hold_ttl_seconds     ARGV[2]=hold_payload_json
-- returns: 1 reserved | 0 DAY_SOLD_OUT | -1 WINDOW_FULL | -2 NOT_PROVISIONED
local day = redis.call('GET', KEYS[1])
if not day then return -2 end
if tonumber(day) <= 0 then return 0 end
local win = redis.call('GET', KEYS[2])
if not win then return -2 end
if tonumber(win) <= 0 then return -1 end
redis.call('DECR', KEYS[1])
redis.call('DECR', KEYS[2])
redis.call('SET', KEYS[3], ARGV[2], 'EX', tonumber(ARGV[1]))
return 1
```

```lua
-- release.lua  (idempotent via marker)
-- KEYS[1]=slot:rem KEYS[2]=slot:win KEYS[3]=rel:{doc}:ref_id KEYS[4]=hold key (may not exist)
-- ARGV[1]=marker_ttl_seconds
if redis.call('SET', KEYS[3], '1', 'NX', 'EX', tonumber(ARGV[1])) then
  redis.call('INCR', KEYS[1]); redis.call('INCR', KEYS[2]); redis.call('DEL', KEYS[4])
  return 1
end
return 0
```

**Reservation request sequence (`POST /bookings`)**

1. Validate JWT, payload, `Idempotency-Key` (required; else `400 IDEMPOTENCY_KEY_REQUIRED`). Check replay cache `idem:*` (hit with same `req_hash` → return cached response with `Idempotent-Replay: true`; hit with different `req_hash` → `422 IDEMPOTENCY_KEY_REUSED`; lock held → `409 IDEMPOTENCY_IN_PROGRESS`).
2. Check session open & `now ≥ tatkal_opens_at` (IST). (No DB hit required on the reject path: session metadata is cached in-process / Redis hash.)
3. Execute `reserve.lua`. Result `0` → `409 SLOT_SOLD_OUT`; `-1` → `409 WINDOW_FULL`; `-2` → `503 SLOT_NOT_READY` (operational error, alerts).
4. In **one** Postgres transaction insert `booking_holds` (`ACTIVE`, `expires_at = now()+ttl`) and `payments` (`CREATED`); then create the gateway order. If step 4 fails after step 3 succeeded, immediately call `release.lua` (marker `hold_id`) and set hold `FAILED`; a later sweeper pass re-attempts any unreleased capacity (`redis_released_at IS NULL`).
5. Cache the response under `idem:*` (10 min) and return `201`.

The overflow (steps 1–3 failing on sold-out) MUST perform **zero Postgres reads/writes** so it stays under the 50 ms target during the burst.

### 6.4 Webhook Confirmation Protocol (Zero Trust)

**Receive** — `POST /webhooks/payment` (public route, no cookie auth):

1. Read the **raw body bytes**. Header `X-Signature: t=<unix_ts>,v1=<hex>`.
2. Compute `HMAC-SHA256(PAYMENT_WEBHOOK_SECRET, f"{t}.".encode() + raw_body)`; compare with **constant-time** compare. Invalid → `401`, log `signature_valid=false` (no ledger side effects beyond a security log). Reject if `|now − t| > 300 s` (replay protection).
3. Parse event `{event_id, type, order_id, amount_paise, currency, occurred_at}`.
4. Insert into `payments_ledger` with `gateway_event_id = event_id` → on `UNIQUE` violation return `200 {"status":"duplicate"}` (no further work).
5. Enqueue ARQ job `process_payment_event(ledger_id)` and return `200` immediately (target p95 ≤ 100 ms). Webhook processing is decoupled from HTTP (Kafka-swappable).

**Process** — ARQ job `process_payment_event` (idempotent; at-least-once safe):

```
BEGIN
  payment := SELECT … FROM payments WHERE gateway_order_id = :order_id FOR UPDATE
  hold    := SELECT … FROM booking_holds WHERE hold_id = payment.hold_id FOR UPDATE
  CASE event.type
   'payment.captured':
     IF payment.status already CAPTURED/REFUNDED/… THEN no-op, mark ledger processed
     IF event.amount_paise <> payment.amount_paise → AMOUNT_MISMATCH path (log, audit, 100% refund, no token)
     IF hold.status = 'ACTIVE' AND now() < hold.expires_at THEN
        counter := UPDATE daily_slot_counters SET last_token_no = last_token_no + 1
                    WHERE doctor_id=… AND slot_date=… RETURNING last_token_no     -- Invariant 5
        INSERT tokens(… token_number = counter, barcode_uid = uuid4(), status='BOOKED', source='PAID' …)
        hold.status := 'CONFIRMED'; payment.status := 'CAPTURED'; INSERT token_events
     ELSE                                    -- hold EXPIRED / RELEASED / FAILED / past expires_at
        → LATE_CAPTURE path (§6.5)
   'payment.failed':
     IF hold.status='ACTIVE' THEN hold.status := 'FAILED'; payment.status := 'FAILED'
   'refund.processed' / 'refund.failed': update refunds + payment status
  mark ledger processed_at
COMMIT
AFTER COMMIT (idempotent): confirmed → DEL hold key (capacity stays consumed), publish queue + booking hints
                           failed → release.lua(hold_id) then set redis_released_at
```

Mutual exclusion with the sweeper is provided by the row lock on `booking_holds` (sweeper uses `FOR UPDATE SKIP LOCKED`). The expiry check uses `hold.expires_at` (Postgres time), **not** Redis key presence.

### 6.5 Delayed-Webhook (`LATE_CAPTURE`) Auto-Refund Invariant

When a valid `payment.captured` event reaches a hold that is not confirmable (status `EXPIRED`/`RELEASED`/`FAILED`, or `ACTIVE` but past `expires_at`):

1. If `ACTIVE` but past expiry: in the same transaction set hold `EXPIRED` (post-commit: `release.lua`, idempotent).
2. `payments.status := LATE_CAPTURE`; ledger event type `LATE_CAPTURE`; `audit_logs` row `LATE_CAPTURE`.
3. Insert `refunds` row (`reason=LATE_CAPTURE`, `gross=net=amount`, deduction 0) — idempotent via `UNIQUE (payment_id, reason)`.
4. Enqueue ARQ `execute_refund(refund_id)` immediately.
5. **No token is minted. Capacity is never consumed twice. Overbooking is impossible** (also guaranteed by the DB constraints).
6. On `refund.processed` webhook: `refunds.status=PROCESSED`, `payments.status=REFUNDED`.

`execute_refund`: calls gateway refund API with `idempotency = refund_id`; on transient failure retries with exponential backoff (max 8 attempts, up to ~1 h); persistent failure → `REFUND_FAILED` + alert (manual ops queue).

### 6.6 Live Queue: SSE + Redis Pub/Sub

- After every committed queue-affecting transition (confirm, cancel, scan, mark-missed, side-queue move, EOD), the API computes `{now_serving, booked_numbers[], side_numbers[], missed_numbers[], version}` for `(doctor_id, slot_date)` (from Postgres, once per change — not per client), writes `queue:state:{…}` and `PUBLISH queue:pub:{…}`.
- **`GET /me/queue/stream`** (patient): on connect, emits `queue.snapshot` for each (doctor, date) where `jwt.sub` owns an active token; then `queue.update` events. Payload to patients exposes only `now_serving`, the patient's own tokens' positions, and `version` (no other patients' data).
- **`GET /doctor/queue/stream`**: doctor's own full panels.
- Each API worker keeps **one** Redis subscriber and multiplexes to its local SSE connections. Heartbeat comment every 15 s. Clients auto-reconnect; the snapshot-on-connect makes missed events harmless (`version` is monotonic).
- The only polling permitted is the one-shot hold-status check during checkout (FR-BK-7), which is not queue data.

### 6.7 Sweepers & Reconciliation (ARQ)

| Job | Cadence | Behavior |
|---|---|---|
| **`hold_expiry_sweeper`** | every **30 s** | `SELECT … FROM booking_holds WHERE status='ACTIVE' AND expires_at < now() ORDER BY expires_at LIMIT 500 FOR UPDATE SKIP LOCKED` → set `EXPIRED`, commit → `release.lua` per hold (marker `hold_id`) → set `redis_released_at`. Never relies on Redis Keyspace Notifications. |
| **`capacity_release_retrier`** | every 30 s (same task, second phase) | Finds holds (`EXPIRED/RELEASED/FAILED`) and tokens (`CANCELLED`) with `redis_released_at IS NULL` older than 10 s and re-runs the idempotent release. |
| **`counter_reconciler`** | every 5 min and on Redis cold start | For each open session today..horizon compute `expected_rem = capacity − (#tokens not CANCELLED) − (#holds ACTIVE)` (and per window). If Redis differs in the same direction on two consecutive runs, correct it with a CAS (`WATCH`/Lua). On cold start, rebuild all counters from Postgres **before** the API accepts reservations (`503 SLOT_NOT_READY` until done). |
| **`session_provisioner`** | hourly + startup | Creates `doctor_sessions`/`daily_slot_counters` for the booking horizon and `SET NX` Redis counters ahead of `tatkal_opens_at`. |

**Acceptance criteria**

- AC-CC-1: Abandoned hold: Postgres `EXPIRED` and Redis `slot:rem` restored within **30 s of `expires_at`**.
- AC-CC-2: Running `release.lua` twice for one ref increments counters once.
- AC-CC-3: Kill the sweeper process after the Postgres commit but before the Redis release → next run (≤ 30 s) restores capacity exactly once.
- AC-CC-4: Webhook replayed 10× → one token / one ledger row.
- AC-CC-5: Webhook with a bad signature, or `|now−t| > 300 s` → `401`; zero DB changes.
- AC-CC-6: `payment.captured` at `expires_at + 1 s` (sweeper not yet run) → `LATE_CAPTURE` + refund + zero token.
- AC-CC-7: Payment amount ≠ expected → `AMOUNT_MISMATCH`, refund, zero token, audit row.
- AC-CC-8: Redis flushed mid-test → API returns `503 SLOT_NOT_READY`, reconciler rebuilds, and the invariant `rem + tokens + active_holds = capacity` holds; no overbooking occurs at any point.

---

## 7. API Contract Matrix

Base path `/api/v1`. JSON. Errors use RFC 9457 `application/problem+json` with a stable `code`. All timestamps in responses are ISO-8601 UTC; `slot_date` is `YYYY-MM-DD` IST. Money in paise. "Idem" = requires `Idempotency-Key`.

### 7.1 Surface 1 — Public Booking (and shared auth/catalog)

| Method | Route | Auth | Idem | Request → Response intent |
|---|---|---|---|---|
| POST | `/auth/otp/request` | none (rate-limited) | – | `{phone}` → `202` (dev: OTP printed to console / UI toast) |
| POST | `/auth/otp/verify` | none | – | `{phone, otp}` → sets patient JWT cookie; `{phone_masked, expires_at}` |
| POST | `/auth/logout` | patient | – | Clears cookie |
| GET | `/catalog/doctors` | none | – | List doctors (name, department, fee, next available dates) |
| GET | `/catalog/doctors/{doctor_id}/availability?date=` | none | – | Windows with remaining capacity (advisory snapshot), `tatkal_opens_at`. Reads Redis counters; never mutates |
| GET | `/bookings/eligible-passes?doctor_id=` | patient | – | Active passes for `(jwt.sub, doctor_id)` with patient labels |
| POST | `/bookings` | patient | **Yes** | `{doctor_id, slot_date, soft_slot_start, patient{name,age,sex}}` → `201 {hold_id, expires_at, amount_paise, payment{order_id, checkout_url}}`; `409 SLOT_SOLD_OUT/WINDOW_FULL`, `403 BOOKING_NOT_OPEN` |
| POST | `/bookings/redeem-pass` | patient | **Yes** | `{pass_id, slot_date, soft_slot_start}` → `201 {token}` (immediate; no payment); `409 PASS_*` |
| GET | `/bookings/{hold_id}` | patient (owner phone) | – | `{status: ACTIVE\|CONFIRMED\|FAILED\|EXPIRED, token?}` (one-shot status; includes `barcode_uid` once confirmed) |
| GET | `/bookings/{hold_id}/events` | patient (owner) | – | Optional SSE hint stream for checkout status |

### 7.2 Surface 2 — Patient Phone Portal

| Method | Route | Auth | Request → Response intent |
|---|---|---|---|
| GET | `/me/tokens` | patient | All tokens + active passes for `jwt.sub`, each with Patient Name, Age, Doctor Name, Status |
| GET | `/me/tokens/{token_id}` | patient | Single token with `barcode_uid`, window, position |
| POST | `/me/tokens/{token_id}/cancel` | patient (Idem) | Policy-checked cancel → `200 {status, refund?}`; `409 CANCEL_WINDOW_CLOSED / ILLEGAL_TRANSITION` |
| GET | `/me/passes` | patient | Active passes (Carry-Forward, Multi-Day) with validity window |
| GET | `/me/passes/{pass_id}/availability` | patient | Open dates/windows inside the pass window |
| POST | `/me/passes/{pass_id}/redeem` | patient (Idem) | Alias of `/bookings/redeem-pass` (same handler) |
| GET | `/me/queue/stream` | patient | SSE: `queue.snapshot`, `queue.update`, `token.update` |

### 7.3 Surface 3 — Doctor's Workspace

| Method | Route | Auth | Request → Response intent |
|---|---|---|---|
| POST | `/doctor/auth/login` | none (rate-limited) | `{email, password}` → doctor JWT cookie |
| POST | `/doctor/auth/logout` | doctor | Clear cookie |
| GET | `/doctor/queue?date=` | doctor | Three panels: `main[]`, `side[]`, `missed[]`, `now_serving`, current consultation |
| GET | `/doctor/queue/stream` | doctor | SSE live panels |
| POST | `/doctor/scan` | doctor | `{barcode_uid}` → state-dispatched: Scan 1 (`BOOKED/MISSED→IN_CONSULTATION`, returns Rx pad payload), Scan 2 (applies `pending_outcome`), Side-Queue rescan (returns resolution panel, no change); else `409` |
| POST | `/doctor/tokens/{token_id}/mark-missed` | doctor | `BOOKED→MISSED` |
| POST | `/doctor/tokens/{token_id}/pull-in` | doctor | Manual `MISSED→IN_CONSULTATION` (audited) |
| PUT | `/doctor/tokens/{token_id}/prescription` | doctor | Autosave draft |
| POST | `/doctor/tokens/{token_id}/prescription/sign` | doctor | Create immutable signed revision |
| POST | `/doctor/tokens/{token_id}/outcome` | doctor | `{outcome, followup_days?}` → sets `pending_outcome` (no state change) |
| POST | `/doctor/tokens/{token_id}/close-without-scan` | doctor | `{reason}` → audited close, applies outcome |
| POST | `/doctor/tokens/{token_id}/resolve-side-queue` | doctor | `{resolution: COMPLETED\|COMPLETED_WITH_PASS, followup_days?}` |
| POST | `/doctor/tokens/{token_id}/grace-reopen` | doctor | Opens ≤30-min audited edit window |
| POST | `/doctor/tokens/{token_id}/followup-pass` | doctor | Issue Multi-Day pass inside grace window (if none) |
| POST | `/doctor/sessions/{session_id}/cancel` | doctor | Session cancel → bulk `CANCELLED` + refunds |

### 7.4 Webhooks

| Method | Route | Auth | Intent |
|---|---|---|---|
| POST | `/webhooks/payment` | HMAC-SHA256 `X-Signature` | Gateway events: `payment.captured`, `payment.failed`, `refund.processed`, `refund.failed` → ledger insert → ARQ job (§6.4) |

### 7.5 Mock Gateway & OTP Simulators (dev/demo only; `ENABLE_SIMULATORS=true`)

The mock gateway is an internal FastAPI sub-app mounted at `/mock-gateway`; it behaves like an external provider (own order IDs, async signed webhooks back to `/webhooks/payment`).

| Method | Route | Intent |
|---|---|---|
| POST | `/mock-gateway/orders` | Create order `{amount_paise, hold_ref, mode}`; returns `order_id`, `checkout_url` |
| POST | `/mock-gateway/orders/{order_id}/pay?mode=` | Simulates payer action. Modes below |
| POST | `/mock-gateway/refunds` | Accept refund `{payment_ref, amount_paise, idempotency_key}` → async `refund.processed` webhook |
| GET | `/dev/otp/last?phone=` | Dev-only readback of the last generated OTP (disabled when `ENABLE_SIMULATORS=false`) |

| Mode | Behavior |
|---|---|
| `INSTANT_SUCCESS` | Signed `payment.captured` webhook within ~200 ms |
| `FAIL` | Signed `payment.failed` webhook |
| `NETWORK_DROP` | Browser response dropped (A-9); signed webhook still delivered, possibly twice with the same `event_id` |
| `DELAYED_SUCCESS` | Signed `payment.captured` fires after `hold_ttl_seconds + 5 s` (env `MOCK_DELAYED_SECONDS`, default 305) via ARQ deferred job, proving `LATE_CAPTURE` auto-refund |

OTP simulator: production-grade storage/limits (AUTH-1/2); only the *delivery* is replaced by a console print and UI toast.

### 7.6 Standard Error Codes

`400 IDEMPOTENCY_KEY_REQUIRED`, `401 UNAUTHENTICATED`, `403 BOOKING_NOT_OPEN`, `404 NOT_FOUND`, `409 SLOT_SOLD_OUT`, `409 WINDOW_FULL`, `409 ILLEGAL_TRANSITION`, `409 OUTCOME_NOT_SELECTED`, `409 DOCTOR_BUSY`, `409 TOKEN_NOT_TODAY`, `409 CANCEL_WINDOW_CLOSED`, `409 GRACE_WINDOW_CLOSED`, `409 PASS_NOT_ACTIVE | PASS_EXPIRED | PASS_OUT_OF_WINDOW | PASS_DOCTOR_MISMATCH | PASS_ALREADY_ISSUED`, `409 IDEMPOTENCY_IN_PROGRESS`, `422 IDEMPOTENCY_KEY_REUSED`, `429 RATE_LIMITED`, `503 SLOT_NOT_READY`. The API MUST NOT emit `500` for any expected business condition.

**Acceptance criteria**

- AC-API-1: Every route in §7 has an OpenAPI entry with request/response schemas and auth requirement; a contract test fails on drift.
- AC-API-2: Replaying `POST /bookings` with the same key + body returns the identical response and `Idempotent-Replay: true`; no second hold exists.
- AC-API-3: Same key, different body → `422 IDEMPOTENCY_KEY_REUSED`.
- AC-API-4: Simulator routes return `404` when `ENABLE_SIMULATORS=false`.

---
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

---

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

---

## 10. Enterprise Scale-Out Architecture & Future Enhancements

### 10.1 Target Profile

**500 doctors × 100–150 patients/day = 50,000–75,000 daily tokens.** Booking is bursty: department-staggered Tatkal windows (e.g., Cardiology 08:00, Ortho 08:15, …) spread the burst; each doctor is an independent contention domain (key prefix `{doctor_id}`), so the system scales horizontally by doctor.

Back-of-envelope: 75,000 confirmed tokens/day + ~3× reservation attempts/holds + webhook/ledger events ≈ < 1 M Postgres writes/day on the booking path; peak reservation rate is a Redis workload, not a Postgres one, because overflow never reaches Postgres.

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

### 10.3 Out-of-Scope for the Executable MVP / Future Enhancements

- PgBouncer, read replicas, Redis Cluster, Kafka, and table partitions **in production form** (designed-for; not deployed in MVP).
- Department-staggered opening-window scheduler UI; hospital-admin web console (MVP uses admin CLI, A-10).
- **Live wait-time ML prediction** (MVP shows only "Now Serving" and position).
- Free **reschedule** alternative for session cancellation (A-8).
- Real SMS/WhatsApp OTP and real payment gateway adapters (adapter interfaces exist; mocks are the only implementations).
- Patient-facing prescription viewing/download, e-signature PKI, ABDM/ABHA integration.
- Multi-hospital tenancy UI (schema supports `hospital_id`).
- Waitlist / auto-fill of cancelled slots.
- **Explicitly never:** patient accounts/passwords, second barcodes, automated re-entry insertion math.

### 10.4 Definition of Done (MVP)

1. All FR/AC items in §3–§8 have automated tests (unit, integration with real Postgres + Redis, and property tests for the state machine) and pass in CI.
2. `docker compose up` brings up `web, api, worker, postgres, redis` with seeded demo hospital/doctors/sessions.
3. The full-profile Locust run (§9.6) passes LT-1…LT-10 and its report is archived.
4. Scale-readiness gates (§10.2) pass static/CI checks.
