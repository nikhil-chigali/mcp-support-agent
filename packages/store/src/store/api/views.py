"""Read queries and the conversion from database rows to response schemas.

Routes stay thin: they validate input, call these, and return the result. The
models declare no relationships, so related rows are loaded with explicit
queries, batched per list (one query for all the items of N orders, not N queries).

Ordering: lists of orders, refunds and tickets in a list or history come newest
first; the parts of one order (items, refunds, returns, replacements) come in the
order they happened.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from store.api import schemas
from store.api.errors import ApiError, ErrorCode
from store.models import (
    Customer,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    Refund,
    Replacement,
    Return,
    Ticket,
    TicketMessage,
    TicketStatus,
)
from store.policy import Eligibility, ItemFacts, Reason

# --- Customers ------------------------------------------------------------------


def get_customer(session: Session, customer_id: int) -> Customer:
    customer = session.get(Customer, customer_id)
    if customer is None:
        raise ApiError(
            ErrorCode.NOT_FOUND, f"No customer with id {customer_id}.", customer_id=customer_id
        )
    return customer


def customer_out(customer: Customer) -> schemas.Customer:
    return schemas.Customer.model_validate(customer, from_attributes=True)


def find_customers_by_email(session: Session, email: str) -> list[Customer]:
    query = select(Customer).where(func.lower(Customer.email) == email.strip().lower())
    return list(session.scalars(query))


def find_customers_by_name(session: Session, name: str) -> list[Customer]:
    """Case-insensitive substring match. LIKE wildcards in the input are matched literally."""
    pattern = "%" + like_escape(name.strip().lower()) + "%"
    query = (
        select(Customer)
        .where(func.lower(Customer.name).like(pattern, escape="\\"))
        .order_by(Customer.name, Customer.id)
    )
    return list(session.scalars(query))


def like_escape(text: str) -> str:
    """So a customer typing "50%" searches for "50%", not for "50" followed by anything."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# --- Orders ---------------------------------------------------------------------


def get_order(session: Session, order_id: int) -> Order:
    order = session.get(Order, order_id)
    if order is None:
        raise ApiError(ErrorCode.NOT_FOUND, f"No order with id {order_id}.", order_id=order_id)
    return order


def list_orders(
    session: Session, customer_id: int, status: OrderStatus | None = None
) -> list[Order]:
    query = select(Order).where(Order.customer_id == customer_id)
    if status is not None:
        query = query.where(Order.status == status)
    return list(session.scalars(query.order_by(Order.placed_at.desc(), Order.id.desc())))


def _items_by_order(
    session: Session, order_ids: Sequence[int]
) -> dict[int, list[tuple[OrderItem, Product]]]:
    rows = session.execute(
        select(OrderItem, Product)
        .join(Product, Product.id == OrderItem.product_id)
        .where(OrderItem.order_id.in_(order_ids))
        .order_by(OrderItem.id)
    )
    grouped: dict[int, list[tuple[OrderItem, Product]]] = defaultdict(list)
    for item, product in rows:
        grouped[item.order_id].append((item, product))
    return grouped


def _order_fields(order: Order, items: list[tuple[OrderItem, Product]]) -> dict[str, Any]:
    return {
        "id": order.id,
        "customer_id": order.customer_id,
        "status": order.status,
        "placed_at": order.placed_at,
        "shipped_at": order.shipped_at,
        "delivered_at": order.delivered_at,
        "expected_by": order.expected_by,
        "cancelled_at": order.cancelled_at,
        "total_cents": sum(item.qty * item.unit_price_cents for item, _ in items),
        "refunded_cents": sum(item.refunded_cents for item, _ in items),
    }


def order_summaries(session: Session, orders: Sequence[Order]) -> list[schemas.OrderSummary]:
    items = _items_by_order(session, [order.id for order in orders])
    return [
        schemas.OrderSummary(
            **_order_fields(order, items[order.id]),
            items=[
                schemas.ItemSummary(
                    order_item_id=item.id, sku=product.sku, name=product.name, qty=item.qty
                )
                for item, product in items[order.id]
            ],
        )
        for order in orders
    ]


def order_detail(session: Session, order: Order) -> schemas.OrderDetail:
    items = _items_by_order(session, [order.id])[order.id]
    in_order = OrderItem.order_id == order.id

    refunds = session.execute(
        select(Refund, OrderItem.order_id)
        .join(OrderItem, OrderItem.id == Refund.order_item_id)
        .where(in_order)
        .order_by(Refund.created_at, Refund.id)
    )
    returns = session.scalars(
        select(Return)
        .join(OrderItem, OrderItem.id == Return.order_item_id)
        .where(in_order)
        .order_by(Return.created_at, Return.id)
    )
    replacements = session.scalars(
        select(Replacement)
        .join(OrderItem, OrderItem.id == Replacement.order_item_id)
        .where(in_order)
        .order_by(Replacement.created_at, Replacement.id)
    )

    return schemas.OrderDetail(
        **_order_fields(order, items),
        items=[
            schemas.OrderItem(
                id=item.id,
                sku=product.sku,
                name=product.name,
                qty=item.qty,
                unit_price_cents=item.unit_price_cents,
                paid_cents=item.qty * item.unit_price_cents,
                refunded_cents=item.refunded_cents,
                remaining_cents=item.qty * item.unit_price_cents - item.refunded_cents,
            )
            for item, product in items
        ],
        refunds=[refund_record(refund, order_id) for refund, order_id in refunds],
        returns=[schemas.ReturnRecord.model_validate(r, from_attributes=True) for r in returns],
        replacements=[
            schemas.ReplacementRecord.model_validate(r, from_attributes=True) for r in replacements
        ],
    )


def refund_record(refund: Refund, order_id: int) -> schemas.RefundRecord:
    return schemas.RefundRecord(
        id=refund.id,
        order_id=order_id,
        order_item_id=refund.order_item_id,
        amount_cents=refund.amount_cents,
        method=refund.method,
        reason=refund.reason,
        rule=refund.rule,
        approved_by=refund.approved_by,
        created_at=refund.created_at,
    )


# --- Customer history -----------------------------------------------------------


def customer_history(session: Session, customer: Customer) -> schemas.CustomerHistory:
    orders = list_orders(session, customer.id)
    refunds = session.execute(
        select(Refund, Order.id)
        .join(OrderItem, OrderItem.id == Refund.order_item_id)
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.customer_id == customer.id)
        .order_by(Refund.created_at.desc(), Refund.id.desc())
    )
    # Tickets carry an email, not a customer id: matching them is part of the agent's job,
    # and this is the one place the store does it, for a customer already identified.
    tickets = session.scalars(
        select(Ticket)
        .where(func.lower(Ticket.customer_email) == customer.email.lower())
        .order_by(Ticket.created_at.desc(), Ticket.id.desc())
    )
    return schemas.CustomerHistory(
        customer=customer_out(customer),
        orders=order_summaries(session, orders),
        refunds=[refund_record(refund, order_id) for refund, order_id in refunds],
        tickets=[schemas.TicketSummary.model_validate(t, from_attributes=True) for t in tickets],
    )


# --- Tickets --------------------------------------------------------------------


def get_ticket(session: Session, ticket_id: int, *, lock: bool = False) -> Ticket:
    """One ticket. With lock=True it is locked (SELECT ... FOR UPDATE) and re-read, so
    two actions on one ticket run one after the other and the second sees the first's
    status."""
    query = select(Ticket).where(Ticket.id == ticket_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    ticket = session.scalars(query).one_or_none()
    if ticket is None:
        raise ApiError(ErrorCode.NOT_FOUND, f"No ticket with id {ticket_id}.", ticket_id=ticket_id)
    return ticket


def list_tickets(session: Session, status: TicketStatus) -> list[Ticket]:
    """The queue: oldest first, so the longest-waiting customer is served first."""
    query = select(Ticket).where(Ticket.status == status)
    return list(session.scalars(query.order_by(Ticket.created_at, Ticket.id)))


def ticket_message_out(message: TicketMessage) -> schemas.TicketMessage:
    return schemas.TicketMessage.model_validate(message, from_attributes=True)


def ticket_detail(session: Session, ticket: Ticket) -> schemas.TicketDetail:
    messages = session.scalars(
        select(TicketMessage)
        .where(TicketMessage.ticket_id == ticket.id)
        .order_by(TicketMessage.created_at, TicketMessage.id)
    )
    escalation = None
    if ticket.escalated_at is not None:
        assert ticket.escalation_reason is not None and ticket.escalation_summary is not None
        escalation = schemas.Escalation(
            reason=ticket.escalation_reason,
            summary=ticket.escalation_summary,
            escalated_at=ticket.escalated_at,
        )
    return schemas.TicketDetail(
        id=ticket.id,
        customer_email=ticket.customer_email,
        subject=ticket.subject,
        body=ticket.body,
        status=ticket.status,
        created_at=ticket.created_at,
        resolved_at=ticket.resolved_at,
        escalation=escalation,
        messages=[ticket_message_out(m) for m in messages],
    )


# --- Eligibility ----------------------------------------------------------------


def resolve_as_of(as_of: date | None, now: datetime) -> date:
    """The date to judge against: the caller's as_of, or today on the store clock.

    A ticket can't be filed after today, so a later as_of is a caller bug, not a
    question the policy should answer.
    """
    today = now.astimezone(UTC).date()
    if as_of is None:
        return today
    if as_of > today:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"as_of {as_of} is after the store's date, {today}.",
            as_of=as_of.isoformat(),
            today=today.isoformat(),
        )
    return as_of


@dataclass(frozen=True)
class LoadedItem:
    item: OrderItem
    order: Order
    facts: ItemFacts


def get_order_for_update(session: Session, order_id: int) -> Order:
    """The order row, locked (SELECT ... FOR UPDATE) until this transaction ends.

    Every write to an order's money takes this lock first, so two refunds on one
    order run one after the other, and the second sees the first's total (R7).
    """
    order = session.scalars(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if order is None:
        raise ApiError(ErrorCode.NOT_FOUND, f"No order with id {order_id}.", order_id=order_id)
    return order


def order_refunded_cents(session: Session, order_id: int) -> int:
    total = session.scalar(
        select(func.coalesce(func.sum(OrderItem.refunded_cents), 0)).where(
            OrderItem.order_id == order_id
        )
    )
    return total or 0


def load_item(session: Session, order_item_id: int, *, lock: bool = False) -> LoadedItem:
    """One line, its order, and the facts the policy needs about them.

    With lock=True the order row is locked *before* the line and the order's total
    are read, so they can't change until this transaction commits.
    """
    order_id = session.scalar(select(OrderItem.order_id).where(OrderItem.id == order_item_id))
    if order_id is None:
        raise ApiError(
            ErrorCode.NOT_FOUND,
            f"No order item with id {order_item_id}.",
            order_item_id=order_item_id,
        )
    order = get_order_for_update(session, order_id) if lock else get_order(session, order_id)
    # populate_existing: after waiting for a lock, re-read the row, not a cached copy.
    item = session.scalars(
        select(OrderItem)
        .where(OrderItem.id == order_item_id)
        .execution_options(populate_existing=True)
    ).one()
    facts = ItemFacts(
        order_status=order.status,
        delivered_at=order.delivered_at,
        expected_by=order.expected_by,
        unit_price_cents=item.unit_price_cents,
        qty=item.qty,
        refunded_cents=item.refunded_cents,
        order_refunded_cents=order_refunded_cents(session, order.id),
        replacement_id=session.scalar(
            select(Replacement.id).where(Replacement.order_item_id == item.id)
        ),
    )
    return LoadedItem(item=item, order=order, facts=facts)


def order_items(session: Session, order_id: int) -> list[OrderItem]:
    """An order's lines, fresh from the database (read after locking the order)."""
    return list(
        session.scalars(
            select(OrderItem)
            .where(OrderItem.order_id == order_id)
            .order_by(OrderItem.id)
            .execution_options(populate_existing=True)
        )
    )


def item_facts(session: Session, order_item_id: int) -> ItemFacts:
    """The facts for a read (eligibility): no lock."""
    return load_item(session, order_item_id).facts


def eligibility_out(
    order_item_id: int, reason: Reason, as_of: date, eligibility: Eligibility
) -> schemas.EligibilityOut:
    return schemas.EligibilityOut(
        order_item_id=order_item_id,
        reason=reason,
        as_of=as_of,
        eligible=eligibility.eligible,
        rule=eligibility.rule,
        remedies=list(eligibility.remedies),
        method=eligibility.method,
        paid_cents=eligibility.paid_cents,
        already_refunded_cents=eligibility.already_refunded_cents,
        restocking_fee_cents=eligibility.restocking_fee_cents,
        max_refund_cents=eligibility.max_refund_cents,
        return_required=eligibility.return_required,
        requires_manager_approval=eligibility.requires_manager_approval,
        explanation=eligibility.explanation,
    )
