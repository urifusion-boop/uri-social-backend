"""A calendar carousel must settle its style, guide and call to action ONCE, before any slide's
image starts, and hand every slide that result. When each slide resolved its own, a 3-slide
carousel came back in 3 different visual styles (client-reported). Single images have nothing
to share and use the brand's own context."""
import asyncio
from unittest.mock import patch

import pytest

from app.agents.social_media_manager.services.draft_images import start_draft_images

mongomock_motor = pytest.importorskip("mongomock_motor")
CSM = "app.agents.social_media_manager.routers.complete_social_manager"


def start(drafts, **kw):
    order = []

    async def resolve(**k):
        order.append("resolve")
        return {"shared": k["carousel_id"]}

    async def image(**k):
        order.append(k)

    async def go():
        db = mongomock_motor.AsyncMongoMockClient()["t"]
        with patch(f"{CSM}._resolve_carousel_shared_context", resolve), patch(f"{CSM}._generate_image_bg", image):
            n = await start_draft_images(db, drafts, "seed", {"raw": True}, **kw)
            await asyncio.sleep(0.01)
        return n
    return asyncio.run(go()), order


def test_a_carousel_is_resolved_once_and_every_slide_gets_the_result():
    slides = [{"headline": f"H{i}", "body": "b"} for i in range(3)]
    n, order = start([{"id": "c1", "platform": "instagram", "post_type": "carousel", "slides": slides}])
    assert n == 3 and order[0] == "resolve" and order.count("resolve") == 1
    assert [k["slide_index"] for k in order[1:]] == [0, 1, 2]
    assert all(k["brand_context"] == {"shared": "c1"} and k["total_slides"] == 3 for k in order[1:])
    # The slide's own words to show, the carousel's idea as background only (slide_prompt.py)
    assert '"H1"' in order[2]["seed_content"] and "This slide:" not in order[2]["seed_content"]
    assert "Do NOT write this text on the picture: seed." in order[2]["seed_content"]


def test_a_single_image_uses_the_raw_brand_context_and_its_own_seed():
    n, order = start([{"draft_id": "d1", "platform": "instagram", "content": "c"}], single_seed="seed. Headline: H")
    assert n == 1 and order[0]["brand_context"] == {"raw": True}
    assert order[0]["seed_content"] == "seed. Headline: H" and order[0]["post_type"] == "feed"
