"""Ops: the liveness check, and the reset the eval harness calls before each run."""

from fastapi import APIRouter, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from store.api.deps import AdminKeyName, DbSession, Now
from store.api.errors import ApiError, ErrorCode
from store.api.schemas import Health, ResetOut, ResetRequest, ResetTicket
from store.models import Customer, Order, Ticket, TicketMessage
from store.seed import build_world
from store.seed import reset as reset_world

# /health sits outside /v1 and needs no key, so load balancers and `docker compose`
# health checks can call it.
health_router = APIRouter(tags=["ops"])

router = APIRouter(prefix="/admin", tags=["ops"])


@health_router.get("/health")
def health() -> Health:
    """Liveness: the process is up and serving. No key, and no database call, so it
    answers even while Postgres is down (it says nothing about readiness)."""
    return Health()


@router.post("/reset")
def reset(
    caller: AdminKeyName, session: DbSession, now: Now, body: ResetRequest, request: Request
) -> ResetOut:
    """Wipe the store, reload the seed world, and insert this run's tickets.

    Used by the eval harness before each run. Admin key only; a normal key gets
    401 unauthorized. One transaction: if anything fails, the previous data stays.
    Never touches the schema (TRUNCATE ... RESTART IDENTITY CASCADE, then inserts),
    so scenario order ids are the same after every reset.

    Also sets this run's faults: the body's `faults`, or none when it is left out,
    so a fault run never carries over into the next one.
    """
    # Checked before anything is wiped: a ticket filed after the store's now would
    # make the agent's as_of (the ticket's created_at) a 400 later on.
    for index, ticket in enumerate(body.tickets):
        if ticket.created_at > now:
            raise ApiError(
                ErrorCode.VALIDATION_ERROR,
                f"Ticket {index} is filed after the store clock's now, {now.isoformat()}.",
                ticket=index,
                created_at=ticket.created_at.isoformat(),
                now=now.isoformat(),
            )

    reset_world(session, build_world())
    for ticket in body.tickets:
        insert_ticket(session, ticket)
    out = ResetOut(
        customers=count(session, Customer),
        orders=count(session, Order),
        tickets=count(session, Ticket),
        now=now,
        faults=body.faults,
    )
    session.commit()
    # Only after the commit: a failed reset leaves the previous data and its faults.
    request.app.state.faults.configure(body.faults)
    return out


def insert_ticket(session: Session, spec: ResetTicket) -> None:
    ticket = Ticket(
        customer_email=spec.customer_email,
        subject=spec.subject,
        body=spec.body,
        status=spec.status,
        created_at=spec.created_at,
    )
    session.add(ticket)
    session.flush()
    session.add_all(
        TicketMessage(ticket_id=ticket.id, author=m.author, body=m.body, created_at=m.created_at)
        for m in spec.messages
    )


def count(session: Session, model) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0
