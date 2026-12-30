"""Where a business's online payments go: its own bank account, set up once in the dashboard."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Optional

from app.agents.catalog.models import utcnow
from app.agents.orders.models import OrderError

from app.core.config import settings

from . import fee, paystack, squad
from .base import PaymentError, Provider

PAYOUTS = "checkout_payouts"
# Squad's published bank codes.
BANKS = {"044": "Access Bank", "063": "Access Bank (Diamond)", "050": "Ecobank", "070": "Fidelity Bank", "011": "First Bank",
         "214": "FCMB", "00103": "Globus Bank", "058": "GTBank", "030": "Heritage Bank", "082": "Keystone Bank", "50211": "Kuda",
         "303": "Lotus Bank", "107": "Optimus Bank", "105": "PremiumTrust Bank", "125": "Rubies MFB", "221": "Stanbic IBTC",
         "232": "Sterling Bank", "032": "Union Bank", "033": "UBA", "215": "Unity Bank", "566": "VFD MFB", "035": "Wema Bank",
         "057": "Zenith Bank", "50515": "Moniepoint MFB", "999992": "OPay", "999991": "PalmPay"}
# Moniepoint, OPay and PalmPay were added 24 Dec 2026 from the common CBN list: Squad couldn't confirm them, since it
# wasn't linking any shop then. Check one link of each once it does.
LINK_AGAIN = timedelta(hours=1)             # a shop Squad couldn't link is tried again this often, so nobody has to save twice
LINK_MOST = 50


async def provider() -> Optional[Provider]:
    """The payment company this environment is set to use. Squad unless PAYMENTS_PROVIDER says paystack."""
    if (settings.PAYMENTS_PROVIDER or "squad").strip().lower() == "paystack":
        return await paystack.current()
    return await squad.current()


async def get(db, business_id: str) -> dict:
    return await db[PAYOUTS].find_one({"workspace_id": business_id}) or {}


async def ready(db, business_id: str) -> Optional[tuple[Provider, dict]]:
    """The payment company and the business's account, when this business takes online payments."""
    payout = await get(db, business_id)
    company = await provider() if payout.get("on") else None
    return (company, payout) if company else None


async def view(db, business_id: str, full: bool) -> dict:
    p, company = await get(db, business_id), await provider()
    number = p.get("account_number", "")
    return {"available": company is not None, "test": bool(company and company.test), "on": bool(p.get("on")),
            "bank_code": p.get("bank_code", ""), "account_name": p.get("account_name", ""),
            "account_number": number if full else f"•••• {number[-4:]}" if number else "",
            "linked": bool(p.get("payee")), "problem": p.get("problem", ""), "can_edit": full,
            "banks": [{"code": c, "name": n} for c, n in sorted(BANKS.items(), key=lambda b: b[1])],
            "fee_percent": fee.PERCENT, "fee_most": fee.MOST}


async def save(db, business_id: str, body: Any, shop: str, actor: str) -> None:
    body, old, company = body if isinstance(body, dict) else {}, await get(db, business_id), await provider()
    if company is None:
        raise OrderError("Online payments aren't available here yet.", 409)
    if body.get("on") is not True:
        await db[PAYOUTS].update_one({"workspace_id": business_id}, {"$set": {"on": False, "updated_at": utcnow(), "updated_by": actor}}, upsert=True)
        return
    code, number = str(body.get("bank_code") or ""), re.sub(r"\s", "", str(body.get("account_number") or ""))
    name = re.sub(r"\s+", " ", str(body.get("account_name") or "")).strip()[:120]
    if code not in BANKS:
        raise OrderError("Choose your bank.")
    if not re.fullmatch(r"[0-9]{10}", number):
        raise OrderError("Enter the 10-digit account number.")
    payee, problem = old.get("payee", ""), ""
    changed = not payee or old.get("bank_code") != code or old.get("account_number") != number
    if changed:
        payee = ""
        # The real name on the account, looked up from the number, so a typo never sticks. When the company
        # can't look names up (resolve returns ""), the name the person typed stands.
        try:
            resolved = await company.resolve(code, number)
        except PaymentError:
            raise OrderError(f"We couldn't find that account at {BANKS[code]}. Check the number, and that you picked the right bank.", 404)
        name = resolved or name
    if len(name) < 3:
        raise OrderError("Enter the name on the account.")
    account = {"bank_code": code, "account_number": number, "account_name": name}
    if changed:
        try:
            payee = await company.add_payee(shop, code, BANKS[code], number, name)
        except PaymentError as e:
            print(f"[Checkout] payout account for {business_id} not linked: {e}", flush=True)
            problem = "This account isn't linked yet. We'll keep trying by ourselves."
            if not company.test:                  # real money is never taken without somewhere of the business's own to send it
                raise OrderError(f"We couldn't link your {BANKS[code]} account just now. We'll keep trying on our side — you can also check the number and save again.", 502)
    change = {**account, "at": utcnow(), "by": actor}
    await db[PAYOUTS].update_one({"workspace_id": business_id}, {
        "$set": {**account, "on": True, "payee": payee, "problem": problem, "link_tried_at": utcnow(), "updated_at": utcnow(), "updated_by": actor},
        "$push": {"history": {"$each": [change], "$slice": -20}}}, upsert=True)


async def unlink(db, business_id: str, actor: str) -> None:
    """Forget the business's account entirely so it can link a fresh one. Online payments go off and nothing is
    taken until a new account is linked. The Paystack sub-account is left in place, to be reused if the same
    account is linked again."""
    await db[PAYOUTS].update_one({"workspace_id": business_id}, {"$set": {
        "on": False, "payee": "", "bank_code": "", "account_number": "", "account_name": "", "problem": "",
        "link_tried_at": None, "updated_at": utcnow(), "updated_by": actor}}, upsert=True)


async def resolve(bank_code: str, account_number: str) -> dict:
    """The real name on a bank account, for the screen to fill in as the person types the number. Empty name
    when the payment company can't look names up, so the person types it themselves."""
    company = await provider()
    if company is None:
        raise OrderError("Online payments aren't available here yet.", 409)
    code, number = str(bank_code or ""), re.sub(r"\s", "", str(account_number or ""))
    if code not in BANKS:
        raise OrderError("Choose your bank.")
    if not re.fullmatch(r"[0-9]{10}", number):
        raise OrderError("Enter the 10-digit account number.")
    try:
        name = await company.resolve(code, number)
    except PaymentError:
        raise OrderError(f"We couldn't find that account at {BANKS[code]}. Check the number, and that you picked the right bank.", 404)
    return {"account_name": name, "bank_code": code, "account_number": number}


async def retry_links(db, now: Optional[datetime] = None) -> int:
    """Link shops' bank accounts by ourselves when they aren't linked with the CURRENT payment company. Two cases:
    a shop that saved its account while the company couldn't link it (empty payee), and — after an environment is
    switched between companies — a shop still carrying the old company's code (a payee the current company doesn't
    own). Each gets a fresh sub-account with the current company, so nobody has to re-save. Returns how many linked."""
    company = await provider()
    if company is None:
        return 0
    from app.agents.checkout.service import _shop
    now, linked = now or utcnow(), 0
    waiting = await db[PAYOUTS].find({
        "on": True, "account_number": {"$nin": ["", None]},
        "$or": [{"link_tried_at": {"$exists": False}}, {"link_tried_at": {"$lte": now - LINK_AGAIN}}]}).limit(LINK_MOST).to_list(LINK_MOST)
    for p in waiting:
        payee, code = p.get("payee") or "", p.get("bank_code", "")
        if company.owns_payee(payee):             # already linked with the current company — nothing to do
            continue
        # guard: only write if the shop hasn't changed its account or been re-linked elsewhere in the meantime
        same = {"_id": p["_id"], "payee": p.get("payee"), "account_number": p.get("account_number"), "bank_code": p.get("bank_code")}
        if code not in BANKS:
            continue
        try:
            fresh = await company.add_payee((await _shop(db, p["workspace_id"]))["name"], code, BANKS[code], p["account_number"], p["account_name"])
        except Exception as e:                    # the company still won't link it: try again later
            print(f"[Checkout] payout account for {p['workspace_id']} still not linked: {e}", flush=True)
            await db[PAYOUTS].update_one(same, {"$set": {"link_tried_at": now}})
            continue
        if fresh:
            done = await db[PAYOUTS].update_one(same, {"$set": {"payee": fresh, "problem": "", "link_tried_at": now, "linked_at": now}})
            linked += done.modified_count
    return linked
