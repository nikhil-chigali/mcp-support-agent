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
)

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
