"""What Uri earns on a sale paid through the checkout: 2% of the items, at most N2,000, given back with a refund.

And the payment fee a customer pays when the shop chose to add the fees to the price: worked out so that after Squad
takes its share of everything paid and Uri takes its share of the items, the shop still gets what it priced."""
from __future__ import annotations

import math
from typing import Optional

PERCENT = 2
MOST = 200_000          # kobo, per sale
SQUAD_BASIS_POINTS = 120        # Squad's local rate, 1.2% of what is paid (squadco.com/pricing)
SQUAD_MOST = 150_000            # kobo: Squad caps its fee at N1,500


def uri_fee(order: dict, paid: int) -> int:
    """Worked out from the order each time, so a refund lowers it by itself. The delivery charge carries no fee."""
    items, total = max(0, order["subtotal"] - order["discount_total"]), order["total"]
    kept = min(paid, order["paid_amount"] - order.get("refunded_amount", 0), total)
    if total <= 0 or kept <= 0:
        return 0
    full = min(items * PERCENT // 100, MOST)
    return full * kept // total


def rule(on: bool, uri: bool) -> Optional[dict]:
    """The fee rule an order keeps for its whole life, so a later change of setting or rate never moves its total."""
    if not on:
        return None
    return {"on": True, "uri_percent": PERCENT if uri else 0, "uri_most": MOST, "squad_bp": SQUAD_BASIS_POINTS, "squad_most": SQUAD_MOST}


def payment_fee(items: int, base: int, kept: Optional[dict]) -> int:
    """Kobo added to an order of `items` (after discounts) and `base` (items, delivery and tax) so the shop still gets
    `base`. Rounded up to whole naira."""
    if not kept or not kept.get("on") or base <= 0:
        return 0
    uri = min(max(0, items) * kept["uri_percent"] // 100, kept["uri_most"])
    bp, most = kept["squad_bp"], kept["squad_most"]

    def squad(total: int) -> int:
        return min(math.ceil(total * bp / 10_000), most)

    fee = math.ceil((uri * 10_000 + base * bp) / (10_000 - bp))
    fee = -(-fee // 100) * 100
    while fee < uri + squad(base + fee):
        fee += 100
    while fee - 100 >= uri + squad(base + fee - 100) and fee >= 100:   # the cap: no more than is needed
        fee -= 100
    return fee
