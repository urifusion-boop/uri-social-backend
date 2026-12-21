"""What Uri earns on a sale paid through the checkout: 2% of the items, at most N2,000, given back with a refund."""
from __future__ import annotations

PERCENT = 2
MOST = 200_000          # kobo, per sale


def uri_fee(order: dict, paid: int) -> int:
    """Worked out from the order each time, so a refund lowers it by itself. The delivery charge carries no fee."""
    items, total = max(0, order["subtotal"] - order["discount_total"]), order["total"]
    kept = min(paid, order["paid_amount"] - order.get("refunded_amount", 0), total)
    if total <= 0 or kept <= 0:
        return 0
    full = min(items * PERCENT // 100, MOST)
    return full * kept // total
