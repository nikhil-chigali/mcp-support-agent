"""The ticket queue and the agent's three actions on a ticket: reply, escalate, resolve.

Which action is allowed in which status is the table in the Store design tab (§1,
Ticket lifecycle, decided Dec 8), written out as TRANSITIONS below. The writes take
the same steps as the money writes:

1. input (and, for a message, the Idempotency-Key: claim it or replay);
2. lock the ticket row, so two actions on one ticket run one after the other;
3. check the action against the ticket's status: go ahead, repeat (no write), or 409;
4. write, audit, commit.
"""

from enum import StrEnum

from fastapi import APIRouter
from fastapi.responses import Response

from store.api import views
from store.api.deps import ApiKeyName, DbSession
from store.api.errors import ApiError, ErrorCode, error_responses
from store.api.schemas import (
    EscalateRequest,
    MessageCreate,
    TicketDetail,
    TicketList,
    TicketMessage,
    TicketSummary,
)
from store.api.writes import IdempotentWriteContext, WriteContext
from store.models import MessageAuthor, Ticket, TicketStatus
from store.models import TicketMessage as MessageRow

router = APIRouter(prefix="/tickets", tags=["tickets"])


class Action(StrEnum):
    MESSAGE = "message"
    ESCALATE = "escalate"
    RESOLVE = "resolve"


OPEN, WAITING = TicketStatus.OPEN, TicketStatus.WAITING
RESOLVED, ESCALATED = TicketStatus.RESOLVED, TicketStatus.ESCALATED
ENDINGS = {RESOLVED, ESCALATED}

# (status, action) -> the status after it. A pair that isn't listed is a 409.
# An ending that leads to itself is a repeat: it returns the ticket and writes nothing.
TRANSITIONS: dict[tuple[TicketStatus, Action], TicketStatus] = {
    (OPEN, Action.MESSAGE): WAITING,
    (WAITING, Action.MESSAGE): WAITING,
    (OPEN, Action.ESCALATE): ESCALATED,
    (WAITING, Action.ESCALATE): ESCALATED,
    (ESCALATED, Action.ESCALATE): ESCALATED,
    (WAITING, Action.RESOLVE): RESOLVED,
    (RESOLVED, Action.RESOLVE): RESOLVED,
}


def next_status(ticket: Ticket, action: Action) -> TicketStatus:
    """The ticket's status after `action`, or a 409 saying why it isn't allowed."""
    after = TRANSITIONS.get((ticket.status, action))
    if after is not None:
        return after
    if ticket.status is OPEN and action is Action.RESOLVE:
        message = "Reply to the customer before resolving: a ticket is resolved only from waiting."
    elif ticket.status in ENDINGS:
        message = f"The ticket is {ticket.status}, which is final: it can't take a {action}."
    else:  # unreachable while TRANSITIONS covers open and waiting; kept for a new status
        message = f"A {ticket.status} ticket can't take a {action}."
    raise ApiError(
        ErrorCode.INVALID_TICKET_STATE,
        message,
        ticket_id=ticket.id,
        status=ticket.status.value,
        action=action.value,
    )


def is_repeat(ticket: Ticket, after: TicketStatus) -> bool:
    return ticket.status in ENDINGS and after is ticket.status


# --- Reads ----------------------------------------------------------------------


@router.get("")
def list_tickets(
    caller: ApiKeyName, session: DbSession, status: TicketStatus = TicketStatus.OPEN
) -> TicketList:
    """The ticket queue, oldest first."""
    tickets = views.list_tickets(session, status)
    return TicketList(
        tickets=[TicketSummary.model_validate(t, from_attributes=True) for t in tickets]
    )


@router.get("/{ticket_id}", responses=error_responses(ErrorCode.NOT_FOUND))
def get_ticket(caller: ApiKeyName, session: DbSession, ticket_id: int) -> TicketDetail:
    """One ticket with all its messages, oldest first, and its escalation if it has one."""
    return views.ticket_detail(session, views.get_ticket(session, ticket_id))


# --- Writes ---------------------------------------------------------------------


@router.post(
    "/{ticket_id}/messages",
    status_code=201,
    response_model=TicketMessage,
    responses=error_responses(
        ErrorCode.NOT_FOUND, ErrorCode.IDEMPOTENCY_CONFLICT, ErrorCode.INVALID_TICKET_STATE
    ),
)
def post_message(write: IdempotentWriteContext, ticket_id: int, body: MessageCreate) -> Response:
    """Post a reply to the customer, as author ``agent``. Sets the ticket to ``waiting``.

    Allowed on an ``open`` or ``waiting`` ticket; a ``resolved`` or ``escalated`` one
    is final (409). A repeat with the same Idempotency-Key replays the first response,
    whatever the ticket's status is now.
    """
    # 1. Input and key: claim the Idempotency-Key, or replay the first response.
    if replay := write.claim(body):
        return replay

    # 2. Lock the ticket row.
    ticket = views.get_ticket(write.session, ticket_id, lock=True)

    # 3. Check the action against the ticket's status.
    after = next_status(ticket, Action.MESSAGE)

    # 4. Write the message and the new status, audit, commit.
    message = MessageRow(
        ticket_id=ticket.id, author=MessageAuthor.AGENT, body=body.body, created_at=write.now
    )
    ticket.status = after
    write.session.add(message)
    write.session.flush()
    write.audit("ticket.message", message, body)
    return write.finish(views.ticket_message_out(message))


# Escalate and resolve set a state, so repeating them is harmless: no Idempotency-Key.
@router.post(
    "/{ticket_id}/escalate",
    response_model=TicketDetail,
    responses=error_responses(ErrorCode.NOT_FOUND, ErrorCode.INVALID_TICKET_STATE),
)
def escalate_ticket(write: WriteContext, ticket_id: int, body: EscalateRequest) -> Response:
    """Hand the ticket to a human with a reason and a summary, kept on the ticket.

    Allowed on an ``open`` or ``waiting`` ticket. Repeating it with the same reason and
    summary returns the ticket and writes nothing; a different one is a 409.
    """
    # 1. Input: the body is validated by FastAPI.
    # 2. Lock the ticket row.
    ticket = views.get_ticket(write.session, ticket_id, lock=True)

    # 3. Check the action against the ticket's status.
    after = next_status(ticket, Action.ESCALATE)
    if is_repeat(ticket, after):
        if (ticket.escalation_reason, ticket.escalation_summary) != (body.reason, body.summary):
            raise ApiError(
                ErrorCode.INVALID_TICKET_STATE,
                "The ticket is already escalated with a different reason or summary.",
                ticket_id=ticket.id,
                status=ticket.status.value,
                action=Action.ESCALATE.value,
            )
        return write.finish(views.ticket_detail(write.session, ticket))

    # 4. Write the escalation, audit, commit.
    ticket.status = after
    ticket.escalation_reason = body.reason
    ticket.escalation_summary = body.summary
    ticket.escalated_at = write.now
    write.audit("ticket.escalate", ticket, body)
    return write.finish(views.ticket_detail(write.session, ticket))


@router.post(
    "/{ticket_id}/resolve",
    response_model=TicketDetail,
    responses=error_responses(ErrorCode.NOT_FOUND, ErrorCode.INVALID_TICKET_STATE),
)
def resolve_ticket(write: WriteContext, ticket_id: int) -> Response:
    """Mark the ticket resolved, with ``resolved_at`` from the store clock.

    Only from ``waiting``: reply to the customer first. Repeating it on a resolved
    ticket returns the ticket and writes nothing.
    """
    # 1. Input: none.
    # 2. Lock the ticket row.
    ticket = views.get_ticket(write.session, ticket_id, lock=True)

    # 3. Check the action against the ticket's status.
    after = next_status(ticket, Action.RESOLVE)
    if is_repeat(ticket, after):
        return write.finish(views.ticket_detail(write.session, ticket))

    # 4. Write the new status, audit, commit.
    ticket.status = after
    ticket.resolved_at = write.now
    write.audit("ticket.resolve", ticket, None)
    return write.finish(views.ticket_detail(write.session, ticket))
