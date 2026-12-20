"""The case store: the MCP server's own tables in the `cases` database.

The store never learns cases exist; this database is the server's alone (its own role,
`cases_app`, which can't connect to the store's database). Migrations live in
`packages/mcp_server/alembic/`, separate from the store's.

Tools reach it through `PostgresCaseBook` on an async engine (psycopg 3). `check_case_store`
runs once at startup, before the server takes requests: a server that can't reach its cases,
or whose tables are behind the code, stops with a message saying what to do.
"""

import logging
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime
from pathlib import Path

from alembic.script import ScriptDirectory
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import (
    DateTime,
    ForeignKey,
    Identity,
    MetaData,
    String,
    create_engine,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from mcp_server.cases import Case, ToolCall, new_case_id

logger = logging.getLogger(__name__)

MIGRATIONS = Path(__file__).resolve().parents[2] / "alembic"

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {datetime: DateTime(timezone=True)}


class CaseRecord(Base):
    """One case: the server's record of working on one ticket."""

    __tablename__ = "cases"

    case_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Unique: one case per ticket, also across server processes.
    ticket_id: Mapped[int] = mapped_column(unique=True)
    # When the ticket was filed: the store judges the case's requests as of this day.
    as_of: Mapped[date]
    opened_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ToolCallRecord(Base):
    """One tool call made under a case: what the model asked, and whether it worked."""

    __tablename__ = "tool_calls"

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.case_id"), index=True)
    tool: Mapped[str] = mapped_column(String(64))
    arguments: Mapped[dict[str, object]] = mapped_column(JSONB)
    # The error text the model read; NULL when the call succeeded.
    error: Mapped[str | None]
    called_at: Mapped[datetime] = mapped_column(server_default=func.now())


class PostgresCaseBook:
    """Cases in the `cases` database, shared by every server process."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def open(self, ticket_id: int, as_of: date) -> tuple[Case, bool]:
        """Insert a case unless the ticket has one, then return the ticket's case.

        `ON CONFLICT DO NOTHING` makes a second process racing on the same ticket wait for the
        first one's insert; it then inserts nothing and reads the case the first one made.
        """
        new = (
            insert(CaseRecord)
            .values(case_id=new_case_id(), ticket_id=ticket_id, as_of=as_of)
            .on_conflict_do_nothing(index_elements=[CaseRecord.ticket_id])
            .returning(CaseRecord.case_id, CaseRecord.as_of)
        )
        with case_store_errors():
            async with self._engine.begin() as conn:
                if (row := (await conn.execute(new)).first()) is not None:
                    return Case(case_id=row.case_id, ticket_id=ticket_id, as_of=row.as_of), True
                existing = (
                    await conn.execute(
                        select(CaseRecord.case_id, CaseRecord.as_of).where(
                            CaseRecord.ticket_id == ticket_id
                        )
                    )
                ).first()
        if existing is None:  # the row that conflicted is gone: nothing deletes cases
            raise RuntimeError(f"ticket {ticket_id} conflicted but has no case")
        return Case(case_id=existing.case_id, ticket_id=ticket_id, as_of=existing.as_of), False

    async def get(self, case_id: str) -> Case | None:
        query = select(CaseRecord.case_id, CaseRecord.ticket_id, CaseRecord.as_of).where(
            CaseRecord.case_id == case_id
        )
        with case_store_errors():
            async with self._engine.connect() as conn:
                row = (await conn.execute(query)).first()
        if row is None:
            return None
        return Case(case_id=row.case_id, ticket_id=row.ticket_id, as_of=row.as_of)

    async def record_call(self, case_id: str, call: ToolCall) -> None:
        """Insert one log row; raises `SQLAlchemyError` if it fails (the caller logs it)."""
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(ToolCallRecord).values(
                    case_id=case_id,
                    tool=call.tool,
                    arguments=dict(call.arguments),
                    error=call.error,
                )
            )

    async def calls(self, case_id: str) -> list[ToolCall]:
        query = (
            select(ToolCallRecord.tool, ToolCallRecord.arguments, ToolCallRecord.error)
            .where(ToolCallRecord.case_id == case_id)
            .order_by(ToolCallRecord.id)
        )
        with case_store_errors():
            async with self._engine.connect() as conn:
                rows = (await conn.execute(query)).all()
        return [ToolCall(tool=r.tool, arguments=r.arguments, error=r.error) for r in rows]


@asynccontextmanager
async def postgres_cases(url: str) -> AsyncGenerator[PostgresCaseBook]:
    """A `PostgresCaseBook` for the server's lifetime; the engine is closed at shutdown."""
    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        yield PostgresCaseBook(engine)
    finally:
        await engine.dispose()


def reason(error: SQLAlchemyError) -> str:
    """The driver's own words when there are some (no SQL, no parameters), else the class."""
    orig = getattr(error, "orig", None)
    return str(orig).strip() if orig is not None else type(error).__name__


CASE_STORE_DOWN = (
    "The case store isn't answering, so nothing was done. Try once more; if it fails "
    "again, stop and report that the case store is down."
)


@contextmanager
def case_store_errors() -> Generator[None]:
    """A database failure during a tool call, as an error the model can read (and log it)."""
    try:
        yield
    except SQLAlchemyError as e:
        logger.warning("case store failed: %s", reason(e))
        raise ToolError(f"{CASE_STORE_DOWN} (case store error: {type(e).__name__})") from e


class CaseStoreError(Exception):
    """The case store can't be used; the message says what to do."""


def safe_url(url: str) -> str:
    """The URL without its password, for messages and logs."""
    return make_url(url).render_as_string(hide_password=True)


def check_case_store(url: str) -> None:
    """Raise `CaseStoreError` unless the database answers and is migrated to this code's head."""
    head = ScriptDirectory(str(MIGRATIONS)).get_current_head()
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            has_versions = conn.scalar(text("SELECT to_regclass('alembic_version') IS NOT NULL"))
            current = (
                conn.scalar(text("SELECT version_num FROM alembic_version"))
                if has_versions
                else None
            )
    except SQLAlchemyError as e:
        raise CaseStoreError(
            f"Can't reach the case store at {safe_url(url)}: {reason(e)} "
            "Start Postgres (`just up`) or set MCP_CASES_DATABASE_URL."
        ) from None
    finally:
        engine.dispose()
    if current != head:
        raise CaseStoreError(
            f"The case store at {safe_url(url)} is at migration {current or 'none'}, but this "
            f"code needs {head}. Run `just migrate`."
        )
