# ROADMAP.md

One task per session. Tick `[x]` when its tests pass. **Effort**: M = medium reasoning, H = high reasoning + human line-by-line review.
`Docs` = the only files to read. `AC` = acceptance criteria IDs to turn into tests first.

## Phase 0 — Foundations
- [X] **T01 Scaffold** (M) — Compose (`web, api, worker, postgres, redis`), FastAPI skeleton + `/healthz` `/readyz`, ARQ worker skeleton, Vite app skeleton, lint/type/test commands, `.env.example`, CI workflow. Docs: AGENTS.md only. AC: `docker compose up` healthy; empty tests pass.
- [ ] **T02 Core utilities** (M) — settings, `ist_now/ist_today`, problem+json errors + code enum, JSON logging with phone masking, request-id. Docs: 04 (§7.6), 05 (§9.3, §9.5). AC: NFR-T2/T4 tests (IST midnight), error shape.
- [ ] **T03 Schema & migrations** (H) — all enums, tables, CHECKs, UNIQUEs, partial indexes, composite child FKs (`slot_date`). Docs: 02. AC: AC-DM-1…4.
- [ ] **T04 Seed CLI + session provisioner** (M) — seed hospital/doctors/sessions; `session_provisioner` sets `daily_slot_counters` and `SET NX` Redis counters (day + window) before `tatkal_opens_at`. Docs: 03 (§6.2, §6.7), 02. AC: counters exist before opening; API `503 SLOT_NOT_READY` if missing.

## Phase 1 — Identity
- [ ] **T05 Patient OTP + JWT** (M) — request/verify, hashed OTP in Redis, rate limits, simulator console print, JWT cookie (30 min), CSRF double-submit, `/auth/logout`. Docs: 04 (§2.3, §7.1, §7.5). AC: AC-AUTH-1,3,4.
- [ ] **T06 Doctor login + scoping dependency** (M) — Argon2id, lockout, doctor JWT (separate key/aud). Docs: 04. AC: AC-AUTH-2,5.

## Phase 2 — Core engine (human-review these)
- [ ] **T07 State machine core** (H) — single `TRANSITIONS`, `transition()` with `FOR UPDATE` + `token_events`, `409 ILLEGAL_TRANSITION` body. Docs: 01 (§4). AC: AC-SM-1,2,3 (property test over all 8×8 pairs).
- [ ] **T08 Redis reserve/release Lua** (H) — scripts, Python wrapper, release markers, concurrency test with 200 parallel reserves. Docs: 03 (§6.2–6.3). AC: AC-CC-2; never exceeds capacity; window + day counters atomic.
- [ ] **T09 Idempotency layer** (M) — header, replay cache (10 min), in-flight lock, request-hash check. Docs: 03 (§6.3 step 1), 04. AC: AC-API-2,3.
- [ ] **T10 Mock gateway** (M) — sub-app, orders, pay modes, HMAC-signed webhooks (`t=…,v1=…`), deferred `DELAYED_SUCCESS`, refunds → `refund.processed`. Docs: 04 (§7.5), 03 (§6.4 signature format). AC: AC-API-4; each mode behaves per table.
- [ ] **T11 `POST /bookings` + availability** (H) — catalog/availability, Tatkal gate, reserve → hold + payment + mock order, `403 BOOKING_NOT_OPEN`, overflow path with zero DB access. Docs: 03 (§6.3), 01 (§3.1, §3.2), 04 (§7.1). AC: AC-BK-1,2; AC-Q-4; overflow < 50 ms.
- [ ] **T12 Webhook receive + confirm job** (H) — HMAC check, ledger insert/dedupe, ARQ job, token minting via counter `RETURNING`, hold→CONFIRMED, post-commit publish. Docs: 03 (§6.4), 02. AC: AC-CC-4,5; AC-BK-5,7; AC-Q-1.
- [ ] **T13 LATE_CAPTURE, AMOUNT_MISMATCH, refund executor** (H) — late path, refunds table idempotency, `execute_refund` retries, `refund.processed` handling. Docs: 03 (§6.5), 01 (§3.8). AC: AC-CC-6,7; AC-RF-4.
- [ ] **T14 Sweepers & reconciler** (H) — 30 s hold expiry (`SKIP LOCKED`), release retrier, 5 min reconciler, cold-start rebuild. Docs: 03 (§6.7). AC: AC-CC-1,3,8.

## Phase 3 — Passes & patient portal
- [ ] **T15 Passes** (H) — `eligible-passes`, `redeem-pass` (₹0), validity/doctor/phone checks, race on double redeem. Docs: 01 (§3.6), 04, 02. AC: AC-BK-3,4,6; AC-PS-2,3,4; AC-PP-2,3.
- [ ] **T16 Portal APIs + cancel/refund policy** (M) — `/me/tokens`, `/me/passes`, cancel with cutoff + pass-restore, policy math. Docs: 01 (§3.3, §3.8), 04 (§7.2). AC: AC-PP-1,4; AC-RF-1,2,3.
- [ ] **T17 Queue publish + SSE** (M) — queue snapshot/version, Redis state + pub/sub, patient and doctor streams, per-worker subscriber. Docs: 03 (§6.6), 01 (§3.2). AC: AC-Q-3,5.

## Phase 4 — Doctor workflow
- [ ] **T18 Scan, Rx, outcome, close** (H) — Scan 1/2 dispatch, `DOCTOR_BUSY`, mark-missed, pull-in, prescription draft/sign, outcome, Close Without Scan + audit. Docs: 01 (§3.4, §4), 04 (§7.3). AC: AC-DR-1…7.
- [ ] **T19 Side Queue, Grace Reopen, follow-up pass, session cancel** (M) — resolve-side-queue, grace window (30 min from `completed_at`), pass issuance once, doctor session cancel → bulk cancel + refunds. Docs: 01 (§3.5, §3.7, §3.8). AC: AC-SQ-1…4; AC-MG-1…4.

## Phase 5 — Jobs
- [ ] **T20 EOD jobs** (H) — dispatcher, `eod_job_runs`, steps 1→4, batching, advisory lock, 7-day catch-up. Docs: 05 (§8), 01 (§3.6). AC: AC-EOD-1…5.

## Phase 6 — Frontends (cheapest to change; do last)
- [ ] **T21 Booking page** (M) — doctor/date/window pick, details form, inline OTP, pass prompt text, checkout + "Confirming payment…" status, QR. Docs: 01 (§3.1), 04. AC: AC-BK-3 (UI text).
- [ ] **T22 Patient portal** (M) — OTP login, multi-patient list with Name/Age/Doctor/Status, live "Now Serving" via SSE, cancel, pass rebook. Docs: 01 (§3.3), 04.
- [ ] **T23 Doctor workspace** (M) — three panels, HID scan capture + `html5-qrcode` fallback with 2 s debounce, Rx pad auto-fill, outcome prompt, Close Without Scan, Grace Reopen. Docs: 01 (§3.4–3.7), 04.

## Phase 7 — Verification & hardening
- [ ] **T24 Locust + invariant sampler** (H) — 500 users, quotas (10% abandon, 2% delayed), 5 s SQL/Redis sampler, report asserting LT-1…LT-10; fast profile for CI. Docs: 05 (§9.6), 03. AC: LT-1…LT-10.
- [ ] **T25 Chaos tests** (H) — replay webhooks ×10, kill worker mid-EOD, kill sweeper between commit and Redis release, flush Redis mid-burst. Docs: 03, 05. AC: AC-CC-3,4,8; AC-EOD-2.
- [ ] **T26 Hardening & scale-readiness gates** (M) — security headers/CORS, CI greps (no `MAX(token_number)+1`, no un-tagged Redis keys, no naive `now()`), partition-conversion migration test. Docs: 05 (§9.1, §10.2), 02. AC: AC-DM-5; NFR-S1…S8.
