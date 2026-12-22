# 03 — Tatkal Concurrency, Redis & Webhook Protocol

> Section numbers match `PRD.md` (the full archive). Other docs and ROADMAP.md refer to them as §N.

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
