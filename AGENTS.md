# AGENTS.md — Hospital Tokenizing & Direct-to-Doctor OPD Queue System

Read this file first in every session. Then read **only** the `docs/` files your ROADMAP task lists. Do **not** read `PRD.md` (archive; ~20k tokens).

## What we are building
Book → OTP verify → pay (or redeem ₹0 pass) → receive ONE barcode → skip reception → doctor scans it. Indian hospital OPD. Tatkal-style booking bursts. MVP = single-node Docker Compose, verified by a 500-user Locust test. Design must stay shard/partition-ready (500 doctors, 75k tokens/day) without domain rewrites.

## Hard rules (never break, never "improve")
1. **No patient accounts, passwords, or user table.** Patient identity = OTP-verified phone only. `phone_number` is a lookup key, never unique.
2. **One barcode per token** (`barcode_uid` = UUIDv4, no PHI). Only the **doctor** scans.
3. **No automated re-entry/insertion math** for late or returning patients. Doctor manually manages Missed Pool and Side Queue.
4. **Redis is the gate, Postgres is the law.** Lua reserve/release in Redis; `UNIQUE (doctor_id, slot_date, token_number)` + `CHECK last_token_no <= capacity` in Postgres.
5. **Zero trust on the frontend.** Only an HMAC-SHA256-verified webhook (or server-validated pass redemption) creates a token.
6. **Idempotency everywhere:** `Idempotency-Key` header (Redis, 10 min), `UNIQUE (gateway_event_id)`, `UNIQUE (payment_id, reason)` for refunds, `rel:` markers for capacity release.
7. **Late webhook after hold expiry → `LATE_CAPTURE` + 100% auto-refund. Never mint a token.**
8. **Token numbers only via** `UPDATE daily_slot_counters SET last_token_no = last_token_no + 1 ... RETURNING` inside the confirmation transaction. **Never `MAX()+1`.**
9. **Every token status change:** `SELECT ... FOR UPDATE` + validate against the single `TRANSITIONS` table. Illegal → `409`, no mutation, no side effects. Lock order: counters → passes → tokens → payments/refunds.
10. **Redis keys always carry the `{doctor_id}` hash tag** and scripts touch only one tag. API processes hold no per-request state.
11. **Live queue = SSE + Redis Pub/Sub. Never DB polling.**
12. **Time:** store UTC `TIMESTAMPTZ`; evaluate `slot_date`, Tatkal opening, EOD cutoff, pass validity in `Asia/Kolkata` via one helper (`ist_now()`, `ist_today()`). Never call naive `date.today()` / `datetime.now()`.
13. **Money = integer paise.** No floats.
14. **No paid external APIs.** Mock payment gateway (HMAC-signed async webhooks; modes `INSTANT_SUCCESS`, `FAIL`, `NETWORK_DROP`, `DELAYED_SUCCESS`) and simulated OTP delivery (console print) are the only implementations, behind adapter interfaces.
15. Errors: RFC 9457 `application/problem+json` with stable `code`. Expected business conditions never return 5xx.

## Stack
Frontend: React 18 + TypeScript + Vite + Tailwind + TanStack Query + `qrcode.react` + `html5-qrcode`.
Backend: Python 3.12, FastAPI (async, uvicorn+uvloop), Pydantic v2, SQLAlchemy 2.0 async (asyncpg), Alembic.
Data: PostgreSQL 16, Redis 7 (Lua, SETEX, pub/sub). Worker/cron: ARQ. Load test: Locust. Auth: Argon2id (doctors), JWT HttpOnly cookies.

## Repo layout
```
apps/api/app/{api,core,db,models,schemas,services,jobs,sim}/   apps/api/tests/{unit,integration,property}/
apps/api/alembic/            apps/web/src/{booking,portal,doctor,shared}/
loadtest/locustfile.py       docker-compose.yml   .env.example   ROADMAP.md   docs/
```
`services/` holds business logic (state machine, booking, passes, refunds); `api/` is thin; `jobs/` are ARQ tasks calling `services/`; `sim/` is mock gateway + OTP.

## Commands (keep these working; update here if they change)
- Up: `docker compose up -d --build`
- API tests: `cd apps/api && pytest -q` (integration tests use real Postgres + Redis from compose)
- Lint/types: `ruff check . && mypy app` ; web: `npm run lint && npm run typecheck && npm test`
- Migrate: `alembic upgrade head`   Seed: `python -m app.cli seed`
- Load test: `locust -f loadtest/locustfile.py --headless -u 500 -r 500`

## How to work (token-efficient)
- One ROADMAP task per session. Read AGENTS.md, the task, and only the docs it lists.
- **Tests first** from the task's acceptance criteria (AC-IDs live in the docs), then code, then run. Show only failing output.
- Smallest change that passes. Don't refactor or touch files outside the task.
- Don't paste whole files in replies. Report: files changed, test result, open questions.
- If a rule is unclear or conflicts with this file, **stop and ask**. Do not invent behaviour or add features (no waitlists, no extra statuses, no reschedule flow).
- When done: tick the task in ROADMAP.md, note any new command/env var here or in `.env.example`.

## Review checklist for risky code (Lua, webhook job, state machine, sweepers, EOD)
Race between two writers? Retry safe (idempotent)? Crash between DB commit and Redis/SSE side effect recoverable? Row locked before status read? Hash tag present? Failing test written for each bug found?

## Definition of done (MVP)
All AC items in docs pass in CI; `docker compose up` runs everything with seeded data; full-profile Locust run passes LT-1…LT-10 (docs/05); scale-readiness gates pass.
