# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

An MCP server wrapping a fake kitchenware store's API (Hearth & Kettle), plus a Claude support agent that resolves refund tickets, scored by a 50-ticket eval suite.

This is a personal learning project for practising database → API → MCP → agent skills. Work proceeds one small, runnable step at a time. **The user decides per step whether they write the code or Claude does** — ask if it isn't clear, and when the user writes code, guide and review rather than taking over.

The design doc is the source of truth: **Support Desk MCP — Build Spec** (https://claude.ai/artifact/KHSMopoMYZ77Jn91qUa2vg). Read it with the Claude Docs tools, not web fetch. Its tabs:
- *Build Spec* — goals, MCP tools/resources/prompts, agent loop, evals, phased build plan.
- *Implementation plan* — every task by phase as a checklist; ticked when its PR merges, and the first unticked task is next. Tick tasks (and split a phase into tasks when we reach it) as work lands.
- *Store design* — business rules R1–R9, DB schema SQL, REST endpoints, error codes. Wins over Build Spec where they disagree.
- *Repo setup* — layout, boundary rule, justfile, Alembic conventions.
- *Learnings* — the user's visual cheat sheets; propose additions and get a yes before writing.

## Status

Phases 1 (store backend), 2 (read-only MCP server) and 3 (write tools) are done; Phase 4 (state and elicitation, #51–#58) is in progress. Done: uv workspace with all three packages (only `store` has code), Postgres via docker compose, store models (`store/models.py`), Alembic migration 0001, justfile, schema smoke tests, CI with a required check on `main`, pre-commit and Claude Code hooks, the seed (`store/seed/`), the refund policy (`store/policy.py`), the REST API contract (`store/api/`: schemas, routes and errors) with its generated spec committed as `docs/openapi.json`, API-key auth, the read-only customer and order routes, the eligibility route and the store clock, the policy text route, the write layer (idempotency keys + audit log, migration 0002), the money writes (refunds, cancel, replacements), the ticket routes (queue, reply, escalate, resolve; migration 0003), R9 one remedy per item (migration 0004, #46), the ops routes (`/health`, `POST /v1/admin/reset`), fault injection (`store/api/faults.py`), `just serve-store`. MCP SDK chosen (official `mcp` 2.3.0, spec 2026-07-28; see Settled Dec 13). Phase 2 so far: `mcp_server/store_client.py` (the store's HTTP client) and the MCP server over stdio with the four read-only tools (`find_customer`, `list_orders`, `get_order`, `check_refund_eligibility`), `just inspect` (MCP Inspector), and the Claude Desktop config in the README ("Using the MCP server from Claude Desktop"; #30, the phase's manual check: "what did jane@ order?"). Phase 3 so far: the store client's write path (#37), the minimal `open_case` (#38), `issue_refund` (#39), `cancel_order` and `create_replacement` (#40), R9 in the store (#46), `reply_to_ticket` and `escalate_ticket` (#41), a next step on every tool error and the Desktop check (#42). Phase 4 so far: the case store in the `cases` database (#51); `as_of` on cases, `case_id` on every tool after `open_case`, and the call log (#52). Next: `close_case` (#53). The task list is the design doc's *Implementation plan* tab. `agent` is an empty package skeleton; `evals/` is empty.

## Local database

`just up` starts Postgres 18 on `localhost:5432`. The superuser comes from a gitignored `.env` (keys in `.env.example`) and is only used by the init script and `just psql`. `.env` also holds the store's `STORE_*` settings, but only `just serve-store` loads them (`uv run --env-file`, not justfile-wide `dotenv-load`, so tests, `seed` and `migrate` never see them; a shell variable wins over the file). Claude never reads `.env` (the guard blocks even a command that mentions it); to run the store, start uvicorn with throwaway keys in the environment instead. `docker/postgres/init/01-databases.sql` runs once, on a fresh volume (`just reset-db` to re-run it), and creates:

| Database | Role (password = role name, dev only) | Use |
|---|---|---|
| `store` | `store_app` | store dev data |
| `store_test` | `store_app` | tests and `just migration-check` — may be wiped at any time |
| `cases` | `cases_app` | MCP server case store |
| `cases_test` | `cases_app` | its throwaway twin |

`CONNECT` is revoked from `PUBLIC`, so each role can open only its own databases — the boundary rule holds at the database level too. The store reads its URL from `STORE_DATABASE_URL` (pydantic-settings, `store/db.py`); the default is the dev `store` database. Alembic's `env.py` uses the same setting, so pointing `STORE_DATABASE_URL` at `store_test` retargets migrations too.

## Architecture

```
agent        Claude tool-use loop + host-side approval gate for destructive tools
  │ MCP only
mcp_server   tools · resources · prompts · its own case store (case_id state)
  │ HTTP only, via its own store_client.py written against the store's OpenAPI spec
store        FastAPI + Postgres; "the customer's system"; enforces refund policy in code
```

**Boundary rule (enforced, don't break it):** `mcp_server` never imports `store`; `agent` never imports `store` or `mcp_server`. Each package is its own uv workspace member with its own `pyproject.toml`, and import-linter contracts in the root `pyproject.toml` fail CI on violations. The case store is a separate database from the store's Postgres — the store never learns cases exist.

Where responsibilities live:
- **Money logic is the backend's.** The agent proposes an amount; the store recomputes eligibility and the maximum and rejects anything above it. `store/policy.py` holds R1–R9 and should have 100% test coverage.
- **R7 (refunds over $200 need a manager), R8 (never refund past what was paid) and R9 (one remedy per item) are enforced twice**: in policy code and in the database (`CHECK` constraints; for R9, a unique index on `replacements.order_item_id`).
- **R9 (settled Dec 18, #46):** a replaced line gets no refund and no second replacement (409 `already_replaced`, eligibility denies with rule R9), and a line with any refund can't be replaced (R2 then offers only `refund`; a replacement is 422 `remedy_not_allowed` with `rule=R9`). `ItemFacts.replacement_id` carries the line's replacement, read with the order row locked. A replacement that breaks again is a person's call (escalate).
- **R7 scope is per order, running total:** a refund needs `approved_by` when the order's total refunded, including this refund, goes over 20000 cents ($200). That covers store credit and R1 cancels. The refund transaction locks the order row (`SELECT … FOR UPDATE`) before summing. The DB CHECK is per row, so it backs up only the single-row case; splitting a line, spreading across lines and concurrent refunds are caught by `policy.py` and its tests. Not per case: the store doesn't understand cases, and the caller controls `X-Case-Id`.
- **Rule readings (Store design, Nov 28):** days are calendar days in UTC with delivery as day 0 (R2/R3: 0–30, R5: 31–90, else R6). R4 applies to `lost` at once, or to `shipped` from `expected_by` + 10 days, with no time limit. Damaged = arrived broken; defective = fails in use; the store trusts the agent's `reason`. R2's $50 return threshold is per unit. R3's fee rounds down: `refund = amount - amount // 10`.
- **Manager approval comes from the server** via `input_required`, so it holds for any MCP host. The agent's yes/no gate on destructive tools is a second, host-side layer.
- **The model never supplies the fields that make a write safe.** The MCP server fills in the idempotency key (derived from case_id), `approved_by` (from the manager's answer) and `as_of` (the ticket's `created_at`, recorded at `open_case`).
- **Fault injection lives in the store** (`faults.py`: 429s, 500s, latency, renamed fields) so the server's error handling is exercised for real.

## Conventions

- Money is integer cents (`*_cents`), never floats.
- Dates are judged against when the ticket was filed (`as_of`), never "today". `FROZEN_NOW` pins the store clock for evals.
- Every write is idempotent (`Idempotency-Key` header; same key + different body → 409 `idempotency_conflict`) and audited against the case (`X-Case-Id` header → `audit_log.case_id`).
- Tickets have no `customer_id`/`order_id` on purpose — resolving who and which order is the agent's job.
- API errors use one envelope `{"error": {"code", "message", "details"}}`; codes map one-to-one to the MCP server's `isError` messages.
- Store API: base path `/v1`, `X-API-Key` on everything except `/health`.
- Status columns are Python `StrEnum`s stored as `VARCHAR(32)` + `CHECK` via `text_enum()` in `store/models.py` — never Postgres `ENUM`. Adding a value is a constraint swap in a migration.
- `Base.metadata` has a naming convention (`ck_<table>_<name>`, `fk_…`, `ix_…`); always give `CheckConstraint` a short `name=` so migrations can drop/replace it by name.
- DB-side defaults use `server_default`, so raw-SQL writers (seed, eval reset) get them too. But a `now()` default stamps the real clock, so anything written as of the frozen time (the seed) sets every timestamp explicitly.

## Seed

`store/seed/` builds a deterministic world: 40 customers, 120 orders. `scenarios.py` holds the catalog and about 20 hand-written scenario orders, each sitting at a policy boundary (day 30/31, day 90/91, $49.99/$50.00, $200.00, R4 overdue 9/10 days, prior refunds for R8, three Janes). `filler.py` adds background rows from a fixed random seed (no Faker).

- Every date is an offset from `ANCHOR` (2026-06-01 12:00 UTC), which eval runs pin as `FROZEN_NOW`. Never use the real clock in seed data.
- Scenario rows are inserted first after `RESTART IDENTITY`, so their ids never change. Eval tickets are written against them: treat `scenarios.py` like an API, and update the tickets that use a scenario when you change it.
- The seed holds the world only, never tickets. The eval harness sends each run's tickets through `POST /v1/admin/reset`, so the store never reads `evals/` and the expected answers never reach the database.
- `just seed` wipes the dev database and prints where each scenario landed (order id, email).
- New scenarios are appended at the end of `SCENARIO_CUSTOMERS`, so existing order ids never move. Each one also gets a row in `SCENARIO_OUTCOMES` in `tests/test_policy.py`; a test fails if any scenario has no expected outcome.

## Refund policy

`store/policy.py` is pure: no database, clock or HTTP. The API reads `ItemFacts` (with the order row locked), then calls `check_eligibility` (read-only), or `plan_refund`, `plan_replacement` or `plan_cancel` before a write. A refusal raises `PolicyError(code, message, **details)`; `code` is the API error code. `rule` and `method` always come from the policy, never from the caller.

Every number a person reads (windows, thresholds, the R3 fee) comes from the constants at the top of `policy.py`, never typed into a string: in the explanations, and in `store/policy_text.py`, which renders the customer-facing policy served at `GET /v1/policy/refunds`. `test_policy_text.py` changes each constant and checks the text follows.

## Store API

`store/api/` is FastAPI. The code is the contract: `schemas.py` (Pydantic bodies), `routes/` (one module per area of the Store design endpoint table) and `errors.py` generate the OpenAPI spec, which is committed as `docs/openapi.json`. The MCP server's `store_client.py` is written against that file, so it must always match the code: `just openapi` regenerates it, a pre-commit hook regenerates it on any store change (re-stage and commit again), and `test_committed_spec_is_up_to_date` fails in CI if it is stale.

- `ErrorCode` in `errors.py` is the list of API error codes, with their HTTP status. Declare a route's errors with `responses=error_responses(...)`; 400/401/429/500 are declared once on the `/v1` router. Raise `ApiError(code, message, **details)`, or let a `PolicyError` propagate; both leave as the envelope.
- Bad input is 400 `validation_error`; 422 means only the policy codes (`not_eligible`, `amount_exceeds_max`, `remedy_not_allowed`). `drop_default_422` removes the 422 FastAPI would otherwise list on every route. Request bodies forbid unknown fields.
- Headers come from `deps.py`: `ApiKeyName` on every `/v1` route, `CaseId` on every ticket and money write, `IdempotencyKey` on the POSTs that create something. `test_api_contract.py` checks all of this against the spec.
- The contract details beyond the Store design tables (decided Dec 1) are recorded in the Store design tab, section 4.
- API keys come from `STORE_API_KEYS` (JSON, caller name → key; the name becomes `audit_log.actor`) and `STORE_ADMIN_API_KEY` (only `/v1/admin/*`), read by `ApiSettings` in `store/api/settings.py`. Keys are `SecretStr`, 16+ characters, one per caller, compared in constant time. Nothing configured means every request gets 401: the store fails closed. The admin key is not a normal key, and vice versa.
- The store clock is the `Now` dependency: `STORE_FROZEN_NOW` when set (ISO 8601 with a timezone), else the real UTC time. Handlers never call `datetime.now()`. `views.resolve_as_of` defaults `as_of` to today on that clock and refuses an `as_of` after today. `views.item_facts` reads the `ItemFacts` for the policy, including the order's total refunded (R7); the writes will read them with the order row locked.
- **Writes go through `store/api/writes.py`.** A route takes `IdempotentWriteContext` (POSTs that create something; needs `Idempotency-Key` and `X-Case-Id`) or `WriteContext` (state changes; `X-Case-Id` only) and follows four steps: `if replay := write.claim(body): return replay` → the write → `write.audit(action, entity, body)` → `return write.finish(response)`. `finish` commits; it returns the route's declared status. Keys live in one `idempotency_keys` table per `(actor, key)`, claimed with `INSERT … ON CONFLICT DO NOTHING` in the write's own transaction, so a concurrent duplicate waits and then replays. Only successful responses are stored (the exact bytes); a refusal rolls back and frees the key, so a retry with `approved_by` after `approval_required` works. A replay returns the original status and body plus `Idempotent-Replayed: true`. `get_session` rolls back when a handler raises. Timestamps on audit and key rows come from the store clock.
- **Money writes** (`routes/money.py`) lock the order row before reading anything: `views.load_item(session, id, lock=True)` (one line) or `views.get_order_for_update` + `views.order_items` (cancel). Then `policy.plan_*` decides, and the route writes exactly what the plan says (rows, `refunded_cents`, a return when `return_required`), with every timestamp from the store clock. Routes that can replay return a `Response` and declare `response_model=` for the spec. A response field named after a Python keyword uses `serialization_alias` (`return_` → `"return"`), so type checkers accept the constructor.
- **Ticket routes** (`routes/tickets.py`) lock the ticket row (`views.get_ticket(..., lock=True)`), then check the action against `TRANSITIONS`, the Store design's ticket lifecycle table as data: go ahead, a repeat of the ending (returns the ticket, writes nothing), or 409 `invalid_ticket_state`. Resolve only from `waiting` (reply first); `resolved` and `escalated` are final. The escalation's reason and summary live in columns on `tickets` (all three set or none, by CHECK), never as a message: the thread is the customer conversation.
- **Reset** (`routes/admin.py`) runs in one transaction: it checks the tickets first (a ticket filed after the store clock's now is 400), then `seed.reset(build_world())` and the inserts, then commits. A failure after the wipe rolls `TRUNCATE` back too, so the previous data stays. `/health` is liveness only: no key, no database call (its test runs without `db`, so any database access would fail it).
- **Faults** (`store/api/faults.py`, a pure ASGI middleware) are off until a reset's `faults` object turns them on, and the next reset without one turns them off; there are no environment variables for them, and a restart also turns them off. Each `/v1` request (never `/health` or `/v1/admin/*`) takes one draw from a generator seeded at reset, in arrival order, so the same request sequence meets the same faults. The draw picks a 429 (`Retry-After`) or a 500 before the handler, or for a POST a lost response: the handler commits, then a success is swapped for a 500, so only a retry with the same `Idempotency-Key` shows it happened. `latency_ms` delays every response; `rename` renames response keys everywhere (Content-Length is reset). Injected errors read like real ones. Reset applies the faults only after its commit. Tests set them straight on the app with `app.state.faults.configure(FaultSettings(...))`.
- Handlers get a database session from `DbSession` (`deps.get_session`) and commit their own writes. Routes stay thin: read queries and row → schema conversion live in `store/api/views.py` (the models declare no relationships, so related rows are loaded with explicit, batched queries). Lists come newest first; the parts of one order come in the order they happened.
- API tests (`conftest.py`): `client` is a `TestClient` on a fresh app with test keys; send `AUTH` or `ADMIN_AUTH` as headers. Its clock is frozen at `ANCHOR`, so every scenario sits on its boundary. Add the `db` fixture for the seeded `store_test`, and `scenarios` to look orders up by scenario key (`scenarios["r8-partial"].order_id`) instead of hard-coding ids: each test runs in a transaction that is rolled back, and a handler's `commit()` becomes a savepoint, so tests never see each other's writes. Without `db`, the test app refuses database access (`no_database`), so a test can never reach the dev database by accident. Rows a test inserts itself (tickets: the seed has none) are committed, not just flushed: a refused request rolls its session back, which would take an uncommitted row with it (under `db`, the commit only releases a savepoint). Tests that need real commits on separate connections (concurrency) use the `committing` fixture, which reloads the seed afterwards. A lock test holds the lock itself and waits until the requests show up as blocked in `pg_stat_activity` (end the watching transaction after each read: the view is a per-transaction snapshot), so a missing lock fails the test instead of passing by luck (`test_concurrent_refunds_on_one_order_are_serialized`; the helpers `waiting_on_locks` and `activity` are in `conftest.py`). `TestClient` uses `httpx2` (Starlette deprecates plain `httpx`).

## MCP server

`packages/mcp_server/`: an `MCPServer` (`mcp==2.3.0`, pinned exactly) over its own HTTP client for the store. `uv run python -m mcp_server` serves over stdio (store key from `MCP_STORE_API_KEY`; see Settings).

- **Server** (`server.py`): `build_server(make_store)` creates the `MCPServer` (its `serverInfo.version` is the package version, read with `importlib.metadata`) and registers each tool module; `main()` loads the settings (exits 2 with the message on `ConfigError`) and runs stdio. stdout carries the protocol: never `print` to it; logs go to stderr. The `httpx2` logger is held at WARNING because request URLs carry customers' emails and names. `protocol_log.LogProtocolVersion` (server middleware, `MCPServer(middleware=...)`) logs the agreed protocol version once at INFO: from the `initialize` result for 2025-11-25 hosts, or from the first request at 2026-07-28 (no handshake). Hosts don't always show it (Claude Desktop logs `initialize` without its params).
- **Shared state** (`context.py`): the lifespan opens one `StoreClient` and one `CaseBook` for the server's life and yields `AppContext(store=..., cases=...)`. `build_server(make_store, make_cases)`: `main` passes `postgres_cases(url)`, the tool tests `memory_cases`. A tool takes `ctx: ToolContext` and calls `store(ctx)`. `ToolContext` must stay a plain `TypeAlias`, never a `type` statement: the SDK finds the context parameter by its annotation, and through a `TypeAliasType` `ctx` would become a tool argument (a test catches this). `AppContext` also holds the `CaseBook` (`cases(ctx)`).
- **Tools** (`tools/<area>.py`, each with `register(server)`): an async function with `@server.tool(title=..., annotations=ToolAnnotations(...))`. The docstring is the description the model reads: say when to use the tool and when not. Arguments are `Annotated[..., Field(description=...)]`, with the spec's limits (e.g. `min_length`) so bad input is refused before the store. Return a Pydantic model: the SDK adds an `outputSchema`, and results carry `structuredContent` plus a JSON text rendering.
- **Errors** (`errors.py`): wrap every store call in `with store_errors():`, which turns `StoreError` into `ToolError` (an `isError` result the model reads). Any other exception reaches the model as just "Error executing tool <name>". `tool_message` adds the store's `details.errors` (a 400's message is only "Invalid request.") and a retry hint unless the store's message gives one. `store_errors(not_found="...")` adds a tool's hint to a 404: which id to check and which tool gives it. The store's other details follow as `name=value` (`max_refund_cents=3800`: the store's messages give dollars, the model works in cents), except on a 404 (they repeat the id) and never `idempotency_key`. Every message ends with `Next: ...`, the next step for its code from `NEXT_STEPS` (one `NextStep` per store `ErrorCode` and per client code; `test_errors.py` checks the table against `docs/openapi.json`). A step may name store details in braces (`{max_refund_cents}`) and then must carry `without_details`, used when one is missing or null. A tool's `not_found` hint replaces the generic step. A failed write with `maybe_applied` then says repeating the call with the same arguments is safe (the retry replays). Add a step in the same PR as a new store code.
- **Cases** (`cases.py`, `case_db.py`, `tools/cases.py`; settled Dec 15, stored in Postgres since #51): `open_case(ticket_id)` reads the ticket (`GET /v1/tickets/{id}`), issues a `case_id` (`case_` + 16 random hex, `secrets`), and returns the ticket (sender's `customer_email`, subject, body, thread) with the case. **One case per ticket**: opening it again returns the same case (`already_open: true`), because two cases would give one refund two idempotency keys. A `CaseBook` (protocol: async `open`, `get`) keeps them: `PostgresCaseBook` (`case_db.py`, the `cases` table in the `cases` database, async SQLAlchemy on psycopg 3) for the server, so cases outlive a restart and every server process sees the same ones; `MemoryCaseBook` for the tool tests. `test_case_store.py` runs one suite against both. One case per ticket holds across processes: `INSERT … ON CONFLICT (ticket_id) DO NOTHING`, then read the row (a race test holds an uncommitted insert and checks the second open waits and returns it). A database failure during a tool is a `ToolError` (`case_store_errors`), never a crash. At startup `main` runs `check_case_store`: the database must answer and be at this code's Alembic head, or the server exits 2 saying what to do (`just up` / `just migrate`); messages show the URL without its password (`safe_url`). Every tool after `open_case` (reads included, `find_customer` too; #52) takes `case_id` (`CaseId` in `cases.py`) and calls `await require_case(ctx, case_id)` first, which raises a `ToolError` (call `open_case`, never invent one) for an id this server didn't issue, before any store call. The case records `as_of`, the ticket's `created_at` as a UTC date, fixed when the case is first opened; the server sends it to eligibility, refunds and replacements, so the store judges the day the customer wrote in, never its own today (migration 0002 made it required and cleared older cases). `open_case` is `read_only_hint=False` (it records the case) and `idempotent_hint=True`. The server `INSTRUCTIONS` now start every ticket with `open_case`.
- **`issue_refund`** (`tools/refunds.py`; settled Dec 17, #39): the model passes `case_id`, `order_item_id`, `amount_cents` (`gt=0`) and `reason`, nothing else: no method (the store's policy picks it), no key, no `approved_by` or `as_of`. The key is `idempotency_key(case, "issue_refund", order_item_id, amount_cents)` (`cases.py`: SHA-256 of the parts joined with `\x1f`), so the same call in the same case refunds once and the result says `replayed`; another case or amount is a new attempt the store judges (R8 caps the total). `reason` is not in the key on purpose: a different reason for the same refund is 409 `idempotency_conflict`, not a second refund. Annotations `destructive_hint=True`, `idempotent_hint=True`. `approval_required` is a readable refusal until Phase 4. Later write tools derive their keys the same way.
- **`cancel_order`** (`tools/cancellations.py`) and **`create_replacement`** (`tools/replacements.py`; settled Dec 17, #40): `issue_refund`'s pattern. `cancel_order(case_id, order_id)` cancels the whole unshipped order (R1), key from case + order; a repeat in the case replays, another case gets `order_not_cancellable` with `status=cancelled`. `create_replacement(case_id, order_item_id, reason)` has no `qty` (a replacement covers the whole line), key from case + item (not reason). Results rename ids (`order_id`, `refund_id`, `replacement_id`) and carry `replayed`. A second replacement for a line, from any case, is the store's `already_replaced` (R9, #46).
- **`reply_to_ticket`** and **`escalate_ticket`** (`tools/tickets.py`; settled Dec 18, #41): neither takes a ticket id; the ticket comes from the case (`case.ticket_id`). `reply_to_ticket(case_id, message)` keys on case + text, so a retried reply is posted once (`replayed`); `open_world_hint=True` (the customer reads it), not destructive. `escalate_ticket(case_id, reason, summary)` sends no key (the spec has none): `reason` is one non-blank line, checked before the store. The store answers a same-body repeat with 200 and no replay header, so the result can't say whether it was a repeat; it reports the ticket escalated. Escalated and resolved are final: the store's 409 `invalid_ticket_state` comes back with `status=… , action=…`.
- **`find_customer`** (`tools/customers.py`): exactly one of `email` (exact, case-insensitive) or `name` (partial, 2+ characters). Returns `FoundCustomers(matches, summary)`; no match is an empty list, not an error. Name-search results mask emails (`mask_email`: `j***@example.com`); an email search shows the email in full.
- **`list_orders`, `get_order`** (`tools/orders.py`) and **`check_refund_eligibility`** (`tools/eligibility.py`): ids are `ge=1`, `reason` is the `Reason` enum, so bad input never reaches the store. Results are the tools' own models, not the store's: every bare `id` becomes `order_id`, `order_item_id`, `refund_id`, ... (the model passes ids between tools, and an order id taken for an item id is the likeliest slip). Converting is explicit (`overview`, `full_order`), or `model_validate(..., from_attributes=True)` where the fields match (`verdict`). An ineligible item is a result (`eligible: false`), not an error. They take `case_id`; eligibility sends the case's `as_of`. Amounts are integer cents.
- **Call log** (`call_log.py`; settled Dec 20, #52): the `LogToolCalls` middleware records every `tools/call` that names a case this server issued (the `case_id` argument, or `open_case`'s returned case) in the case book: tool, arguments, and the error text the model read (None on success); Postgres keeps them in `tool_calls` (foreign key to `cases`). Calls with an unknown `case_id` aren't logged (the tool refused them). A failed log write is a warning on stderr and never changes the tool's answer. Tests read the log through a `MemoryCaseBook` passed as `lambda: nullcontext(book)`.

- **Claude Desktop** runs the server as `<abs path to uv> run --directory <repo> python -m mcp_server` with `MCP_*` in the config's `env` (README). Desktop starts it from an undefined working directory with only the variables it is given, so the server must never depend on the current directory or a shell `PATH`. Its stderr goes to `~/Library/Logs/Claude/mcp-server-hearth-and-kettle.log`. Desktop 19.9903.1 negotiates **2025-11-25** (the `initialize` handshake; #30), over two connections (`claude-ai` and `local-agent-mode-…`), so it is a pre-2026 host: Phase 4's questions must work through the fallback.
- **Settings** (`mcp_server/settings.py`): `MCP_STORE_URL` (default `http://127.0.0.1:8000`), `MCP_STORE_API_KEY` (required, `SecretStr`, 16+ characters), `MCP_STORE_TIMEOUT_SECONDS` (default 10), `MCP_CASES_DATABASE_URL` (default the dev `cases` database; in `CasesDatabaseSettings`, which the case store's Alembic `env.py` reads without needing a store key). `load_settings()` raises `ConfigError` naming the variable, so a server without a key stops at startup instead of getting a 401 on its first call. Its message is built from field names only, never `str(ValidationError)`, which would echo the key.
- **`store_client.py`** is the only way to reach the store, written by hand against `docs/openapi.json`. Each endpoint is declared once as an `Endpoint(path, response model, allowed query params)` and listed in `ENDPOINTS`; methods go through `_get`, which refuses an undeclared query parameter. Every failure is a `StoreError` (`code`, `message`, `status`, `details`, `retry_after`): the store's envelope code, or the client's own `timeout`, `unreachable` (not retried) or `bad_response` (not the envelope, or a success missing a field). Reads retry once on 429, 500 or a timeout, only when `Retry-After` ≤ `MAX_RETRY_WAIT_SECONDS` (5); otherwise the error goes to the agent with `retry_after`. Writes go through `_post` and are **never retried**: each is a `WriteEndpoint(path, request model, response model, success status, idempotent)` in `WRITE_ENDPOINTS`; every write sends `X-Case-Id`, and the ones the spec declares (`idempotent=True`: refunds, cancel, replacements, messages; not escalate) send `Idempotency-Key`. Both are the caller's (the MCP server derives them from the case), checked to 1–`HEADER_MAX_LENGTH` (200) characters before sending. A write returns `Written(value, replayed)` (`Idempotent-Replayed: true` → `replayed`). A failed write sets `StoreError.maybe_applied` when it may have happened anyway: a timeout, a connection lost after sending, a 5xx (the store can commit, then lose the response: the `lost_response` fault), or a success whose body we can't read. A refusal (4xx, including 429) or a request that never left (`ConnectError`, `ConnectTimeout`, `PoolTimeout`) is `maybe_applied=False`. The safe follow-up to `maybe_applied` is the same write with the same key, which replays.
- **`store_models.py`**: response models (`extra="ignore"`, frozen), one per spec schema of the same name (`spec_name` when it differs, e.g. `Eligibility` → `EligibilityOut`), enums copied from the spec. Fields we read are required, with `| None` exactly where the spec allows `null`. Add only the fields a tool uses. Request bodies are `StoreRequest` models (`extra="forbid"`, frozen) with exactly the spec schema's fields, required where the spec requires them, sent with `None` left out (`model_dump_json(exclude_none=True)`). A spec field named after a Python keyword is read through an alias (`return_ = Field(alias="return")`).
- **`test_store_contract.py`** checks every `Endpoint`, `WriteEndpoint` and model against the committed spec (writes: POST, path params, required headers and their length limits, body schema, the one success status) (paths, query params, the 200 schema, field names, types, nullability, required-ness, enum values). When a store change breaks it, fix the client in the same PR. Check that it still catches drift by breaking a model on purpose.
- **Tool tests** go through `mcp.client.Client(build_server(lambda: store.client(settings)))`, the whole protocol in memory: the `client` fixture and the `text` helper in `conftest.py` (`test_find_customer.py`, `test_order_tools.py`); `test_stdio.py` launches `python -m mcp_server` as a subprocess with an environment built from scratch.
- **Tests** fake the store at the transport: `FakeStore` in `tests/conftest.py` wraps `httpx2.MockTransport`, queues replies with `store.then(...)` (responses or exceptions to raise), records requests, and records retry waits instead of sleeping. Async tests use anyio (`pytestmark = pytest.mark.anyio`; the `anyio_backend` fixture pins asyncio). No test imports `store`. Only the case store's tests need Postgres: `cases_test_url` (`cases_test`, migrated to head, emptied per test); they skip without Postgres, and CI sets `MCP_REQUIRE_DB=1` to fail instead. `test_stdio.py` needs it too (the server checks its case store at startup).
- Trying the client or the server against a real store: run uvicorn with throwaway `STORE_*` keys pointed at `store_test` (`STORE_DATABASE_URL=...store_test`), since turning faults on means a reset, which wipes the database.

## Database migrations (Alembic, SQLAlchemy 2.0)

- One Alembic setup per database: `packages/store/alembic/` and `packages/mcp_server/alembic/`, each with its own version table. Never share a migration history across them.
- Run Alembic from `packages/store` (`cd packages/store && uv run alembic ...`). New revision: `uv run alembic revision --autogenerate --rev-id 0002 -m "..."`; ruff formats and lints it via post-write hooks.
- Autogenerate is a first draft only. For a new table it does include CHECK constraints and the `lower(name)` expression index; it does **not** detect a CHECK added to or changed on an existing table (write `op.drop_constraint` / `op.create_check_constraint` by hand). Review every generated file.
- Migration 0001 is the Store design SQL as models; migrations are now the schema's source of truth.
- `just migration-check` must pass before committing a migration.
- Eval resets never touch the schema: `TRUNCATE ... RESTART IDENTITY CASCADE` + reseed.

## Commands

`just` with no args lists recipes.

```
just up                # start Postgres and wait until healthy
just down              # stop it (data kept)
just reset-db          # wipe the volume, re-run the init script, migrate (asks first)
just psql [db]         # psql in the container; db defaults to store
just migrate           # alembic upgrade head on the dev store database, then the dev cases database
just seed              # wipe the dev database and load the seed world
just migration-check   # on store_test and cases_test only: base → head → alembic check → base → head
just lint              # ruff check + ruff format --check + lint-imports
just fmt               # ruff format + ruff check --fix
just test [args]       # uv run pytest packages [args]
just test-cov          # all tests; fails unless store/policy.py has 100% line + branch coverage
just openapi           # regenerate docs/openapi.json from the store API (commit it with the change)
just serve-store       # the store API on 127.0.0.1:8000 (/docs), reloading; STORE_* from .env
just inspect [era]     # MCP Inspector 2.19.0 (web) on the stdio server; era auto (2026-07-28) | modern | legacy
```

Single test: `just test packages/store/tests/test_policy.py::test_name`.

Any warning fails the test run (`filterwarnings = ["error"]` in the root `pyproject.toml`), so deprecations surface the day they appear. Fix the cause; if that has to wait (e.g. a third-party warning), add a narrow `"ignore:<message>:<Category>"` entry there with a comment saying why.

Database tests use the `test_engine` fixture (`packages/store/tests/conftest.py`): it migrates `store_test` to head and skips when Postgres is down. CI sets `STORE_REQUIRE_DB=1`, which turns that skip into a failure.

`just inspect` needs Node (npx) and a running store. Inspector launches the server as `uv run --env-file .env python -m mcp_server`, so the server loads `MCP_*` itself and the key never reaches a command line; Claude can't run the recipe (the guard blocks `.env`), so to check it, run Inspector's CLI mode with `-e` throwaway keys against a store on `store_test`: `npx -y @modelcontextprotocol/inspector@2.19.0 --cli -e MCP_STORE_URL=... -e MCP_STORE_API_KEY=... --protocol-era auto --method tools/list -- uv run python -m mcp_server` (also `--method initialize` for the negotiated version, `--method tools/call --tool-name X --tool-arg k=v`). Always pass `--protocol-era`: Inspector defaults to `legacy` (2025-11-25).

Planned recipes from the design doc, added when their code exists: `agent`, `eval`.

## CI and branch rules

`.pre-commit-config.yaml` runs on every `git commit`, on staged files only: file hygiene (whitespace, final newline, YAML/TOML syntax, merge markers, large files, private keys), ruff check --fix and ruff format, lint-imports, `uv lock --check`, regenerating `docs/openapi.json` when store code changes, GitHub workflow and issue-form schema checks (`check-jsonschema`), and hard blocks on `.env*` (except `.env.example`) and `evals/tickets/holdout*`. Ruff and import-linter run via `uv run --frozen`, so their versions come from `uv.lock`, not from the hook config. A fixer that changes a file fails the commit: re-stage and commit again. Install once per clone with `uv run pre-commit install`. No tests or DB checks here; those are CI's.

`.github/workflows/ci.yml` runs one job, `check`, on every PR and on pushes to `main`: `uv sync` (with `UV_LOCKED=1`, so a stale `uv.lock` fails), `pre-commit run --all-files`, `just lint`, `just up` (a fresh Postgres runs the init script), `just migration-check`, `just test-cov` (with Postgres up, so database tests run; fails below 100% coverage of `policy.py`). Reproduce a failure locally with the same recipes; read CI logs with `gh run view --log-failed`.

- Actions are pinned to full commit SHAs with a version comment. `astral-sh/setup-uv` publishes no floating major tag, so `@v10` doesn't resolve.
- A ruleset on `main` blocks direct pushes, force-pushes and deletion, and requires a PR whose `check` passed on a branch up to date with `main`. Work on a branch. If the job is renamed, update the required check in the ruleset too, or PRs will wait forever.

## Issues and PRs

Every implementation-plan task has a GitHub issue, linked from the plan tab, under its phase's milestone: Phase 1: #9–#16 ("Phase 1 · Backend", closed); Phase 2: #26–#30 ("Phase 2 · Read-only MCP server", closed); Phase 3: #37–#42 and #46 (R9, one remedy per item; store) ("Phase 3 · Write tools"). Phase 4: #51–#58 ("Phase 4 · State and elicitation"; #56, manager approval, is `status/needs-decision`). Phases 5–8 have milestones (… "Phase 8 · Optional") and get their issues when we reach them; #35 (masked emails) waits in Phase 5. Labels: `type/feature|chore|bug`; `area/store|mcp-server|agent|evals`; one per phase, `phase/1-backend`, `phase/2-mcp-readonly`, `phase/3-write-tools`, `phase/4-state-elicitation`, `phase/5-agent`, `phase/6-evals`, `phase/7-deploy`, `phase/8-optional`; `status/needs-decision` (open design question; record the outcome in the design doc and drop the label).

- Issues come from the forms in `.github/ISSUE_TEMPLATE/` (feature, bug, chore; blank issues are off). A feature issue has Summary, Why, Scope, Out of scope, Acceptance criteria, Technical notes, Open questions, Dependencies, References. From the terminal, `gh issue create --body-file` with the same sections.
- PRs follow `.github/pull_request_template.md`: Summary with `Closes #n` (closes the issue on merge), Changes, Testing, Checklist. With `gh pr create --fill`, write the body afterwards (`gh pr edit <n> --body-file -`); `--fill` uses the commit message, or the branch name when there are several commits.
- Branch names: `feature/<topic>` or `chore/<topic>`.

## Claude Code hooks

Configured in `.claude/settings.json`; scripts in `.claude/hooks/` (stdlib Python, run with `python3`). Review or toggle them with `/hooks`.

- **Guard (PreToolUse, Bash):** `guard_bash.py` denies commands that read `.env`, touch `evals/tickets/holdout*`, run `alembic downgrade` without `store_test`, `docker compose down -v`, `just reset-db`, or `DROP ...`. The deny reason tells Claude what to do instead; ask the user for those actions. `onFailure: block` makes a crashing guard fail closed. File tools are covered separately by `permissions.deny` (`.env`, holdout).
- **Format on edit (PostToolUse, Edit|Write):** `format_python.py` runs `ruff format` and import sorting on the edited `.py` file. Not full `ruff check --fix`, which would delete an import added one edit before its first use.
- **Stop gate (Stop):** `stop_gate.py` runs `just lint` and `just test -q` when the working tree is dirty; a failure blocks the end of the turn and feeds the output back. If it fails again while already continuing (`stop_hook_active`), it hands over to the user instead of looping. Keep it fast: database tests run only if Postgres is already up (otherwise they skip), and `migration-check` stays in CI.

These guards stop mistakes, not a determined command; CI and the `main` ruleset are the backstop.

## Evals

- `evals/tickets/dev.jsonl` holds the 40 tuning tickets. The 10 holdout tickets stay out of the repo (gitignored file or private gist), and are never read or added: they are the check against overfitting the prompt to the dev set, so any look at them during tuning spoils them.
- Grading of outcome and amount is deterministic, from the case records; only reply text goes to an LLM judge.
- After any change to the agent prompt or tool descriptions: rerun the full set and commit the scores in `evals/results/` alongside the change.

## Open decisions

Record the outcome in the design doc when settled.
- Manager approval (R7), before Phase 4 (Store design tab, Open decisions): who answers an approval (any name, or a known manager?); how the host routes it (one elicitation callback serves every question, so approvals must be told apart from customer questions and never reach the model); whether the store verifies it (today it checks only that `approved_by` is present: trust the MCP server, check a manager list, or require a signed approval tied to order, amount and case).

Settled (recorded in the design doc, Nov 22):
- Status columns: `VARCHAR` + `CHECK`, not Postgres `ENUM`.
- Case store: a second database (`cases`) in the same Postgres container, with its own role.
- Identity columns instead of `BIGSERIAL`; extra order-timestamp CHECKs; `refunds.rule` limited to R1–R5 by CHECK; indexes on lookup foreign keys.

Settled Nov 24 (see Seed):
- Eval tickets reach the `tickets` table through the harness (`POST /v1/admin/reset` with the run's tickets), not the seed.
- Seed dates are offsets from `ANCHOR` = `FROZEN_NOW` = 2026-06-01 12:00 UTC.
- The seed includes multi-quantity lines.

Settled Nov 27:
- R7 scope: per order, running total (see Architecture).

Settled Nov 28:
- The rule readings: day counting, R4 at day 10, damaged vs defective, the per-unit $50 threshold, the R3 fee rounding (see Architecture).

Settled Dec 1 (see Store API):
- The API contract details: JSON everywhere (policy text in `{"markdown"}`), 400 for bad input, required `X-Case-Id` and `Idempotency-Key`, 401 for a normal key on admin routes, eligibility echoes `as_of`, `GET /v1/orders` needs `customer_id`, the cancel and reset shapes.
- The OpenAPI spec is generated from the code and committed, with a drift check, rather than written by hand.

Settled Dec 8–9 (see Store API, ticket routes; the table is in the Store design tab, §1 Ticket lifecycle):
- Ticket transitions: resolve only from `waiting`; `resolved` and `escalated` are final (409 `invalid_ticket_state`); repeating resolve, or escalate with the same body, writes nothing.
- The escalation's reason and summary are columns on `tickets` (migration 0003), not a message. Reset takes no escalation until an eval ticket needs one.

Settled Dec 9 (see Store API, Faults):
- Faults are switched on only by the reset body; one seeded draw per request; 500s before the handler plus a lost-response rate for POSTs; `rename` applies to every response.

Settled Dec 13 (Build Spec tab, open questions):
- MCP SDK: the official Python SDK, `mcp`, pinned to 2.3.0, not FastMCP; protocol 2026-07-28 from the start (a stdio spike confirmed `server/discover` and `input_required`, and that one server still serves 2025-11-25 hosts). At 2026-07-28 the server can't call the client: a tool that needs an answer returns `InputRequiredResult`, and the client retries with the answers. Ask for input with `Annotated[T, Resolve(fn)]` parameters (filled by our code, hidden from the model, asked on either protocol version). Resolvers re-run every round, so keep them safe to repeat. Never return `InputRequiredResult` from an `MCPServer` tool body: it fails on pre-2026 connections.

Settled Dec 13 (#26; Build Spec tab, MCP server, Calling the store; see MCP server):
- The store client is written by hand, not generated from the spec; a contract test guards it.
- Reads retry once (429, 500, timeout) when `Retry-After` ≤ 5s; otherwise the error, with `retry_after`, goes to the agent. Writes are never retried by the client.
- Response models ignore unknown fields and require the ones they read, so the `rename` fault surfaces as `bad_response`.

Settled Dec 13 (#27; Build Spec tab, MCP server, Tool results):
- Tools return structured results (Pydantic models → `structuredContent` + `outputSchema`).
- `find_customer` masks emails in name-search results; an email search shows the email in full.
- The server reads its settings from environment variables only, never a file: a just recipe loads `.env` for itself (`uv run --env-file`), and Claude Desktop passes them in its `env` config.

Settled Dec 13 (#29; see Commands):
- MCP Inspector is pinned (`inspector_version` in the justfile, 2.19.0); bump it on purpose.
- The server Inspector launches loads `.env` itself (`uv run --env-file .env`), not Inspector `-e` flags, so the key stays off command lines and out of Inspector's settings. `MCP_STORE_API_KEY` is in `.env.example`.

Settled Dec 15 (#38; Build Spec tab, State):
- Case ids before Phase 4: a minimal `open_case(ticket_id)` in Phase 3 issues the `case_id` on the server and keeps it in memory; write tools refuse a `case_id` the server didn't issue. Phase 4 moves cases into the `cases` table without changing the tool. Not the ticket id, and not a string the model passes.

Settled Dec 15 (#37; see MCP server, `store_client.py`):
- Writes are sent once and never retried, not even a 429 with a short `Retry-After`; whether a failed write may have happened is `StoreError.maybe_applied`, and the follow-up is the caller's (same key → replay).
- Which writes send `Idempotency-Key` comes from the spec (cancel needs one too; escalate doesn't), declared per `WriteEndpoint` and contract-tested.

Settled Dec 18 (#41; see MCP server, `reply_to_ticket`):
- The reply argument is `message` (Build Spec), keyed on case + text; `reply_to_ticket` is open world. `escalate_ticket`'s `reason` is one line.

Settled Dec 20 (#52; see MCP server, Cases and Call log):
- Every tool after `open_case` takes `case_id`, `find_customer` included (a change from the Build Spec). The case's `as_of` is the ticket's `created_at` (UTC date), sent to eligibility, refunds and replacements. One middleware logs each call against its case. Migration 0002 cleared the earlier cases (throwaway test data).

Settled Dec 20 (#51; see MCP server, Cases):
- Cases live in the `cases` database (`MCP_CASES_DATABASE_URL`, default the dev `cases` database), through async SQLAlchemy on psycopg 3. Tool tests keep an in-memory case book, held to the Postgres one by a shared suite. The server checks the case store at startup (reachable, migrated to head) and exits with a clear message otherwise.

Settled Dec 20 (#42; see MCP server, Errors):
- Every tool error ends with a next step, one per error code, filled with the store's details. `unauthorized`: a setup problem, don't retry, escalate (stop if that fails too). `internal`, `timeout`, `bad_response`: try once more, then escalate.

Settled Dec 18 (#46; see Architecture, R9):
- One remedy per item (R9): no refund or second replacement after a replacement, no replacement after any refund. Enforced in `policy.py` and by a unique index (migration 0004). Recorded in the Store design tab.

Settled Dec 17 (#39; see MCP server, `issue_refund`):
- `create_replacement` takes no `qty` (the whole line); `cancel_order` and `create_replacement` keys come from case + order / case + item. A line replaced twice across cases is a store bug, #46.
- `issue_refund` takes no `method`: the store's policy chooses it. The key is derived from case, tool, item and amount (not reason). Tool errors add the store's details in `name=value` form.

Settled Dec 13 (#28; Build Spec tab, MCP server, Read-only tools):
- No `case_id` on the read tools until Phase 4, when `open_case` arrives with it (not an unchecked string now). Done in #52.
- `check_refund_eligibility` sends no `as_of` in Phase 2: the store judges as of its own today (`FROZEN_NOW` in evals). From Phase 4 the server sends the ticket's `created_at`; the model never supplies it.
- Money is integer cents everywhere the model sees it (`*_cents`); Phase 3 renames `issue_refund`'s `amount_usd` to `amount_cents`.
