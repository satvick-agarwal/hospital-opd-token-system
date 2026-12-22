# 01 — Business Rules, Assumptions & Token State Machine

> Section numbers match `PRD.md` (the full archive). Other docs and ROADMAP.md refer to them as §N.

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
