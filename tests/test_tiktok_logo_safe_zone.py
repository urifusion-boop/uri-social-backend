"""
TikTok photo posts lost their logo on phones (live, Dec 2026): the logo was pasted 3% in from the
top edge (top_center, picked as the "emptiest" corner), and TikTok's app draws its status bar and
"Find related content" search bar over the top ~12% of a full-screen photo. Desktop, which draws
nothing over the photo, showed it. The caption and the like/comment/save column cover the bottom
and the lower right the same way.

On TikTok the logo now goes in the top band, below the search bar (_TIKTOK_LOGO_TOP_INSET), and a
bottom position moves to the top of the same side. Every other platform is unchanged.
"""
import asyncio
import base64
import io
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("PIL")
from PIL import Image, ImageDraw

from app.agents.social_media_manager.services.image_content_service import ImageContentService

W, H = 1080, 1920
INSET = ImageContentService._TIKTOK_LOGO_TOP_INSET


def _png(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _logo_response():
    resp = MagicMock()
    resp.content = _png(Image.new("RGBA", (200, 100), (255, 0, 0, 255)))
    resp.raise_for_status = MagicMock()
    return resp


# ── position mapping ────────────────────────────────────────────────────────

@pytest.mark.parametrize("position, expected", [
    ("bottom_right", "top_right"),
    ("bottom_left", "top_left"),
    ("bottom_center", "top_center"),
    ("top_left", "top_left"),
    ("top_center", "top_center"),
    ("center", "center"),
    (None, "top_right"),
])
def test_tiktok_moves_bottom_positions_to_the_top(position, expected):
    assert ImageContentService.logo_position_for_platform(position, "tiktok") == expected
    assert ImageContentService.logo_position_for_platform(position, "TikTok") == expected


@pytest.mark.parametrize("platform", ["instagram", "facebook", "linkedin", "twitter", None])
def test_other_platforms_keep_their_position(platform):
    assert ImageContentService.logo_position_for_platform("bottom_right", platform) == "bottom_right"


def test_brand_context_for_platform_is_a_copy_and_only_on_tiktok():
    bc = {"logo_url": "https://x/logo.png", "logo_position": "bottom_left"}
    tiktok_bc = ImageContentService.brand_context_for_platform(bc, "tiktok")
    assert tiktok_bc["logo_position"] == "top_left"
    assert bc["logo_position"] == "bottom_left"  # caller's dict untouched
    assert ImageContentService.brand_context_for_platform(bc, "instagram") is bc
    no_logo = {"logo_position": "bottom_left"}
    assert ImageContentService.brand_context_for_platform(no_logo, "tiktok") is no_logo


# ── geometry ────────────────────────────────────────────────────────────────

def test_tiktok_top_logo_sits_below_the_search_bar():
    _, by, *_ = ImageContentService._compute_logo_badge_geometry(
        W, H, (200, 100), 0.08, "top_center", platform="tiktok"
    )
    assert by == int(H * INSET)


def test_non_tiktok_geometry_is_unchanged():
    _, by, *_ = ImageContentService._compute_logo_badge_geometry(W, H, (200, 100), 0.08, "top_center")
    assert by == max(20, int(W * 0.03))
    _, by, badge_w, badge_h, *_ = ImageContentService._compute_logo_badge_geometry(
        W, H, (200, 100), 0.08, "bottom_right"
    )
    assert by == H - badge_h - max(20, int(W * 0.03))


def test_tiktok_bottom_right_lands_top_right():
    bx, by, *_ = ImageContentService._compute_logo_badge_geometry(
        W, H, (200, 100), 0.08, "bottom_right", platform="tiktok"
    )
    assert bx > W / 2
    assert by == int(H * INSET)


# ── overlay pastes where the geometry says ──────────────────────────────────

def test_overlay_logo_on_tiktok_pastes_below_the_search_bar():
    b64 = base64.b64encode(_png(Image.new("RGB", (W, H), (200, 30, 120)))).decode()
    with patch("requests.get", return_value=_logo_response()):
        out, geo = ImageContentService._overlay_logo(
            b64, "https://x/logo.png", "bottom_right", "small", return_geometry=True, platform="tiktok"
        )
    assert geo["y"] >= H * INSET
    assert geo["y"] < H * 0.25
    img = Image.open(io.BytesIO(base64.b64decode(out))).convert("RGB")
    r, g, _ = img.getpixel((geo["x"] + geo["width"] // 2, geo["y"] + geo["height"] // 2))
    assert r > 200 and g < 60  # the red logo is really there


# ── ranking ─────────────────────────────────────────────────────────────────

def test_tiktok_ranking_offers_only_top_positions_measured_below_the_search_bar():
    img = Image.new("L", (W, H), 128)
    draw = ImageDraw.Draw(img)
    # Busy stripes on the right of the band the logo would sit in; the rest plain.
    for x in range(int(W * 0.6), W, 6):
        draw.line([(x, int(H * INSET)), (x, int(H * (INSET + 0.22)))], fill=0 if (x // 6) % 2 else 255, width=3)
    ranked = ImageContentService.rank_overlay_positions_cv(_png(img), platform="tiktok")
    assert set(ranked) == {"top_left", "top_center", "top_right"}
    assert ranked[-1] == "top_right"
    assert len(ImageContentService.rank_overlay_positions_cv(_png(img))) == 6


def test_overlay_logo_smart_on_tiktok_tries_the_mapped_preference_and_passes_platform():
    b64 = base64.b64encode(_png(Image.new("RGB", (64, 64), (255, 255, 255)))).decode()
    with patch.object(
        ImageContentService, "rank_overlay_positions_cv", return_value=["top_left", "top_center", "top_right"]
    ) as mock_rank, patch.object(
        ImageContentService, "_overlay_logo",
        side_effect=lambda b64, url, pos, size, return_geometry=False, platform=None: (f"r@{pos}", {"x": 0, "y": 0, "width": 1, "height": 1}),
    ) as mock_overlay, patch.object(
        ImageContentService, "composited_overlay_has_conflict", new=AsyncMock(return_value=False)
    ):
        result = asyncio.run(ImageContentService.overlay_logo_smart(
            b64, "https://x/logo.png", "small", preferred_position="bottom_right", platform="tiktok"
        ))
    assert result == "r@top_right"
    assert mock_rank.call_args.kwargs["platform"] == "tiktok"
    assert mock_overlay.call_args.kwargs["platform"] == "tiktok"


# ── clearing the old logo before an edit uses its saved box ─────────────────

def test_clear_logo_region_uses_the_saved_box():
    img = Image.new("RGB", (W, H), (255, 255, 255))
    ImageDraw.Draw(img).rectangle([500, 300, 600, 360], fill=(0, 0, 0))
    with patch("requests.get", side_effect=AssertionError("no download needed with a saved box")):
        cleared = ImageContentService.clear_logo_region(
            img, "https://x/logo.png", "bottom_right", "small",
            box={"x": 500, "y": 300, "width": 100, "height": 60},
        )
    assert cleared.getpixel((550, 330))[0] > 200


def test_call_edit_api_scales_the_saved_box_and_passes_platform():
    from app.agents.social_media_manager.services.image_editing_service import ImageEditingService

    source = _png(Image.new("RGBA", (512, 512), (200, 200, 200, 255)))
    edited = MagicMock()
    edited.data = [MagicMock(b64_json=base64.b64encode(_png(Image.new("RGB", (256, 256), (210, 210, 210)))).decode())]
    relogo = base64.b64encode(_png(Image.new("RGB", (256, 256), (220, 220, 220)))).decode()

    with patch(
        "app.agents.social_media_manager.services.image_editing_service.openai_client"
    ) as mock_openai, patch(
        "app.utils.s3_upload.upload_bytes", new=AsyncMock(return_value="https://cdn.example/final.webp")
    ), patch(
        "app.utils.s3_upload.upload_base64", new=AsyncMock(return_value="https://cdn.example/bg.png")
    ), patch.object(
        ImageContentService, "clear_logo_region", side_effect=lambda image, *a, **k: image
    ) as mock_clear, patch.object(
        ImageContentService, "overlay_logo_smart",
        new=AsyncMock(return_value=(relogo, "top_right", {"x": 1, "y": 1, "width": 2, "height": 2})),
    ) as mock_overlay:
        mock_openai.images.edit.return_value = edited
        asyncio.run(ImageEditingService._call_edit_api(
            image_bytes=source,
            prompt="make the headline say Friday",
            size="256x256",
            logo_url="https://x/logo.png",
            logo_position="top_center",
            logo_size="small",
            logo_box={"x": 200, "y": 100, "width": 80, "height": 40},
            platform="tiktok",
        ))

    # 512 → 256: the box halves with the image.
    assert mock_clear.call_args.kwargs["box"] == {"x": 100, "y": 50, "width": 40, "height": 20}
    assert mock_overlay.call_args.kwargs["platform"] == "tiktok"
