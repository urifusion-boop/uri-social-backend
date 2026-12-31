"""What Uri earns on a sale paid through the checkout: 2% of the items, at most N2,000, given back with a refund.

And the payment fee a customer pays when the shop chose to add the fees to the price: worked out so that after the
payment company takes its share of everything paid and Uri takes its share of the items, the shop still gets what it
priced. The payment company's own rate is never written here: it comes in as a fee shape the active provider gives
(see base.cost), and an order keeps the shape it was created with, so no later switch of provider moves its total."""
from __future__ import annotations

import math
from typing import Optional

from . import fee_config
from .base import cost

PERCENT = 2
MOST = 200_000          # kobo, per sale — the pre-panel default, used only for orders with no frozen rate


def _cut(snap: Optional[dict], items: int) -> int:
    """Uri's full cut on an item subtotal of `items` kobo, from whatever rate this order froze at creation.

    New orders carry a tiered snapshot (`tiers`); orders from the single-rate era carry `uri_percent`/`uri_most`;
    anything older with no snapshot falls back to the pre-panel default (2%, capped at N2,000). This keeps every
    order on the rate it was created under, whatever the admin changes later."""
    if items <= 0:
        return 0
    if snap and snap.get("tiers"):
        return fee_config.cut(items, snap)
    if snap and snap.get("uri_percent") is not None:
        return min(items * int(snap["uri_percent"]) // 100, int(snap.get("uri_most", MOST)))
    return min(items * PERCENT // 100, MOST)


def uri_fee(order: dict, paid: int) -> int:
    """Worked out from the order each time, so a refund lowers it by itself. The delivery charge carries no fee."""
    items, total = max(0, order["subtotal"] - order["discount_total"]), order["total"]
    kept = min(paid, order["paid_amount"] - order.get("refunded_amount", 0), total)
    if total <= 0 or kept <= 0:
        return 0
    return _cut(order.get("fee_rule"), items) * kept // total


def split_for(order: dict, amount: int) -> int:
    """Uri's cut to take off a payment of `amount` being charged now, in kobo. Delivery carries no fee. Keyed on
    the amount charged, not on what is already paid, because at the start of a payment nothing is paid yet. It
    scales the same way uri_fee does, so what a splitting provider moves here is netted off in the fee ledger."""
    items, total = max(0, order["subtotal"] - order["discount_total"]), order["total"]
    if total <= 0 or amount <= 0:
        return 0
    return _cut(order.get("fee_rule"), items) * min(amount, total) // total


def delivery_split_for(order: dict, amount: int) -> int:
    """Kobo of a payment of `amount` that is the delivery fee, routed to Uri's own account because Uri
    books and pays the rider (through its Chowdeck wallet). Only for orders Uri delivers (priced by
    distance): a shop that delivers itself with its own flat fee keeps that fee, so this is 0 for it.
    Scales with the amount charged, like the commission split, so partial payments carry their share."""
    deliv = order.get("delivery") or {}
    if not deliv.get("by_distance") or deliv.get("method") != "delivery":
        return 0
    fee, total = max(0, order.get("delivery_fee") or 0), order["total"]
    if total <= 0 or amount <= 0 or fee <= 0:
        return 0
    return fee * min(amount, total) // total


def rule(on: bool, uri: bool, provider_fee: Optional[dict] = None, cfg: Optional[dict] = None) -> dict:
    """The fee rule an order keeps for its whole life, so a later change of setting, rate or provider never moves its
    total.

    `on` is whether the customer pays the payment fees on top (the shop's switch); `uri` is whether Uri bills a
    commission at all right now; `cfg` is the live fee config (fee_config.load) whose tier table is frozen here;
    `provider_fee` is the active payment company's own fee shape (Provider.FEE).

    Always returns a dict (even when the customer doesn't pay the fees) so Uri's own frozen tiers travel with the
    order for the commission ledger. When `cfg` is omitted it falls back to the pre-panel single rate."""
    from . import fee_config
    snap = fee_config.snapshot(cfg or fee_config.DEFAULT, uri)
    return {"on": bool(on), **snap, "fee": dict(provider_fee or {})}


def _shape(kept: dict) -> dict:
    """The payment company's fee shape for this order. New orders store it under `fee`; ones from before stored
    Squad's rate directly, so those are read the old way and keep the same total they always had."""
    if kept.get("fee") is not None:
        return kept["fee"]
    return {"bp": kept.get("squad_bp", 0), "most": kept.get("squad_most", 0), "flat": 0, "flat_from": 0}


def payment_fee(items: int, base: int, kept: Optional[dict]) -> int:
    """Kobo added to an order of `items` (after discounts) and `base` (items, delivery and tax) so the shop still gets
    `base`. Rounded up to whole naira."""
    if not kept or not kept.get("on") or base <= 0:
        return 0
    uri = _cut(kept, max(0, items))
    shape = _shape(kept)
    bp = int(shape.get("bp", 0))
    flat = int(shape.get("flat", 0)) if base >= int(shape.get("flat_from", 0)) else 0
    denom = 10_000 - bp or 1
    fee = math.ceil((uri * 10_000 + base * bp + flat * 10_000) / denom)      # close to the answer; the loops settle it
    fee = -(-fee // 100) * 100                                               # up to whole naira
    while fee < uri + cost(base + fee, shape):
        fee += 100
    while fee - 100 >= uri + cost(base + fee - 100, shape) and fee >= 100:   # the cap: no more than is needed
        fee -= 100
    return fee
