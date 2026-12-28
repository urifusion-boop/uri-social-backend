"""Evidence the shop attaches when it decides a case (a dispatch photo, the rider's proof, a chat screenshot).
Kept as clean JPEGs on the order; a decision names the ones it used."""
from __future__ import annotations

import asyncio
import secrets
from typing import Any

from app.agents.catalog.models import utcnow

from . import service
from .models import OrderError

EVIDENCE = "order_evidence"
EVIDENCE_BYTES, PER_ORDER, PER_DECISION = 10 * 1024 * 1024, 30, 6


async def add(db, business_id: str, order_id: str, data: bytes, actor: str) -> dict:
    """The location and phone details inside the original photo are not kept."""
    await service.get_order(db, business_id, order_id)
    if not data or len(data) > EVIDENCE_BYTES:
        raise OrderError("Choose a photo smaller than 10 MB.", 422, "photo")
    if await db[EVIDENCE].count_documents({"order_id": order_id}) >= PER_ORDER:
        raise OrderError("That's the most photos one order can keep.", 409, "photo")
    from app.agents.inbox.pictures import _as_jpeg
    from app.utils.s3_upload import upload_bytes
    try:
        clean = await asyncio.get_running_loop().run_in_executor(None, _as_jpeg, data)
    except Exception:
        raise OrderError("That file isn't a photo we can open.", 422, "photo")
    doc = {"_id": secrets.token_hex(16), "order_id": order_id, "business_id": business_id, "by": actor, "at": utcnow(),
           "url": await upload_bytes(clean, folder=f"order-evidence/{business_id}", resource_type="image")}
    await db[EVIDENCE].insert_one(doc)
    return {"id": doc["_id"], "url": doc["url"]}


async def urls(db, business_id: str, order_id: str, ids: Any) -> list[str]:
    """Only photos uploaded to this order by this shop, in the order given, at most PER_DECISION."""
    ids = [str(i) for i in ids[:PER_DECISION]] if isinstance(ids, list) else []
    if not ids:
        return []
    rows = {r["_id"]: r["url"] for r in await db[EVIDENCE].find(
        {"_id": {"$in": ids}, "order_id": order_id, "business_id": business_id}).to_list(PER_DECISION)}
    return [rows[i] for i in dict.fromkeys(ids) if i in rows]
