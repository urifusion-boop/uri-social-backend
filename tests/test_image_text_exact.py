"""The Text button's reader: every line of the design, exactly as drawn (typos kept), and edits never touch packaging words."""
import asyncio
from types import SimpleNamespace

from app.agents.social_media_manager.routers import complete_social_manager as csm
from app.agents.social_media_manager.services.image_editing_service import ImageEditingService
import app.services.AIService as ai


def test_the_reader_asks_for_every_line_exactly_as_drawn(monkeypatch):
    seen = {}

    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="MERRY CHRISTMAS!\nwww.macsriusvilledates.com\n"))])
    monkeypatch.setattr(ai, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    out = asyncio.run(csm.extract_image_text(image_url="https://example.com/a.webp", token={"user_id": "u1"}))
    body = getattr(out, "body", b"").decode() if hasattr(out, "body") else str(out)
    assert "macsriusvilledates" in body                                      # handed on as read, typo and all
    text, picture = seen["messages"][0]["content"]
    assert picture["image_url"] == {"url": "https://example.com/a.webp", "detail": "high"}
    assert seen["reasoning_effort"] == "low" and seen["max_tokens"] >= 800
    assert seen["model"] == csm.ai_models.DEEP                               # the small model kept "fixing" typos
    for must in ("EXACTLY", "spelling mistake", "Never correct", "Miss nothing", "packaging", "logo"):
        assert must in text["text"]


def test_an_edit_leaves_the_words_on_the_products_alone():
    prompt = ImageEditingService.build_text_edit_prompt("MERRY CHRISTMAS!\nwww.macariusvilledates.com")
    assert "WORDS ON THE PRODUCTS ARE NOT TEXT TO REPLACE" in prompt and "never remove, change or redraw them" in prompt
