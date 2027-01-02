"""What Uri earns on a sale paid through the checkout: its tiered cut of the items (set in the admin fee panel), at
most the tier's cap, given back with a refund.

And the payment fee a customer pays when the shop chose to add the fees to the price: a clean percentage of the
ITEMS alone — Uri's own cut plus the payment company's headline rate, both on the item subtotal, never on the
delivery charge or tax. The payment company's own rate is never written here: it comes in as a fee shape the active
provider gives (Provider.FEE, or an admin override), and an order keeps the shape it was created with, so no later
switch of provider moves its total. The company's flat add-on and its cut on the delivery it settles are carried by
Uri, not shown to the customer."""
from __future__ import annotations

from typing import Optional

from . import fee_config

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
    """Kobo added to the price when the shop passes the fees on to the customer — worked out on the ITEM subtotal
    alone (`items`, after discounts), never on the delivery charge or tax. It is Uri's own cut plus the payment
    company's headline percentage, both on the items, so the line reads as a clean percentage of the goods: a
    N27,000 order with Uri at 0.5% and the company at 1.5% carries a N540 fee whatever the delivery costs.

    The company's flat add-on, and its percentage on the delivery it actually settles, are carried by Uri and are
    not added to what the customer sees. Rounded up to whole naira. (`base` — items + delivery + tax — stays in the
    signature for the caller's total; it is deliberately not part of the fee.)"""
    items = max(0, items)
    if not kept or not kept.get("on") or items <= 0:
        return 0
    shape = _shape(kept)
    bp, most = int(shape.get("bp", 0)), int(shape.get("most", 0))
    company = items * bp // 10_000
    if most:
        company = min(company, most)                                         # the payment company's own cap
    fee = _cut(kept, items) + company
    return -(-fee // 100) * 100                                              # up to whole naira
