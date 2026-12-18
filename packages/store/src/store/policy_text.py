"""The refund policy as customer-facing markdown, built from the rules in policy.py.

Every number (windows, thresholds, the fee) is read from policy.py when the text
is rendered, never typed here, so the text the agent quotes can't drift from the
rules the store enforces. Served by GET /v1/policy/refunds; the MCP server
publishes it as policy://refunds.
"""

from store import policy


def render_refund_policy() -> str:
    # Read through the module, not `from store.policy import ...`: the names are
    # looked up on each call, so the text always matches the current rules.
    window = policy.REFUND_WINDOW_DAYS
    credit_window = policy.STORE_CREDIT_WINDOW_DAYS
    grace = policy.NOT_DELIVERED_GRACE_DAYS
    fee = policy.RESTOCKING_FEE_PERCENT
    return_threshold = policy.usd(policy.RETURN_THRESHOLD_CENTS)
    approval_threshold = policy.usd(policy.APPROVAL_THRESHOLD_CENTS)

    return f"""# Hearth & Kettle refund policy

Days are calendar days in UTC, counted from the delivery date, which is day 0. \
Requests are judged as of the day the ticket was filed.

- **Damaged** means the item arrived broken: chipped, cracked, dented, or in a crushed box.
- **Defective** means it fails in normal use: it stopped heating, or a handle came off.

## R1 · Not shipped yet

Cancel the order for a full refund of every item.

## R2 · Damaged or defective, within {window} days

A full refund or a replacement. Items costing {return_threshold} or more each must be \
returned; cheaper items stay with you.

## R3 · Change of mind, within {window} days

A refund minus a {fee}% restocking fee, rounded down in your favor. The item must be returned.

## R4 · Never arrived

A full refund once the order is {grace} days past its expected delivery date, or at once \
if the carrier marks it lost.

## R5 · Defective, {window + 1} to {credit_window} days

Store credit for the full price. No return needed.

## R6 · Anything else

Not eligible. We'll explain which rule didn't apply and why.

## R7 · Large refunds need a manager

A refund that takes an order's total refunded over {approval_threshold} needs a \
manager's approval first.

## R8 · Never more than you paid

Refunds on an item never add up to more than what was paid for it.

## R9 · One remedy per item

An item that was replaced can't also be refunded or replaced again, and an item that was \
partly refunded can't be replaced.
"""
