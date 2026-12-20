"""The case books: in memory (the tool tests) and in Postgres (the server).

One suite runs against both, so the fast tool tests can't drift from what the server does.
The Postgres-only tests show what memory can't: cases shared across server processes, one
case per ticket under a race, a readable error when the database goes away, and the startup
check.
"""

from collections.abc import AsyncGenerator
from datetime import date

import anyio
import pytest
from alembic.script import ScriptDirectory
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from mcp_server import case_db
from mcp_server.case_db import (
    CaseStoreError,
    PostgresCaseBook,
    check_case_store,
    postgres_cases,
)
from mcp_server.cases import CaseBook, MemoryCaseBook, ToolCall, require

pytestmark = pytest.mark.anyio

FILED = date(2026, 5, 30)
UNREACHABLE_URL = "postgresql+psycopg://cases_app:hunter2-secret@127.0.0.1:1/cases"


@pytest.fixture(params=["memory", "postgres"])
async def book(request: pytest.FixtureRequest) -> AsyncGenerator[CaseBook]:
    if request.param == "memory":
        yield MemoryCaseBook()
    else:
        url = request.getfixturevalue("cases_test_url")
        async with postgres_cases(url) as postgres:
            yield postgres


# ---- both books --------------------------------------------------------------------------------


async def test_opening_a_ticket_issues_a_new_case(book: CaseBook) -> None:
    case, new = await book.open(40, FILED)

    assert new is True
    assert case.ticket_id == 40
    assert case.case_id.startswith("case_")


async def test_one_case_per_ticket(book: CaseBook) -> None:
    first, _ = await book.open(40, FILED)
    again, new = await book.open(40, FILED)
    other, _ = await book.open(41, FILED)

    assert (again, new) == (first, False)
    assert other.case_id != first.case_id


async def test_an_issued_case_is_found_by_its_id(book: CaseBook) -> None:
    case, _ = await book.open(40, FILED)

    assert await book.get(case.case_id) == case
    assert await require(book, case.case_id) == case


async def test_a_case_id_never_issued_is_refused(book: CaseBook) -> None:
    await book.open(40, FILED)  # a book with cases in it still knows which ids it issued

    assert await book.get("case_0000000000000000") is None
    with pytest.raises(ToolError, match="Call open_case"):
        await require(book, "case_0000000000000000")


async def test_a_case_keeps_the_day_it_was_opened_with(book: CaseBook) -> None:
    """Opening the ticket again later never moves as_of: the case is judged on one day."""
    case, _ = await book.open(40, FILED)
    again, _ = await book.open(40, date(2026, 6, 20))

    assert case.as_of == again.as_of == FILED
    assert (await require(book, case.case_id)).as_of == FILED


async def test_calls_are_kept_per_case_in_order(book: CaseBook) -> None:
    one, _ = await book.open(40, FILED)
    two, _ = await book.open(41, FILED)
    first = ToolCall(tool="open_case", arguments={"ticket_id": 40}, error=None)
    failed = ToolCall(
        tool="get_order", arguments={"case_id": one.case_id, "order_id": 9}, error="No order 9."
    )

    await book.record_call(one.case_id, first)
    await book.record_call(two.case_id, first)
    await book.record_call(one.case_id, failed)

    assert await book.calls(one.case_id) == [first, failed]
    assert len(await book.calls(two.case_id)) == 1


async def test_a_call_for_a_case_never_issued_is_refused(book: CaseBook) -> None:
    call = ToolCall(tool="get_order", arguments={}, error=None)

    with pytest.raises((KeyError, IntegrityError)):  # memory / Postgres (foreign key)
        await book.record_call("case_0000000000000000", call)


# ---- Postgres only -----------------------------------------------------------------------------


async def test_every_server_process_sees_the_same_cases(cases_test_url: str) -> None:
    """Two books on two engines stand for two server processes (Desktop runs one per
    connection)."""
    async with postgres_cases(cases_test_url) as one, postgres_cases(cases_test_url) as two:
        case, _ = await one.open(40, FILED)

        assert await two.get(case.case_id) == case
        assert await two.open(40, FILED) == (case, False)


async def test_a_race_on_one_ticket_still_gives_one_case(cases_test_url: str) -> None:
    """Another process's insert is in flight (uncommitted) when this one opens the ticket: the
    open waits for it, then returns that process's case instead of making a second."""
    engine = create_async_engine(cases_test_url)
    try:
        async with (
            postgres_cases(cases_test_url) as book,
            engine.connect() as other_process,
        ):
            await other_process.execute(
                text(
                    "INSERT INTO cases (case_id, ticket_id, as_of) "
                    "VALUES ('case_other', 40, '2026-05-29')"
                )
            )
            results = []

            async def open_ticket() -> None:
                results.append(await book.open(40, FILED))

            async with anyio.create_task_group() as tg:
                tg.start_soon(open_ticket)
                await anyio.sleep(0.3)
                assert results == []  # blocked on the other process's row
                await other_process.commit()

        [(case, new)] = results
        assert (case.case_id, new) == ("case_other", False)
    finally:
        await engine.dispose()


async def test_a_lost_database_is_a_readable_tool_error() -> None:
    book = PostgresCaseBook(create_async_engine(UNREACHABLE_URL))

    with pytest.raises(ToolError) as caught:
        await book.open(40, FILED)

    assert "The case store isn't answering, so nothing was done." in str(caught.value)
    assert "hunter2" not in str(caught.value)


# ---- the startup check -------------------------------------------------------------------------


def test_a_migrated_case_store_passes_the_check(cases_test_url: str) -> None:
    check_case_store(cases_test_url)


def test_an_unreachable_case_store_says_what_to_do() -> None:
    with pytest.raises(CaseStoreError) as caught:
        check_case_store(UNREACHABLE_URL)

    message = str(caught.value)
    assert "Can't reach the case store at" in message
    assert "just up" in message
    assert "hunter2" not in message  # the password stays out of logs


def test_a_case_store_behind_the_code_says_to_migrate(
    cases_test_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = ScriptDirectory(str(case_db.MIGRATIONS)).get_current_head()

    class AheadOfTheDatabase:
        def __init__(self, _path: str) -> None: ...

        def get_current_head(self) -> str:
            return "9999"

    monkeypatch.setattr(case_db, "ScriptDirectory", AheadOfTheDatabase)

    with pytest.raises(CaseStoreError, match=f"at migration {head}, but this code needs 9999"):
        check_case_store(cases_test_url)


def test_an_empty_database_says_to_migrate(migrated_cases_test: str) -> None:
    """No `alembic_version` table at all, e.g. a fresh `cases` database."""
    engine = create_engine(migrated_cases_test)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE alembic_version RENAME TO alembic_version_away"))
    try:
        with pytest.raises(CaseStoreError, match="at migration none.*Run `just migrate`"):
            check_case_store(migrated_cases_test)
    finally:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE alembic_version_away RENAME TO alembic_version"))
        engine.dispose()
