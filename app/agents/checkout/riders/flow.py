"""Pricing a rider while the customer checks out, sending one, and following it to the door.

One order has one rider at a time (`order["rider"]`). Every booking goes out under our own reference, saved
before we ask, so when no answer comes back we look that reference up instead of booking a second rider."""
from __future__ import annotations

import asyncio
import re
import secrets
from datetime import timedelta
from typing import Any, Optional

from pymongo import ReturnDocument

from app.agents.catalog.models import utcnow
from app.agents.orders import progress, service as orders
from app.agents.orders.models import DELIVERY_FAILED, FULFILLED, ON_THE_WAY, OPEN, ORDERS, PACKED, PAID, OrderError

from . import shop
from .base import (BOOKING, CANCELLED, DELIVERED, FAILED, FINDING, LIVE, OUT, PRICE, RANK, STOPPED, UNSURE, NoAnswer, NotCovered, NotFound,
                   Place, RiderError, Trip)

COURIER = "courier"                               # delivery.method when the customer chose a rider
HELD = timedelta(minutes=20)                      # how long a price shown to the customer is used without asking again
MOST_QUOTES = 30                                  # addresses one order may be priced for
LOOK_AGAIN = timedelta(seconds=10)
EVERY = timedelta(minutes=1)
SURE_BY = timedelta(minutes=2)                    # a booking the company still can't find by then was never made
SLOW = timedelta(minutes=15)
GIVE_UP = timedelta(days=2)
_OURS = re.compile(r"^ORD-\d+-R\d+-[a-z0-9]{6}$")


class NoRider(OrderError):
    pass


def chosen(order: dict) -> bool:
    return (order.get("delivery") or {}).get("method") == COURIER


def live(order: dict) -> bool:
    return (order.get("rider") or {}).get("state") in LIVE


# ── the price, while the customer checks out ─────────────────────────────────

def _fresh(held: Optional[dict], address: str) -> bool:
    return bool(held) and held["address"] == address and held["at"].replace(tzinfo=None) > (utcnow() - HELD).replace(tzinfo=None)


async def price(db, order: dict, address: str) -> dict:
    """{name, fee, address, at} for the order. Raises NoRider in the customer's words."""
    held = order.get("courier")
    if _fresh(held, address):
        return held
    on = await shop.ready(db, order["business_id"])
    if not on:
        raise NoRider("Rider delivery isn't available right now. Choose another way.", 409, "no_rider")
    if order.get("courier_tries", 0) >= MOST_QUOTES:
        raise NoRider("Too many addresses tried. Ask in the chat about delivery.", 429, "no_rider")
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$inc": {"courier_tries": 1}})
    company, start = on
    try:
        quote = await company.quote(start.address, address)
    except NotCovered:
        raise NoRider("No rider covers this address yet. Check it has the area and city, or choose another way.", 422, "not_covered")
    except (RiderError, NoAnswer) as e:
        print(f"[Riders] no price for {order['order_number']}: {e}", flush=True)
        raise NoRider("We couldn't get a delivery price just now. Try again, or choose another way.", 502, "no_price")
    return {"name": company.name, "fee": quote.fee, "address": address, "at": utcnow()}


# ── sending one ──────────────────────────────────────────────────────────────

def can_send(order: dict) -> bool:
    """Paid, chosen by the customer, and not already out or done."""
    return (order["status"] in OPEN and chosen(order) and order["payment_status"] == PAID and not live(order)
            and progress.stage(order) not in (ON_THE_WAY, FULFILLED))


async def _set(db, order_id: str, reference: str, changes: dict, only: Optional[tuple] = None) -> Optional[dict]:
    """Changes this rider and no later one."""
    return await db[ORDERS].find_one_and_update(
        {"_id": order_id, "rider.reference": reference, **({"rider.state": {"$in": list(only)}} if only else {})},
        {"$set": {**{f"rider.{k}": v for k, v in changes.items()}, "updated_at": utcnow()}}, return_document=ReturnDocument.AFTER)


async def _ended(db, order: dict, state: str, problem: str = "", **more: Any) -> dict:
    done = await _set(db, order["_id"], order["rider"]["reference"], {"state": state, "problem": problem, "next_check_at": None, **more})
    return done or await orders.get_order(db, order["business_id"], order["_id"])


async def send(db, business_id: str, order_id: str, actor: str, up_to: Any = None) -> dict:
    """Packed, send the rider. up_to: the most the shop agreed to pay, in kobo, after being shown a higher price.
    What went wrong is on the order's `rider`, and the customer hears nothing until a rider is really booked."""
    order = await orders.get_order(db, business_id, order_id)
    if live(order):
        return order                                            # a second tap
    if (order.get("cancel_request") or {}).get("status") == "asked":
        raise NoRider("The customer asked to cancel. Answer that first.", 409, "cancel_asked")
    if not can_send(order):
        raise NoRider("This order has to be paid and waiting to go out before a rider can be sent.", 409, "not_ready")
    on = await shop.collects_from(db, business_id)
    if not on:
        raise NoRider("Add where the rider collects from in Business details first.", 409, "no_shop")
    company, start = on
    place, now, before = order["delivery"], utcnow(), order.get("rider") or {}
    n = before.get("n", 0) + 1
    spent = before.get("spent") or bool((before.get("times") or {}).get(OUT))      # a rider already used up what the customer paid
    rider = {"n": n, "reference": f"{order['order_number']}-R{n}-{secrets.token_hex(3)}", "state": BOOKING, "company": company.name, "test": company.test,
             "paid": 0 if spent else order["fees_total"], "spent": spent, "fee": 0, "name": "", "phone": "", "track": "", "code": "", "problem": "", "by": actor,
             "at": now, "checked_at": now, "next_check_at": now + EVERY}
    # One tap wins, whoever else is looking at the order.
    won = await db[ORDERS].find_one_and_update(
        {"_id": order_id, "status": {"$in": list(OPEN)}, "rider.reference": before.get("reference"), "rider.state": {"$nin": list(LIVE)}},
        {"$set": {"rider": rider, "updated_at": now}}, return_document=ReturnDocument.AFTER)
    if not won:
        return await orders.get_order(db, business_id, order_id)
    order, end = won, Place(place.get("recipient") or "Customer", shop.ng_phone(place.get("phone", "")), place.get("address", ""))
    try:
        quote = await company.quote(start.address, end.address)
    except NotCovered:
        return await _ended(db, order, FAILED, f"{company.name} doesn't cover this address right now. Use your own rider, or message the customer.")
    except (RiderError, NoAnswer) as e:
        print(f"[Riders] {rider['reference']} not priced: {e}", flush=True)
        return await _ended(db, order, FAILED, f"{company.name} didn't answer. Nothing was booked, so try again.")
    if company.test and "price up" in end.address.lower():
        quote.fee += 60_000
    agreed = up_to if isinstance(up_to, int) and not isinstance(up_to, bool) else 0
    if quote.fee > max(rider["paid"], agreed):
        return await _ended(db, order, PRICE, fee=quote.fee)
    code = str(1000 + secrets.randbelow(9000))
    await _set(db, order_id, rider["reference"], {"fee": quote.fee, "code": code, "practice_cancels": "rider cancels" in end.address.lower()})
    try:
        trip = await company.book(quote, start, end, rider["reference"], place.get("instructions", ""), code)
    except RiderError as e:
        return await _ended(db, order, FAILED, str(e), code="")
    except NoAnswer as e:
        print(f"[Riders] {rider['reference']} unsure: {e}", flush=True)
        return await _set(db, order_id, rider["reference"], {"state": UNSURE}, (BOOKING,)) or await orders.get_order(db, business_id, order_id)
    return await _follow(db, order, trip, code=trip.code)


async def stop(db, order: dict, reason: str) -> dict:
    """Calls the rider off. Raises when it can't be done or we can't tell, so nothing else is undone on a guess."""
    if not live(order):
        return order
    rider, company = order["rider"], await shop.company()
    if rider["state"] == OUT:
        raise NoRider("The rider already has this order, so the delivery can't be cancelled.", 409, "rider_has_it")
    if rider["state"] in (BOOKING, UNSURE):
        raise NoRider("The rider is still being booked. Try again in a minute.", 409, "booking")
    if company is None:
        raise NoRider("The rider can't be reached from here.", 409, "no_rider")
    try:
        await company.stop(rider, reason)
    except RiderError as e:
        raise NoRider(f"{e} Check where it is before you cancel the order.", 409, "rider_has_it")
    except NoAnswer as e:
        print(f"[Riders] {rider['reference']} not stopped: {e}", flush=True)
        raise NoRider(f"{rider['company']} didn't answer. The rider may still come, so try again.", 502, "no_answer")
    return await _ended(db, order, STOPPED)


# ── following it ─────────────────────────────────────────────────────────────

async def _tell(db, order: dict, title: str, text: str) -> None:
    from app.agents.checkout.service import _tell_team
    await _tell_team(db, order, f"{title}, {order['order_number']}", text)


async def _step(db, order: dict, status: str, note: str = "") -> bool:
    """The order moves with the rider. The team may have moved it by hand already, and that stands."""
    try:
        await orders.move_on(db, order["business_id"], order["_id"], status, f"rider:{order['rider']['reference']}", note)
        return True
    except OrderError as e:
        print(f"[Riders] {order['order_number']} not moved to {status}: {e.detail}", flush=True)
        return e.reason in ("moved_on", "done")


async def _follow(db, order: dict, trip: Trip, **more: Any) -> dict:
    """Takes in what the company says. The order moves first and the rider's own state is saved after, so a
    crash in between is simply done again at the next look."""
    rider = order["rider"]
    was, state = rider["state"], trip.state
    said = {k: v for k, v in (("name", trip.name), ("phone", trip.phone), ("track", trip.track)) if v}
    if state == CANCELLED:
        had = was == OUT
        if had:
            await _step(db, order, DELIVERY_FAILED)
        done = await _ended(db, order, CANCELLED, "The delivery was cancelled after the rider collected it. Find out where the parcel is before sending another."
                            if had else "The rider cancelled and nobody is on the way. The customer hasn't been told, so send another one.", code="", **said)
        await _tell(db, order, "Delivery cancelled" if had else "Rider cancelled", done["rider"]["problem"])
        return done
    if state not in RANK or RANK[state] <= RANK.get(was, -1):     # nothing new, or an answer older than what we know
        return (await _set(db, order["_id"], rider["reference"], {**said, **more}) if said or more else None) or order
    now = utcnow()
    if was in (BOOKING, UNSURE):
        await _step(db, order, PACKED)
    order = await _set(db, order["_id"], rider["reference"], {**said, **more}) or order
    if state == OUT:
        who = ", ".join(x for x in (order["rider"]["name"], order["rider"]["phone"]) if x)
        await _step(db, order, ON_THE_WAY, f"Rider: {who}" if who else "")
    if state == DELIVERED and not await _step(db, order, FULFILLED):
        await _tell(db, order, "Delivered", "The rider delivered it, but the order couldn't be closed. Check it.")
    return await _set(db, order["_id"], rider["reference"], {
        "state": state, "problem": "", f"times.{state}": now, "next_check_at": None if state == DELIVERED else now + EVERY}) or order


async def check(db, order: dict) -> dict:
    """Asks the company once, one worker at a time."""
    rider, now = order.get("rider") or {}, utcnow()
    if rider.get("state") not in LIVE:
        return order
    mine = await db[ORDERS].find_one_and_update(
        {"_id": order["_id"], "rider.reference": rider["reference"], "rider.state": {"$in": list(LIVE)}, "rider.checked_at": {"$lte": now - LOOK_AGAIN}},
        {"$set": {"rider.checked_at": now, "rider.next_check_at": now + EVERY}}, return_document=ReturnDocument.AFTER)
    if not mine:
        return order
    rider, company = mine["rider"], await shop.company()
    age = now.replace(tzinfo=None) - rider["at"].replace(tzinfo=None)
    if company is None:
        return mine
    if rider["state"] == BOOKING and age < EVERY:
        return mine                                             # still being asked for
    try:
        trip = await company.look(rider)
    except NotFound:
        if rider["state"] in (BOOKING, UNSURE) and age > SURE_BY:
            done = await _ended(db, mine, FAILED, f"{rider['company']} never got the booking, so nobody is coming. Try again.", code="")
            await _tell(db, mine, "No rider booked", done["rider"]["problem"])
            return done
        return mine
    except (NoAnswer, RiderError) as e:
        print(f"[Riders] could not look up {rider['reference']}: {e}", flush=True)
        trip = Trip("")
    mine = await _follow(db, mine, trip)
    if mine["rider"]["state"] == FINDING and age > SLOW and not mine["rider"].get("slow_told"):
        if await _set(db, mine["_id"], rider["reference"], {"slow_told": True}, (FINDING,)):
            await _tell(db, mine, "Still no rider", "No rider has taken this after 15 minutes. You can wait, or cancel it and use your own.")
    elif mine["rider"]["state"] in LIVE and age > GIVE_UP:
        await _set(db, mine["_id"], rider["reference"], {"next_check_at": None})
        await _tell(db, mine, "Check this delivery", "The rider hasn't finished it after two days. Find out what happened.")
    return mine


async def sweep(db) -> None:
    due = await db[ORDERS].find({"rider.next_check_at": {"$lte": utcnow()}}).sort("rider.next_check_at", 1).to_list(60)
    for i in range(0, len(due), 6):
        for order, result in zip(due[i:i + 6], await asyncio.gather(*(check(db, o) for o in due[i:i + 6]), return_exceptions=True)):
            if isinstance(result, Exception):
                print(f"[Riders] {order['order_number']} not followed: {type(result).__name__}: {result}", flush=True)


async def heard(db, payload: Any) -> None:
    """A webhook named one of our riders. It is only a nudge to look; what it claims is never used."""
    body = payload.get("payload") if isinstance(payload, dict) and isinstance(payload.get("payload"), dict) else {}
    reference = str(body.get("reference") or "")
    if _OURS.match(reference):
        order = await db[ORDERS].find_one({"rider.reference": reference})
        if order:
            await check(db, order)


async def practise(db, business_id: str, order_id: str) -> dict:
    """The practice rider takes its next step. Staging only."""
    order, company = await orders.get_order(db, business_id, order_id), await shop.company()
    if not company or not company.test or not live(order) or not order["rider"].get("test"):
        raise NoRider("There is no practice rider on this order.", 409, "no_rider")
    moved = await db[ORDERS].find_one_and_update({"_id": order_id, "rider.reference": order["rider"]["reference"], "rider.state": {"$in": list(LIVE)}},
                                                 {"$inc": {"rider.practice_step": 1}, "$set": {"rider.checked_at": utcnow() - LOOK_AGAIN * 2}},
                                                 return_document=ReturnDocument.AFTER)
    return await check(db, moved or order)


# ── what people see ──────────────────────────────────────────────────────────

def for_customer(order: dict, mine: bool) -> Optional[dict]:
    """Only once there is good news: a rider that fell through is the shop's to fix."""
    r = order.get("rider") or {}
    if order["status"] not in OPEN or r.get("state") not in (FINDING, "coming", OUT):
        return None
    return {"state": r["state"], "company": r["company"], "test": r["test"], "name": r["name"], "phone": r["phone"] if mine else "",
            "track": r["track"] if mine else "", "code": r["code"] if mine else "", "has_code": bool(r["code"])}


def for_team(order: dict) -> dict:
    r = order.get("rider") or {}
    return {"can_send_rider": can_send(order), "rider": {k: r.get(k, "") for k in (
        "state", "company", "test", "name", "phone", "track", "code", "problem", "fee", "paid")} if r else None}


def code_line(order: dict) -> str:
    """For the "on its way" message, which only goes to the customer."""
    r = order.get("rider") or {}
    if r.get("state") not in LIVE:
        return ""
    return "\n".join(x for x in (f"Give the rider this code when it arrives: {r['code']}" if r.get("code") else "",
                                 f"Follow the rider: {r['track']}" if r.get("track") else "") if x)
