"""
Saved characters and locations for the Studio tab: a photo with a name, reused so the same person or place shows up
in every clip. The owner uploads the photo (free), or describes it and it is drawn for them (DRAW_CREDITS).
"""
from __future__ import annotations

import asyncio
import base64
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from app.agents.social_media_manager.services import brand_brief
from app.agents.social_media_manager.services import video_generation_billing as billing
from app.agents.social_media_manager.services import video_pricing
from app.database import get_db

KINDS = ("character", "location")
DRAW_CREDITS = 1
MAX_SAVED = 60
# A drawing takes about a minute. Past this its process is gone; the billing sweep returns the credit.
STALE_AFTER = timedelta(minutes=10)
FAILED_MESSAGE = "This could not be drawn. Your credit is returned. Please try again."


def _assets():
    return get_db()["video_studio_assets"]


def _public(doc: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    status = doc["status"]
    if status == "drawing" and (now or datetime.utcnow()) - doc["created_at"] > STALE_AFTER:
        status = "failed"
    return {"id": doc["id"], "kind": doc["kind"], "name": doc["name"], "description": doc.get("description") or "",
            "image_url": doc.get("image_url"), "status": status,
            "error": FAILED_MESSAGE if status == "failed" else None}


async def list_saved(brand_id: str) -> List[Dict[str, Any]]:
    docs = await _assets().find({"brand_id": brand_id}).sort("created_at", -1).to_list(length=MAX_SAVED)
    return [_public(d) for d in docs]


async def ready(brand_id: str, asset_ids: List[str]) -> List[Dict[str, Any]]:
    """These assets, in the order asked for; only the brand's own, and only ones with a picture."""
    docs = await _assets().find({"brand_id": brand_id, "id": {"$in": asset_ids}, "status": "ready"}).to_list(length=20)
    by_id = {d["id"]: d for d in docs}
    return [by_id[i] for i in asset_ids if i in by_id]


async def delete(brand_id: str, asset_id: str) -> bool:
    return (await _assets().delete_one({"brand_id": brand_id, "id": asset_id})).deleted_count == 1


async def is_full(brand_id: str) -> bool:
    return await _assets().count_documents({"brand_id": brand_id}) >= MAX_SAVED


async def save(user_id: str, brand_id: str, kind: str, name: str, description: str,
               image_url: Optional[str] = None, asset_id: Optional[str] = None) -> Dict[str, Any]:
    doc = {"id": asset_id or uuid.uuid4().hex, "user_id": user_id, "brand_id": brand_id, "kind": kind, "name": name,
           "description": description, "image_url": image_url, "status": "ready" if image_url else "drawing",
           "created_at": datetime.utcnow()}
    await _assets().insert_one(doc)
    return _public(doc)


async def find(brand_id: str, asset_id: str) -> Optional[Dict[str, Any]]:
    doc = await _assets().find_one({"brand_id": brand_id, "id": asset_id})
    return _public(doc) if doc else None


async def charge(user_id: str, idempotency_key: Optional[str]) -> Dict[str, Any]:
    """Take the credit for one drawing. Same contract as billing.start()."""
    current = billing.mode()
    job_id = uuid.uuid4().hex
    if current == "off":
        return {"job_id": job_id, "billing": None, "existing": False}
    priced = {"kind": "studio_asset", "scenes": 1, "credits_required": DRAW_CREDITS,
              "pricing_version": video_pricing.PRICING_VERSION}
    key = f"asset:{idempotency_key}" if idempotency_key else None
    return await billing._charge(job_id, user_id, priced, key, current, None, None, None, what="picture")


def drawing_prompt(kind: str, description: str, brand: Optional[dict]) -> str:
    if kind == "character":
        return (f"Photorealistic reference photo of one person: {description}. Unless described otherwise they are one of "
                f"the {brand_brief.market_people(brand)}. Shown from the waist up, facing the camera, relaxed friendly "
                "expression, face large and sharp, even soft light, plain light background. No text and no logos.")
    return (f"Photorealistic photo of a place: {description}. Unless described otherwise it is in the brand's own market "
            f"({(brand or {}).get('region') or 'Nigeria'}). Empty of people, eye level, natural light. "
            "No text, signs or logos.")


async def draw(asset_id: str, kind: str, description: str, brand: Optional[dict]) -> None:
    """Draw the picture and settle its credit. Never raises: the asset is marked failed instead."""
    from app.core import ai_models
    from app.services.AIService import client
    from app.utils.s3_upload import upload_bytes

    url = None
    try:
        response = await asyncio.to_thread(
            client.images.generate, model=ai_models.IMAGE_GENERATE, prompt=drawing_prompt(kind, description, brand),
            n=1, size="1024x1536", quality="medium")
        url = await upload_bytes(base64.b64decode(response.data[0].b64_json), folder="uri-social/studio-assets",
                                 resource_type="image")
    except Exception as e:
        print(f"[VideoStudio] {kind} {asset_id} could not be drawn: {type(e).__name__}: {e}", flush=True)
    await _assets().update_one({"id": asset_id}, {"$set": {"status": "ready" if url else "failed", "image_url": url}})
    try:
        await billing.settle(asset_id, job={"total_scenes": 1, "clips": [{"video_url": url}] if url else []})
    except Exception as e:
        print(f"[VideoStudio] settling {asset_id} failed: {type(e).__name__}: {e}", flush=True)
