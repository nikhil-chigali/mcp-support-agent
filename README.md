<div align="center">

# mcp-support-agent

**An MCP server wrapping a fake kitchenware store, and a Claude support agent that resolves its refund tickets, scored by a 50-ticket eval suite.**

[![CI](https://github.com/nikhil-chigali/mcp-support-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/nikhil-chigali/mcp-support-agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/github/license/nikhil-chigali/mcp-support-agent)](LICENSE)
![Python 3.14](https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://pre-commit.com)
<br>
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![PostgreSQL 18](https://img.shields.io/badge/PostgreSQL-18-4169E1?logo=postgresql&logoColor=white)
![SQLAlchemy 2](https://img.shields.io/badge/SQLAlchemy-2-D71F00?logo=sqlalchemy&logoColor=white)
![Model Context Protocol](https://img.shields.io/badge/MCP-server-000000)
![Claude](https://img.shields.io/badge/agent-Claude-D97757?logo=anthropic&logoColor=white)

</div>

---

**Hearth & Kettle** is an invented online kitchenware store. Customers email in about broken kettles, parcels that never came and mugs they changed their mind about. This repo builds the whole support desk around it:

- **`store`:** the store's backend (FastAPI + Postgres). It enforces the refund policy, rules R1–R9, in code: the agent proposes an amount, and the store recomputes the maximum and refuses anything over it.
- **`mcp_server`:** an MCP server that exposes the store to any MCP host as tools, resources and prompts, with its own case store.
- **`agent`:** a Claude agent that works the ticket queue through the MCP server, with a human approval gate on anything that moves money.
- **`evals`:** 50 tickets with known right answers, graded deterministically on outcome and amount, plus an LLM judge for reply quality.

It's a learning project, built one small, tested step at a time, from database to API to MCP to agent.

## Contents

- [How it fits together](#how-it-fits-together)
- [Status](#status)
- [Getting started](#getting-started)
- [Commands](#commands)
- [Guardrails](#guardrails)
- [Repository layout](#repository-layout)
- [Conventions](#conventions)
- [Contributing](#contributing)
- [License](#license)

## How it fits together

```mermaid
flowchart TD
    agent["<b>agent</b><br/>Claude tool-use loop<br/>+ approval gate"]
    mcp["<b>mcp_server</b><br/>tools · resources · prompts"]
    cases[("cases DB<br/>case state")]
    store["<b>store</b><br/>FastAPI · refund policy R1–R9"]
    db[("store DB<br/>Postgres 18")]
    evals["<b>evals</b><br/>50 tickets · grader · judge"]

    agent -- "MCP only" --> mcp
    mcp -- "HTTP only<br/>(docs/openapi.json)" --> store
    mcp --> cases
    store --> db
    evals -. "reset + tickets" .-> store
    evals -. "runs" .-> agent
```

Each layer talks only to the one below it. `mcp_server` never imports `store`, and `agent` never imports either; [import-linter](https://github.com/seddonym/import-linter) fails CI if one does. The two databases are separate as well: the store never learns that cases exist.

## Status

| Phase | What | State |
|---|---|---|
| 0 · Setup | uv workspace, Postgres in Docker, CI, hooks | ✅ done |
| 1 · Backend | schema and migrations, deterministic seed, refund policy, the store API (reads, money writes, tickets, reset, fault injection), `just serve-store` | ✅ done |
| 2 · Read-only MCP server | `find_customer`, `list_orders`, `get_order`, `check_refund_eligibility` over stdio; MCP Inspector; Claude Desktop | ✅ done |
| 3 · Write tools | `open_case`, `issue_refund`, `cancel_order`, `create_replacement`, `reply_to_ticket`, `escalate_ticket`; idempotency keys from the case; a next step on every tool error | ✅ done |
| 4 · State and elicitation | cases, `input_required`, resources, prompts (so far: the case store in the `cases` database; cases record when the ticket was filed, and every tool call is logged against its case) | 🔄 in progress |
| 5 · Agent v1 | tool-use loop, approval gate, queue runner | ⬜ |
| 6 · Evals | ticket set, grader, LLM judge, baseline | ⬜ |
| 7 · Deploy and break it | Streamable HTTP, fault-injection runs | ⬜ |

## Getting started

### Prerequisites

| Tool | Why | Install |
|---|---|---|
| [uv](https://docs.astral.sh/uv/) | Python 3.14, the workspace and every dependency | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| [Docker](https://docs.docker.com/get-docker/) | Postgres 18 via docker compose | Docker Desktop or Docker Engine |
| [just](https://just.systems/) | the project's command runner | `brew install just` · `cargo install just` |
| [Node.js](https://nodejs.org/) *(for `just inspect`)* | runs MCP Inspector through `npx`; 2.19.0 wants Node `^22.23.4`, `^24.22.1` or `>=26.12.1` | `brew install node` |
| [gh](https://cli.github.com/) *(optional)* | PRs and CI logs from the terminal | `brew install gh` |

You don't need to install Python yourself: uv reads `.python-version` and fetches 3.14.

### Setup

```bash
# 1. Clone and install everything (all three packages + dev tools) into .venv
git clone https://github.com/nikhil-chigali/mcp-support-agent.git
cd mcp-support-agent
uv sync

# 2. Create your .env and choose a Postgres superuser name and password
cp .env.example .env
#    edit POSTGRES_USER and POSTGRES_PASSWORD (any values; local only)

# 3. Turn on the commit hooks for this clone
uv run pre-commit install

# 4. Start Postgres, create the schema, load the seed data
just up        # first start runs docker/postgres/init: databases + roles
just migrate   # alembic upgrade head on the dev store and cases databases
just seed      # 40 customers, 120 orders; prints where each scenario landed

# 5. Check that everything works
just test      # database tests run because Postgres is up
```

`just` with no arguments lists every recipe.

### What `just up` creates

The init script runs once, on a fresh volume. It creates two roles, and each can open only its own databases:

| Database | Role | Used for |
|---|---|---|
| `store` | `store_app` | store dev data (`just seed` fills it) |
| `store_test` | `store_app` | tests and `just migration-check`; wiped freely |
| `cases` | `cases_app` | the MCP server's case store |
| `cases_test` | `cases_app` | its throwaway twin |

Role passwords equal the role names: fine for a database that listens on `127.0.0.1` only, never for anything deployed.

### Configuration

`.env` feeds three things: docker compose reads `POSTGRES_USER` and `POSTGRES_PASSWORD`, `just serve-store` loads the `STORE_*` variables, and the MCP server that `just inspect` launches loads the `MCP_*` ones (a variable set in your shell wins over the file). Nothing else reads it: tests, `just seed` and `just migrate` use the defaults below.

| Variable | Default | Meaning |
|---|---|---|
| `STORE_DATABASE_URL` | the local `store` database as `store_app` | where the store and Alembic connect |
| `STORE_API_KEYS` | none, so every request gets 401 | JSON map of caller name → key (16+ chars); the name is recorded in the audit log |
| `STORE_ADMIN_API_KEY` | none | the key for `/v1/admin/*` only |
| `STORE_FROZEN_NOW` | unset: the real clock | pins the store's clock (ISO 8601 with a timezone), as eval runs do |
| `MCP_STORE_API_KEY` | none: the MCP server won't start | the MCP server's key for the store; must be the `mcp-server` key in `STORE_API_KEYS` |
| `MCP_STORE_URL` | `http://127.0.0.1:8000` | where the MCP server finds the store |
| `MCP_STORE_TIMEOUT_SECONDS` | `10` | the MCP server's timeout per store request |
| `MCP_CASES_DATABASE_URL` | the local `cases` database as `cases_app` | where the MCP server keeps its cases; it must be migrated (`just migrate`) or the server won't start |

**Every request gets 401?** The store fails closed: with no keys it refuses everything. Copy the `STORE_API_KEYS` and `STORE_ADMIN_API_KEY` lines from `.env.example` into your `.env` (or set your own, 16+ characters each), restart `just serve-store`, and send the key as the `X-API-Key` header (the **Authorize** button in `/docs`).

### Running the store

```bash
just up && just seed   # Postgres up, seed world loaded
just serve-store       # http://127.0.0.1:8000/docs
```

The seed's dates sit around 2026-06-01. To see the scenarios on their policy boundaries, pin the clock there: `STORE_FROZEN_NOW=2026-06-01T12:00:00Z just serve-store`.

### Inspecting the MCP server

[MCP Inspector](https://github.com/modelcontextprotocol/inspector) shows the server's tools as a host sees them (schemas, annotations, descriptions, errors) and lets you call each one. With the store running in one terminal, in another:

```bash
just inspect           # opens Inspector in the browser, set up to launch the server
just inspect legacy    # the same server as a 2025-11-25 host sees it
```

Inspector launches the server over stdio itself, as `uv run --env-file .env python -m mcp_server`, so the server reads `MCP_STORE_API_KEY` from `.env` (copy the line from `.env.example`). The default era, `auto`, negotiates protocol 2026-07-28; Inspector on its own defaults to `legacy`.

### Using the MCP server from Claude Desktop

Claude Desktop launches the server itself over stdio, from its own config file (on macOS, `~/Library/Application Support/Claude/claude_desktop_config.json`; Settings → Developer → Edit Config opens it). Add the server under `mcpServers`:

```json
{
  "mcpServers": {
    "hearth-and-kettle": {
      "command": "/absolute/path/to/uv",
      "args": ["run", "--directory", "/absolute/path/to/mcp-support-agent", "python", "-m", "mcp_server"],
      "env": {
        "MCP_STORE_URL": "http://127.0.0.1:8000",
        "MCP_STORE_API_KEY": "<the mcp-server key from STORE_API_KEYS in your .env>"
      }
    }
  }
}
```

- **Absolute paths.** Desktop doesn't use your shell's `PATH`, and it starts the server in an undefined working directory, so give `uv` by its full path (`which uv`) and point `--directory` at your clone.
- **The key goes in `env`.** The server reads only environment variables, and Desktop passes the server only the few it is given. This file lives outside the repo; never copy it into the repo.
- **The store must be running** (`just serve-store`) before you ask anything; without it, every tool answers that the store is unreachable.

Restart Claude Desktop after editing the file (quit it fully, not just close the window). The server's tools show up under the tools (search and tools) menu in a new chat. If the server fails to start, Desktop says so, and its log has the reason: `tail -f ~/Library/Logs/Claude/mcp-server-hearth-and-kettle.log` (the server's own errors, such as a missing key, are on its stderr, which lands there too). The server's first line there names the protocol version it and Desktop agreed on: `grep "MCP protocol" ~/Library/Logs/Claude/mcp-server-hearth-and-kettle.log`.

## Commands

### Database

| Command | What it does |
|---|---|
| `just up` | start Postgres and wait until it's healthy |
| `just down` | stop it; data is kept in the volume |
| `just reset-db` | delete the volume, re-run the init script, migrate *(asks first)* |
| `just psql [db]` | open psql in the container; `db` defaults to `store` |
| `just migrate` | apply all migrations to the dev databases (`store`, then `cases`) |
| `just seed` | wipe the dev database and load the seed world |
| `just migration-check` | on `store_test` and `cases_test`: down to base, up to head, `alembic check`, and back again |

### Run

| Command | What it does |
|---|---|
| `just serve-store` | serve the store API on http://127.0.0.1:8000 with interactive docs at `/docs`; reloads on code changes; reads `STORE_*` from `.env` |
| `just inspect [era]` | MCP Inspector (pinned 2.19.0) on the stdio MCP server; the server reads `MCP_*` from `.env`; `era` is `auto` (default, 2026-07-28), `modern` or `legacy` (2025-11-25) |

### Code

| Command | What it does |
|---|---|
| `just lint` | ruff check, ruff format check, import-linter boundaries |
| `just fmt` | format and apply safe lint fixes |
| `just test [args]` | pytest; extra args pass through, e.g. `just test -k refund` |
| `just test-cov` | all tests, failing below 100% line and branch coverage of `store/policy.py` (CI runs this) |
| `just openapi` | regenerate `docs/openapi.json` from the store API; commit it with the change |

### Also handy

| Command | What it does |
|---|---|
| `uv add --package store <pkg>` | add a dependency to one package (from the repo root) |
| `uv add --dev <pkg>` | add a dev tool to the workspace |
| `cd packages/store && uv run alembic revision --autogenerate --rev-id 0002 -m "..."` | draft a migration from model changes; always review it |
| `uv run pre-commit run --all-files` | run every commit hook on the whole repo |
| `gh pr checks --watch` · `gh run view --log-failed` | watch CI · read only the failed steps' logs |

## Guardrails

Mistakes are caught as early and as cheaply as possible. Each layer is a backstop for the one before it:

| When | Layer | What it checks |
|---|---|---|
| on every edit by Claude Code | `.claude/hooks/format_python.py` | formats the edited file and sorts its imports |
| before Claude Code runs a shell command | `.claude/hooks/guard_bash.py` | blocks reading `.env`, touching holdout tickets, `docker compose down -v`, `DROP`, and downgrades outside `store_test` |
| when Claude Code finishes a turn | `.claude/hooks/stop_gate.py` | `just lint` and `just test` if anything changed; a failure sends it back to fix |
| on `git commit` | `.pre-commit-config.yaml` | whitespace and file hygiene, ruff, import boundaries, `uv.lock` in sync, `docs/openapi.json` regenerated, workflow and issue-form schemas, no `.env` or holdout files |
| on every PR | `.github/workflows/ci.yml` | all hooks on all files, lint, a fresh Postgres, `just migration-check`, `just test-cov` |
| on merge | branch ruleset on `main` | no direct pushes; a PR whose CI passed on a branch up to date with `main` |

`CLAUDE.md` gives Claude Code the project's context and rules, and is a good map of the codebase for people too.

## Repository layout

```
.
├── packages/
│   ├── store/            FastAPI + Postgres backend
│   │   ├── src/store/
│   │   │   ├── models.py     SQLAlchemy models (the schema)
│   │   │   ├── policy.py     refund rules R1–R9 as pure functions
│   │   │   ├── seed/         deterministic seed world
│   │   │   └── api/          FastAPI app: schemas, routes, errors, auth
│   │   ├── alembic/          migrations (the schema's source of truth)
│   │   └── tests/
│   ├── mcp_server/       MCP server (coming in phase 2)
│   └── agent/            Claude support agent (coming in phase 5)
├── docs/openapi.json     the store API contract, generated from the code
├── evals/                eval tickets and results
├── docker/postgres/init/ first-start SQL: databases and roles
├── .claude/              Claude Code settings and hooks
├── .github/workflows/    CI
├── justfile              every command above
└── pyproject.toml        uv workspace, ruff, import-linter, pytest
```

## Conventions

- **Money is integer cents** (`*_cents`), never floats.
- **Dates are judged as of when the ticket was filed** (`as_of`), not today. Evals pin the store clock to `2026-06-01 12:00 UTC`, so every run gives the same answers.
- **One error shape:** `{"error": {"code", "message", "details"}}`. Bad input is 400; 422 means the refund policy said no.
- **Every write is idempotent** (`Idempotency-Key`) and traced to its support case (`X-Case-Id` → audit log).
- **The spec is generated, not written:** change the Pydantic models and run `just openapi`. A test fails if `docs/openapi.json` is stale.
- **Holdout eval tickets never enter the repo.** They're the check against tuning the agent to the dev set, and hooks block them.

## Contributing

Work is tracked as GitHub issues, one per task, grouped by phase in milestones. New issues use the forms (feature, bug, chore), and PRs use the template: what and why, `Closes #n`, what was tested. Branch from `main` as `feature/<topic>` or `chore/<topic>`; CI and the ruleset do the rest.

## License

[MIT](LICENSE)
