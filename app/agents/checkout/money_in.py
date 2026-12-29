"""Money in: for one month, what customers paid, what came off, and what the shop keeps.

Counted when the money moved, in Lagos time: a payment in the month it arrived, a refund in the month it went
back. Uri's fee sits on the month the order was first paid, so an order paid in two parts is charged once.
Test orders are left out. A payment company's fee is only known when it said so; until then it shows as unknown,
never as a guess."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from app.agents.catalog.models import iso, utcnow
from app.agents.orders.models import ORDERS, PAID, PAYMENTS, REFUNDS, OrderError

from . import fees

LAGOS = timezone(timedelta(hours=1))           # Nigeria keeps no summer time
MOST = 1000                                     # orders in one month's list; the statement says when there were more
_MONTH = re.compile(r"^(\d{4})-(\d{2})$")


def _bounds(month: str, now: datetime) -> tuple[str, datetime, datetime]:
    """The month's first and last moment as naive UTC, which is how the database keeps times."""
    if not month:
        local = now.replace(tzinfo=timezone.utc).astimezone(LAGOS)
        month = f"{local.year:04d}-{local.month:02d}"
    m = _MONTH.match(month)
    if not m or not 1 <= int(m.group(2)) <= 12 or not 2020 <= int(m.group(1)) <= 2100:
        raise OrderError("Choose a month like 2026-12.", 422, "bad_month")
    y, mo = int(m.group(1)), int(m.group(2))
    start = datetime(y, mo, 1, tzinfo=LAGOS)
    end = datetime(y + (mo == 12), mo % 12 + 1, 1, tzinfo=LAGOS)
    return month, start.astimezone(timezone.utc).replace(tzinfo=None), end.astimezone(timezone.utc).replace(tzinfo=None)


def _how(pay: dict) -> str:
    """In the shop's words: which way the money came."""
    online = pay.get("online") or {}
    method = (online.get("method") or pay.get("method") or "").strip()
    if pay.get("source") == "provider":
        name = {"card": "card", "transfer": "transfer", "ussd": "USSD"}.get(method, method)
        who = (online.get("provider") or pay.get("transaction_id", "").split(":", 1)[0]).strip()
        who = who[:1].upper() + who[1:20] if who else ""
        if who:
            return f"{who}, {name}" if name else who
        return name or "Online"
    return (method[:1].upper() + method[1:40]) if method else "Recorded by you"


async def _months(db, business_id: str, now: datetime) -> list[str]:
    """Every month from the first money in until this one, newest first, at most two years."""
    first = await db[PAYMENTS].find_one({"business_id": business_id, "status": PAID}, sort=[("confirmed_at", 1)])
    local = now.replace(tzinfo=timezone.utc).astimezone(LAGOS)
    y, m = local.year, local.month
    stop = first["confirmed_at"].replace(tzinfo=timezone.utc).astimezone(LAGOS) if first and first.get("confirmed_at") else local
    out = []
    while len(out) < 24 and (y, m) >= (stop.year, stop.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


async def month(db, business_id: str, which: str = "") -> dict:
    now = utcnow()
    which, start, end = _bounds(which, now)
    within = {"$gte": start, "$lt": end}
    pays = await db[PAYMENTS].find({"business_id": business_id, "status": PAID, "confirmed_at": within}).to_list(MOST * 3)
    backs = await db[REFUNDS].find({"business_id": business_id, "status": "completed", "completed_at": within}).to_list(MOST * 3)
    ids = list({p["order_id"] for p in pays} | {r["order_id"] for r in backs})
    orders = {o["_id"]: o for o in await db[ORDERS].find({"_id": {"$in": ids}, "business_id": business_id, "test": {"$ne": True}}).to_list(len(ids) + 1)}
    # Uri's fee belongs to the month the order was first paid
    firsts: dict[str, datetime] = {}
    async for p in db[PAYMENTS].aggregate([
            {"$match": {"order_id": {"$in": list(orders)}, "status": PAID}},
            {"$group": {"_id": "$order_id", "first": {"$min": "$confirmed_at"}}}]):
        firsts[p["_id"]] = p["first"]
    owed = {line["order_id"]: line.get("fee", 0) for line in
            await db[fees.LEDGER].find({"business_id": business_id, "kind": "sale", "order_id": {"$in": list(orders)}}).to_list(len(orders) + 1)}

    rows: dict[str, dict[str, Any]] = {}
    for oid, o in orders.items():
        rows[oid] = {"order_id": oid, "order_number": o["order_number"], "customer": (o.get("customer") or {}).get("name", ""),
                     "currency": o["currency"], "at": None, "how": [], "paid": 0, "refunded": 0, "payment_fee": 0, "fee_unknown": False,
                     "delivery": 0,
                     "uri_fee": owed.get(oid, 0) if start <= firsts.get(oid, end) < end else 0}
    for p in pays:
        r = rows.get(p["order_id"])
        if not r:
            continue
        r["paid"] += p["amount"]
        r["at"] = max(r["at"] or p["confirmed_at"], p["confirmed_at"])
        if (how := _how(p)) not in r["how"]:
            r["how"].append(how)
        if p.get("source") == "provider":
            if p.get("provider_fee") is None:
                r["fee_unknown"] = True
            else:
                r["payment_fee"] += p["provider_fee"]
            # The delivery fee the split sent to Uri (Uri books and pays the rider) is not the shop's money.
            r["delivery"] += (p.get("online") or {}).get("delivery_taken", 0)
    for b in backs:
        if r := rows.get(b["order_id"]):
            r["refunded"] += b["amount"]
            r["at"] = max(r["at"] or b["completed_at"], b["completed_at"])

    listed = sorted(rows.values(), key=lambda r: r["at"] or start, reverse=True)
    # Totals in the currency that brought in the most; anything else is still listed, just not added up
    by: dict[str, int] = {}
    for r in listed:
        by[r["currency"]] = by.get(r["currency"], 0) + r["paid"]
    cur = max(by, key=by.get) if by else "NGN"
    total = {"paid": 0, "refunded": 0, "payment_fees": 0, "uri_fees": 0, "delivery": 0, "you_get": 0}
    for r in listed:
        r["you_get"] = r["paid"] - r["refunded"] - r["payment_fee"] - r["uri_fee"] - r["delivery"]
        r["at"] = iso(r["at"]) if r["at"] else None
        if r["currency"] == cur:
            for k, v in (("paid", "paid"), ("refunded", "refunded"), ("payment_fees", "payment_fee"),
                         ("uri_fees", "uri_fee"), ("delivery", "delivery"), ("you_get", "you_get")):
                total[k] += r[v]
    account = await db[fees.ACCOUNTS].find_one({"_id": business_id}) or {}
    return {"month": which, "months": await _months(db, business_id, now), "currency": cur, "total": total,
            "fee_unknown": any(r["fee_unknown"] for r in listed if r["currency"] == cur),
            "fees_owed": account.get("balance", 0) if fees.since() else None,
            "rows": listed[:MOST], "more": len(listed) > MOST}

