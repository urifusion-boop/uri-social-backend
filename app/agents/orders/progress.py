"""Where an order has got to, in the customer's own words: the same steps on their page, in the team's
buttons and in what Jane says. A step is never shown as done before it happened."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from .models import (
    CANCELLED, DELIVERY_FAILED, EDITABLE, EXPIRED, FULFILLED, ON_THE_WAY, PACKED, PAID, PARTIALLY_FULFILLED,
    PARTIALLY_REFUNDED, PROCESSING, QUEUED, REFUNDED, RETURNED,
)

GOODS = ("physical", "made_to_order")
SETTLED = (PAID, REFUNDED, PARTIALLY_REFUNDED)
_LABELS = {
    "delivery": {PACKED: "Packed", ON_THE_WAY: "On the way", FULFILLED: "Delivered"},
    "pickup": {PACKED: "Ready to pick up", FULFILLED: "Picked up"},
    "service": {FULFILLED: "Done"},
}


def way(order: dict) -> str:
    """How the customer gets it: "delivery", "pickup", or "service" when nothing changes hands."""
    if not any(line.get("item_type") in GOODS for line in order["lines"]):
        return "service"
    return "pickup" if (order.get("delivery") or {}).get("method") == "pickup" else "delivery"


def stage(order: dict) -> str:
    """How far what is still to be delivered has got. An order is only as far as its slowest item."""
    left = [x["fulfilment_status"] for x in order["lines"] if x["fulfilment_status"] not in (FULFILLED, RETURNED)]
    if not left:
        return FULFILLED
    if DELIVERY_FAILED in left:
        return DELIVERY_FAILED
    if all(s == ON_THE_WAY for s in left):
        return ON_THE_WAY
    if all(s in (PACKED, ON_THE_WAY) for s in left):
        return PACKED
    return PROCESSING if any(s in (PROCESSING, PACKED, ON_THE_WAY) for s in left) else QUEUED


def _at(order: dict, status: str) -> Optional[datetime]:
    return (order.get("steps") or {}).get(status)


def steps(order: dict, paid_at: Optional[datetime] = None, rider_at: Optional[datetime] = None) -> list[dict]:
    """[{key, label, done, now, at}] in order. `now` is what is happening at this moment. `rider_at`: when a rider was
    booked for a delivery (none, or cancelled or failed: no such step), shown between packed and on the way."""
    kind, status = way(order), stage(order)
    order_of = [PACKED, ON_THE_WAY, FULFILLED]
    reached = {PACKED: 0, ON_THE_WAY: 1, DELIVERY_FAILED: 1, FULFILLED: 2}.get(status, -1)      # a failed delivery had left the shop
    placed = order["status"] not in EDITABLE
    out: list[dict[str, Any]] = [
        {"key": "placed", "label": "Order placed", "done": placed, "at": order.get("confirmed_at") or order.get("created_at")},
        {"key": "paid", "label": "Payment confirmed", "done": order["payment_status"] in SETTLED, "at": paid_at},
    ]
    for key in order_of:
        if key == ON_THE_WAY and kind == "delivery" and rider_at:
            out.append({"key": "rider", "label": "Rider booked", "done": True, "at": rider_at})
        if key in _LABELS[kind]:
            done = order_of.index(key) <= reached
            out.append({"key": key, "label": _LABELS[kind][key], "done": done, "at": _at(order, key) if done else None})
    closed = order["status"] in (CANCELLED, EXPIRED)
    waiting = next((s for s in out if not s["done"]), None)
    for s in out:
        s["now"] = not closed and (s is waiting)
        s["at"] = s["at"] if s["done"] else None
    if status == PROCESSING and waiting and waiting["key"] == PACKED:
        waiting["label"] = "Being packed"
    return out


def next_step(order: dict) -> str:
    """What the team does next, "" when there is nothing left to do."""
    status, kind = stage(order), way(order)
    if status == FULFILLED:
        return ""
    if kind == "service":
        return FULFILLED
    if status == ON_THE_WAY or (status == PACKED and kind == "pickup"):
        return FULFILLED
    return ON_THE_WAY if status in (PACKED, DELIVERY_FAILED) and kind == "delivery" else PACKED


def in_words(order: dict) -> str:
    """One sentence for Jane to pass on."""
    kind, status = way(order), stage(order)
    paid = "paid" if order["payment_status"] in SETTLED else "not fully paid yet"
    text = {
        PROCESSING: "it is being prepared", PACKED: "it is packed and ready to pick up" if kind == "pickup" else "it is packed and waiting to go out",
        ON_THE_WAY: "it is on the way to them", FULFILLED: {"delivery": "it was delivered", "pickup": "it was picked up", "service": "it is done"}[kind],
        DELIVERY_FAILED: "the delivery did not go through and the team is sorting it out",
    }.get(status, "the team has it and has not packed it yet" if kind != "service" else "it is booked")
    part = " (part of the order was already delivered; this is about the rest)" if order["fulfilment_status"] == PARTIALLY_FULFILLED else ""
    return f"{paid}, and {text}{part}"
