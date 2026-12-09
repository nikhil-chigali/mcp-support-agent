"""Shared fixtures. Database tests run against store_test, which may be wiped."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from store.api.app import create_app
from store.api.deps import get_session
from store.api.settings import ApiSettings, get_api_settings
from store.seed import ANCHOR, SeededOrder, build_world, reset

TEST_DATABASE_URL = os.environ.get(
    "STORE_TEST_DATABASE_URL",
    "postgresql+psycopg://store_app:store_app@localhost:5432/store_test",
)
STORE_PACKAGE = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def test_engine():
    """An engine on store_test, migrated to head.

    Without Postgres the database tests are skipped, so `just test` still works
    with the container down. CI sets STORE_REQUIRE_DB=1 to make that a failure
    instead: a skipped test there would hide a broken database step.
    """
    engine = create_engine(TEST_DATABASE_URL)
    try:
        with engine.connect():
            pass
    except OperationalError:
        if os.environ.get("STORE_REQUIRE_DB"):
            raise
        pytest.skip("store_test is not reachable; run `just up`")

    # A subprocess, because alembic's env.py reads STORE_DATABASE_URL at import.
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=STORE_PACKAGE,
        env={**os.environ, "STORE_DATABASE_URL": TEST_DATABASE_URL},
        check=True,
        capture_output=True,
    )
    yield engine
    engine.dispose()


# --- API ------------------------------------------------------------------------

# Test-only keys; the store reads real ones from STORE_API_KEYS / STORE_ADMIN_API_KEY.
MCP_KEY = "test-mcp-server-key"
ADMIN_KEY = "test-admin-key-0000"
AUTH = {"X-API-Key": MCP_KEY}
ADMIN_AUTH = {"X-API-Key": ADMIN_KEY}


@pytest.fixture
def app() -> FastAPI:
    """A fresh app with test keys and the clock frozen at ANCHOR.

    Add `db` to a test to give it the seeded database too.
    """
    app = create_app()
    settings = ApiSettings(
        api_keys={"mcp-server": SecretStr(MCP_KEY)},
        admin_api_key=SecretStr(ADMIN_KEY),
        frozen_now=ANCHOR,  # the seed's "now": every scenario sits on its boundary
    )
    app.dependency_overrides[get_api_settings] = lambda: settings
    # Without this, a test that forgets `db` would talk to the dev database.
    app.dependency_overrides[get_session] = no_database
    return app


def no_database():
    raise AssertionError("This request needs the database: add the `db` fixture to the test.")


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


@pytest.fixture(scope="module")
def scenarios(test_engine) -> dict[str, SeededOrder]:
    """Load the seed world into store_test, once per module; scenario key -> where it landed.

    Tests look orders up by scenario (``scenarios["r8-partial"].order_id``), so they
    say what they test and don't hard-code ids.
    """
    with Session(test_engine) as session, session.begin():
        seeded = reset(session, build_world())
    return {s.scenario: s for s in seeded}


@pytest.fixture(scope="module")
def seeded_engine(test_engine, scenarios):
    return test_engine


@pytest.fixture
def db(app: FastAPI, seeded_engine):
    """A session inside a transaction that is rolled back after the test.

    The app's requests use this same session, so a test sees its own writes and the
    next test starts from the clean seed again. join_transaction_mode="create_savepoint"
    turns a handler's session.commit() into a savepoint release, so the outer
    transaction (and the rollback) stays in charge.
    """
    connection = seeded_engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")

    def request_session():
        # Like get_session: a handler that raises rolls back. Here that undoes the
        # request's savepoint only; the test's outer transaction carries on.
        try:
            yield session
        except Exception:
            session.rollback()
            raise

    app.dependency_overrides[get_session] = request_session
    try:
        yield session
    finally:
        session.close()
        outer.rollback()
        connection.close()


@pytest.fixture
def committing(app: FastAPI, seeded_engine):
    """Each request gets its own session and really commits, like production.

    Two requests at once need two connections, which the rollback-only `db`
    fixture can't give. The seed is reloaded afterwards for the next tests.
    """
    make_session = sessionmaker(seeded_engine)

    def request_session():
        with make_session() as session:
            try:
                yield session
            except Exception:
                session.rollback()
                raise

    app.dependency_overrides[get_session] = request_session
    yield make_session
    with make_session() as session, session.begin():
        reset(session, build_world())


# --- Lock tests -----------------------------------------------------------------


def waiting_on_locks(session: Session) -> int:
    """How many connections are blocked on a lock right now.

    pg_stat_activity is a snapshot taken once per transaction, so end the
    transaction after reading: otherwise every poll sees the first poll's answer.
    """
    waiting = session.scalar(
        text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
    )
    session.rollback()
    return waiting or 0


def activity(session: Session) -> list:
    """What every connection to this database is doing: printed when a lock test fails."""
    return list(
        session.execute(
            text(
                "SELECT pid, state, wait_event_type, wait_event, left(query, 60) "
                "FROM pg_stat_activity WHERE datname = current_database()"
            )
        )
    )
