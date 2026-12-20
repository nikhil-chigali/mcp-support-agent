# Run `just` to list recipes.

# Throwaway database for migration checks; `downgrade base` drops every table.
store_test_url := "postgresql+psycopg://store_app:store_app@localhost:5432/store_test"
cases_test_url := "postgresql+psycopg://cases_app:cases_app@localhost:5432/cases_test"

default:
    @just --list

# --- Database ---------------------------------------------------------------

# Start Postgres in the background and wait until it is healthy
up:
    docker compose up -d --wait

# Stop Postgres (data is kept in the volume)
down:
    docker compose down

# Delete the database volume and start fresh; re-runs the init script
[confirm("This deletes ALL local database data. Continue? (y/N)")]
reset-db:
    docker compose down -v
    docker compose up -d --wait
    just migrate

# Open psql inside the container, e.g. `just psql store_test`
psql db="store":
    docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d {{db}}'

# Apply all migrations to the dev databases: the store's, then the MCP server's case store
migrate:
    cd packages/store && uv run alembic upgrade head
    cd packages/mcp_server && uv run alembic upgrade head

# Wipe the dev database and load the seed world; prints where each scenario landed
seed:
    cd packages/store && uv run python -m store.seed

# Prove migrations match the models and downgrade cleanly (store_test and cases_test only)
migration-check:
    cd packages/store && STORE_DATABASE_URL={{store_test_url}} uv run alembic downgrade base
    cd packages/store && STORE_DATABASE_URL={{store_test_url}} uv run alembic upgrade head
    cd packages/store && STORE_DATABASE_URL={{store_test_url}} uv run alembic check
    cd packages/store && STORE_DATABASE_URL={{store_test_url}} uv run alembic downgrade base
    cd packages/store && STORE_DATABASE_URL={{store_test_url}} uv run alembic upgrade head
    cd packages/mcp_server && MCP_CASES_DATABASE_URL={{cases_test_url}} uv run alembic downgrade base
    cd packages/mcp_server && MCP_CASES_DATABASE_URL={{cases_test_url}} uv run alembic upgrade head
    cd packages/mcp_server && MCP_CASES_DATABASE_URL={{cases_test_url}} uv run alembic check
    cd packages/mcp_server && MCP_CASES_DATABASE_URL={{cases_test_url}} uv run alembic downgrade base
    cd packages/mcp_server && MCP_CASES_DATABASE_URL={{cases_test_url}} uv run alembic upgrade head

# --- Code -------------------------------------------------------------------

# Loads STORE_* from .env for this recipe only; a variable set in the shell wins over the file.
# Serve the store API on http://127.0.0.1:8000 (try it at /docs); reloads on code changes
serve-store:
    uv run --env-file .env uvicorn store.api.app:app --host 127.0.0.1 --port 8000 --reload --reload-dir packages/store/src

# Regenerate docs/openapi.json from the store's FastAPI app (commit it with the change)
openapi:
    uv run python -m store.api.openapi docs/openapi.json

# Lint, check formatting, and enforce the package boundaries
lint:
    uv run ruff check .
    uv run ruff format --check .
    uv run lint-imports

# Auto-format and apply safe lint fixes
fmt:
    uv run ruff format .
    uv run ruff check --fix .

# Run tests; extra args go to pytest, e.g. `just test -k refund`
test *args:
    uv run pytest packages {{args}}

# All tests, failing unless policy.py has 100% line and branch coverage (CI runs this)
test-cov:
    uv run pytest packages --cov=store.policy --cov-branch --cov-report=term-missing --cov-fail-under=100

# --- MCP server -------------------------------------------------------------

# MCP Inspector, pinned so a new release can't change what we see; bump it on purpose.
inspector_version := "2.19.0"

# Loads MCP_STORE_* from .env inside the server process, so the key never appears on a command line.
# era: auto and modern negotiate 2026-07-28; legacy (Inspector's own default) 2025-11-25.
# MCP Inspector (web UI) on the stdio server; run `just serve-store` first
inspect era="auto":
    npx -y @modelcontextprotocol/inspector@{{inspector_version}} --web --protocol-era {{era}} -- uv run --env-file .env python -m mcp_server
