# 04 — Auth Rules & API Contract

> Section numbers match `PRD.md` (the full archive). Other docs and ROADMAP.md refer to them as §N.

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
