"""Starting the images for drafts that already have their text.

Used when a calendar draft is created with "Include AI-generated image" ticked, and by the
"Generate image" button on a draft that was made without one."""
from __future__ import annotations

import asyncio
import traceback
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.agents.social_media_manager.services.slide_prompt import slide_seed, slide_text

_NO_IMAGE = {"$in": [None, ""]}
# Already out, or going out now: the post can't be given an image any more.
_TOO_LATE = ["published", "confirming"]


async def start_draft_images(db, drafts: List[Dict[str, Any]], seed: str, brand_context: Dict[str, Any],
                             single_seed: Optional[str] = None) -> int:
    """Start one background image per draft, or one per slide for a carousel. Returns how many.

    The drafts must already be marked has_image=True. Whatever throws before a task exists marks
    them image_failed: nothing else would ever finish them, and they would show "Generating
    image..." forever."""
    from app.agents.social_media_manager.routers.complete_social_manager import (
        _generate_image_bg, _resolve_carousel_shared_context, _BG_IMAGE_TASKS,
    )
    jobs: List[Dict[str, Any]] = []
    try:
        for d in drafts:
            draft_id, platform = d.get("draft_id") or d.get("id"), d.get("platform") or "facebook"
            slides = d.get("slides") or []
            if d.get("post_type") == "carousel" or slides:
                # The guide, style and call to action are settled once for the whole carousel, before
                # any slide starts, so its slides can't come out in different styles.
                shared = await _resolve_carousel_shared_context(
                    db=db, brand_context=brand_context, style_override=None,
                    carousel_id=draft_id, platform=platform)
                for i, slide in enumerate(slides):
                    if slide.get("image_url"):
                        continue
                    text = slide_text(slide)
                    jobs.append(dict(
                        draft_id=draft_id, platform=platform, content=text or d.get("content", seed),
                        seed_content=slide_seed(seed, slide), brand_context=shared, db=db,
                        reference_image=None, post_type="carousel", slide_index=i,
                        total_slides=len(slides), carousel_id=draft_id))
            else:
                jobs.append(dict(
                    draft_id=draft_id, platform=platform, content=d.get("content", seed),
                    seed_content=single_seed or seed, brand_context=brand_context, db=db,
                    reference_image=None, post_type=d.get("post_type") or "feed"))
        tasks = [asyncio.create_task(_generate_image_bg(**job)) for job in jobs]
    except Exception as e:
        print(f"❌ [DraftImages] setup failed before any image started: {e}\n{traceback.format_exc()}", flush=True)
        await db["content_drafts"].update_many(
            {"id": {"$in": [d.get("draft_id") or d.get("id") for d in drafts]}},
            {"$set": {"image_failed": True, "updated_at": datetime.utcnow()}})
        return 0
    _BG_IMAGE_TASKS.update(tasks)
    for t in tasks:
        t.add_done_callback(_BG_IMAGE_TASKS.discard)
    return len(tasks)


async def claim_first_image(db, scope: Dict[str, Any], draft_id: str) -> Optional[Dict[str, Any]]:
    """Mark a text-only draft as having its image made, and return it; None if it isn't one.

    One atomic write, so a double click can't start two images. Only a draft that never had an
    image qualifies, which is what keeps this free: the draft's credit already covers one."""
    return await db["content_drafts"].find_one_and_update(
        {**scope, "id": draft_id, "has_image": {"$ne": True}, "image_failed": {"$ne": True},
         "image_url": _NO_IMAGE, "video_url": _NO_IMAGE, "slides.image_url": {"$not": {"$type": "string"}},
         "content_source": {"$ne": "user_uploaded"}, "status": {"$nin": _TOO_LATE}},
        {"$set": {"has_image": True, "image_failed": False, "image_requested_at": datetime.utcnow(),
                  "updated_at": datetime.utcnow()}},
        projection={"_id": 0})


async def generate_first_image(db, draft: Dict[str, Any], user_id: str, brand_id: Optional[str]) -> int:
    """Make the image a claimed draft should have had: from its calendar idea when it came from
    the calendar, otherwise from its own text."""
    from app.agents.content_calendar_v2.routers.content_calendar_v2_router import (
        _image_seed, _single_image_seed_with_headline,
    )
    from app.agents.content_calendar_v2.services.content_calendar_v2_service import COLLECTION, _cal_v2_scope
    from app.agents.social_media_manager.services.brand_profile_service import BrandProfileService
    try:
        brand_id = draft.get("brand_id") or brand_id
        plan = await db[COLLECTION].find_one(
            {**_cal_v2_scope(user_id, brand_id), "items.acted_on_draft_ids": draft["id"]}, {"_id": 0, "items": 1})
        item = next((i for i in (plan or {}).get("items") or []
                     if draft["id"] in (i.get("acted_on_draft_ids") or [])), None)
        seed = _image_seed(item) if item else draft.get("content") or ""
        single = _single_image_seed_with_headline(seed, item.get("exact_copy") or {}) if item else seed
        profile = await BrandProfileService.get(user_id, db, brand_id=brand_id)
        raw = (profile.get("responseData") or {}) if profile.get("status") else {}
        context = {**(BrandProfileService.to_brand_context(raw) if raw else {}), "brand_id": brand_id}
    except Exception:
        await db["content_drafts"].update_one({"id": draft["id"]}, {"$set": {"image_failed": True}})
        raise
    return await start_draft_images(db, [draft], seed, context, single_seed=single)
