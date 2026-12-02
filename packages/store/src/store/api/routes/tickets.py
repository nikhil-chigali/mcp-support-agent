from fastapi import APIRouter

from store.api.deps import ApiKeyName, CaseId, IdempotencyKey
from store.api.errors import ErrorCode, error_responses
from store.api.schemas import (
    EscalateRequest,
    MessageCreate,
    TicketDetail,
    TicketList,
    TicketMessage,
)
from store.models import TicketStatus

router = APIRouter(prefix="/tickets", tags=["tickets"])

NOT_FOUND = error_responses(ErrorCode.NOT_FOUND)


@router.get("")
def list_tickets(caller: ApiKeyName, status: TicketStatus = TicketStatus.OPEN) -> TicketList:
    """The ticket queue, oldest first."""
    raise NotImplementedError


@router.get("/{ticket_id}", responses=NOT_FOUND)
def get_ticket(caller: ApiKeyName, ticket_id: int) -> TicketDetail:
    """One ticket with all its messages, oldest first."""
    raise NotImplementedError


@router.post(
    "/{ticket_id}/messages",
    status_code=201,
    responses=error_responses(ErrorCode.NOT_FOUND, ErrorCode.IDEMPOTENCY_CONFLICT),
)
def post_message(
    caller: ApiKeyName,
    case_id: CaseId,
    idempotency_key: IdempotencyKey,
    ticket_id: int,
    body: MessageCreate,
) -> TicketMessage:
    """Post a reply to the customer, as author ``agent``. Sets the ticket to ``waiting``."""
    raise NotImplementedError


# Escalate and resolve set a state, so repeating them is harmless: no Idempotency-Key.
@router.post("/{ticket_id}/escalate", responses=NOT_FOUND)
def escalate_ticket(
    caller: ApiKeyName, case_id: CaseId, ticket_id: int, body: EscalateRequest
) -> TicketDetail:
    """Hand the ticket to a human with a reason and a summary."""
    raise NotImplementedError


@router.post("/{ticket_id}/resolve", responses=NOT_FOUND)
def resolve_ticket(caller: ApiKeyName, case_id: CaseId, ticket_id: int) -> TicketDetail:
    """Mark the ticket resolved."""
    raise NotImplementedError
