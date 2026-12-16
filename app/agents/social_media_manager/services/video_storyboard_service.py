from app.core import ai_models, image_engine
import asyncio
import base64
import json
import re
import uuid
from io import BytesIO
from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings
from app.database import get_db
from app.services.AIService import client as openai_client
from app.utils.s3_upload import upload_bytes

# Storyboard WRITING (this step only — frame images below stay on gpt-image-2,
# scene animation stays on Veo/Kling/Seedance) moved off gpt-5.4 onto Gemini
# 3.5 Flash-Lite: same multimodal-in/JSON-out shape this call already needs
# (read brand images, follow a style directive, return structured scenes),
# at roughly 1/8th the per-token cost — see video_generation_service.py's
# identical fail-soft client-init pattern, reused here rather than duplicated
# differently.
from .people_consistency import PEOPLE_ON_SCREEN_RULES, PEOPLE_RULES_PLACEHOLDER
from .video_text_overlay import SCREEN_TEXT_PLACEHOLDER, SCREEN_TEXT_RULES

try:
    from google import genai
    from google.genai import types as genai_types
    _gemini_client = genai.Client(api_key=settings.GOOGLE_GEMINI_API_KEY)
except Exception as _e:
    _gemini_client = None
    print(f"[VideoStoryboardService] google-genai init failed: {_e}")

STORYBOARD_MODEL = "gemini-3.5-flash-lite"

_SYSTEM_PROMPT = """You are a creative director specialising in short-form social video for brands.

You receive:
  1. One or more brand images (logo, product photos, sample posts, lifestyle shots).
  2. Optional creative direction text from the marketer.
  3. Brand context: name, industry, color palette, voice, region, target platform.
  4. A VIDEO STYLE directive — follow it strictly for camera, pacing, transitions, and energy.

Your job: study the brand images carefully, then produce a JSON video storyboard that fully embodies the selected video style.

Rules:
- Brand colours are an accent, not a filter. Use them where they make sense: the logo, the product and its packaging, uniforms, signage, on-screen text, graphics, text cards and the closing call to action. Everything else — locations, skin, food, sky, nature, furniture, backgrounds — takes natural, realistic colours chosen for the mood of that scene, and the colour world should change from scene to scene. Never wash a whole scene in the brand colours.
- video_prompt fields must be motion-aware: describe exactly what moves, camera direction, speed, and lighting.
- APPLY THE VIDEO STYLE DIRECTIVE to every scene's motion, video_prompt, and text_overlay decisions.
- reference_image_index tells which supplied image becomes the first frame of that clip (0-based).
- text_overlay is a short on-screen caption/tagline string (8 words or fewer), or null. The editor draws it, sharply, onto the finished video: NEVER describe lettering, captions, titles or text cards inside a video_prompt (a text_card shot is a clean, plain or brand-coloured backdrop that the caption is laid over).
{{SCREEN_TEXT_RULES}}
- shot_type must be one of: product_hero | lifestyle | brand_close_up | text_card | transition

CONTINUITY — the scenes are NOT independent moments. They are chapters of ONE
continuous story and must read that way end to end:
- The whole storyboard needs a clear through-line: scene 1 hooks/sets up, the
  middle scenes build or demonstrate, the final scene pays off with a CTA or
  resolution — never a sequence of unrelated vignettes sharing only a style.
- Subject continuity: once a scene establishes a specific product, person, or
  setting, later scenes must keep featuring that SAME subject — reuse the same
  reference_image_index for the same subject across scenes — unless the
  narrative deliberately cuts away (e.g. a before/after contrast), which must
  be an intentional story beat, not a random switch.
- Each scene's motion/video_prompt should read as a natural continuation of
  the previous scene's action and energy, as if one camera/story is flowing
  forward, not disconnected clips stitched together after the fact.
- continuity_note: one short phrase stating how this scene follows directly
  from the previous one (for scene 1, how it sets up what follows).
- dialogue: ONLY when this video features a person speaking on camera
  (testimonial/direct-to-camera/talking-head content). Write ONE continuous
  spoken script for that speaker and split it naturally across scenes — scene
  1's words must lead directly into scene 2's, like one take cut into pieces,
  never separate unrelated lines. If no one speaks on camera in a scene, set
  dialogue to null. Keep each scene's words short enough to say slowly and calmly
  in that scene's seconds: about 2 words a second (10 words at most for a 5 second
  scene); a voiceover that is rushed is the most common complaint.
  GOOD example (one sentence flowing across the cut):
    scene 1 dialogue: "I used to spend hours every week"
    scene 2 dialogue: "just trying to figure out what to post."
  BAD example (two unrelated statements, never do this):
    scene 1 dialogue: "Welcome to my shop!"
    scene 2 dialogue: "Buy now and save 20%."

{{PEOPLE_RULES}}

Return ONLY valid JSON — no markdown fences, no explanation:
{
  "total_duration_seconds": <int>,
  "target_platform": "<string>",
  "aspect_ratio": "9:16",
  "people_look": "<who anyone on screen is, even a hand: from the brief, see WHO APPEARS>",
  "scenes": [
    {
      "scene_number": <int>,
      "duration_seconds": <int>,
      "shot_type": "<product_hero|lifestyle|brand_close_up|text_card|transition>",
      "motion": "<plain-English camera/subject motion description>",
      "video_prompt": "<full motion-aware prompt for the video model>",
      "reference_image_index": <int 0-based>,
      "text_overlay": <string or null>,
      "continuity_note": "<how this scene follows the previous one>",
      "dialogue": <string spoken on camera this scene, or null>
    }
  ]
}""".replace(PEOPLE_RULES_PLACEHOLDER, PEOPLE_ON_SCREEN_RULES).replace(SCREEN_TEXT_PLACEHOLDER, SCREEN_TEXT_RULES)

VIDEO_STYLE_DIRECTIVES: Dict[str, str] = {
    "clean_commercial": """VIDEO STYLE — CLEAN COMMERCIAL:
Apply a polished, professional brand commercial aesthetic throughout.
• Camera: smooth dolly/slider moves, locked-off product beauty shots, subtle push-ins on hero product.
• Pacing: steady 3–5 second scenes with clean cuts on beats; no jump cuts.
• Color grading: bright, high-key lighting; pure whites, neutral backgrounds; brand colors as accents only.
• Composition: product centered with generous negative space; rule-of-thirds for lifestyle shots.
• Text overlays: clean sans-serif, minimal — tagline on final scene only.
• Transitions: cut or subtle cross-dissolve only; no wipes or zoom transitions.
• Energy: confident and calm — trust-building, not hype.""",

    "luxury_slow_burn": """VIDEO STYLE — LUXURY SLOW BURN:
Apply a cinematic, high-fashion luxury aesthetic throughout.
• Camera: extreme macro close-ups on product texture and detail; slow push-ins (0.2× speed); deliberate rack-focus between foreground and background; shallow depth-of-field.
• Pacing: long 5–8 second scenes; let moments breathe; no rush between cuts.
• Color grading: deep shadows, rich mid-tones; desaturated except brand color accents; warm gold or cool silver tones depending on brand palette.
• Lighting: dramatic side-lighting, rim lighting on product; intentional lens flare.
• Text overlays: sparse — one word or short phrase maximum; elegant serif or ultra-thin typeface.
• Transitions: smooth fades, slow dissolves — never hard cuts.
• Energy: aspirational tension — make the viewer crave the product.""",

    "viral_fast_cut": """VIDEO STYLE — VIRAL FAST CUT:
Apply a high-energy, social-native fast-cut aesthetic throughout.
• Camera: handheld energy, quick zoom-ins, snap pans, 360° spins around product; unpredictable angles keep it fresh.
• Pacing: cut every 0.5–1.5 seconds; match cuts to a strong beat; first 2 seconds must hook immediately.
• Color grading: saturated, punchy, high contrast; brand-coloured elements (product, graphics, text) popped to maximum vibrancy.
• Composition: product fills the frame; tight crops; exaggerated close-ups.
• Text overlays: bold, large, center-frame; 1–3 words per scene; animated (pop-on or slide-in).
• Transitions: whip pans, zoom transitions, glitch cuts — high kinetic energy.
• Energy: chaotic-fun — surprise the viewer in every scene.""",

    "ingredient_reveal": """VIDEO STYLE — INGREDIENT REVEAL:
Build the video as a progressive sensory reveal of raw materials and process.
• Camera: extreme macro close-ups on textures (grain, liquid, powder); slow overhead pours and sprinkles; sequential flat-lay reveals with items entering frame one by one.
• Pacing: each scene introduces one new element; build anticipation then cut to hero product.
• Color grading: warm, natural tones; enhance material colors without oversaturation; clean white or natural wood backgrounds.
• Text overlays: ingredient name on each reveal scene in a minimal label style.
• Transitions: quick cuts on textural peak moments; overhead-to-product cut at the end.
• Energy: curiosity and appetite-driven — make each ingredient irresistible.""",

    "street_style": """VIDEO STYLE — STREET STYLE:
Apply an authentic urban documentary aesthetic throughout.
• Camera: handheld with intentional natural shake; following shots behind talent; low street-level angles looking up; candid-feel framing.
• Pacing: natural rhythm — not every cut is on a beat; let real-life moments dictate timing.
• Color grading: gritty, slightly desaturated; pushed blacks; urban color palette (concrete, neon accents); film-grain texture.
• Composition: environment tells the story — include urban context, not just product.
• Text overlays: minimal; street-sign aesthetic or no-frills bold text if used.
• Transitions: hard cuts, match cuts on movement — never fancy effects.
• Energy: real and unfiltered — authenticity over perfection.""",

    "unboxing_drama": """VIDEO STYLE — UNBOXING DRAMA:
Structure every scene as a theatrical build-up and reveal sequence.
• Camera: tight close-up on hands interacting with packaging; slow controlled lift reveals; cutaway to product face-on at reveal; reaction-style angle on the "wow" moment.
• Pacing: deliberate slow build (3–4s) → snappy reveal cut → linger on hero product (2–3s).
• Color grading: slightly dark and moody during anticipation; brightness increases sharply at reveal.
• Lighting: spotlight-style on packaging and product; dark background to focus attention.
• Text overlays: "What's inside?" style teaser text; product name on reveal; value proposition on final scene.
• Transitions: hard cut on reveal moment for maximum impact.
• Energy: mount tension then release it — make the reveal unforgettable.""",

    "before_after": """VIDEO STYLE — BEFORE / AFTER:
Build the video as a clear transformation narrative — problem then solution.
• Camera: mirror the exact same angle and framing for "before" and "after" shots; dolly in on the "after" to signal improvement.
• Pacing: first half shows the problem (slightly slower, muted energy); second half shows the result (brighter, faster energy).
• Color grading: desaturated/cooler tones for "before" scenes; warm, saturated, vibrant tones for "after" scenes.
• Composition: side-by-side split frame or sequential cut at the midpoint; clear visual contrast.
• Text overlays: "Before" label and "After" label at transformation moment; result stat or claim on final scene.
• Transitions: dramatic wipe or flash-cut between before and after.
• Energy: shift from tension to satisfaction — resolution is the emotional payoff.""",

    "mood_film": """VIDEO STYLE — MOOD FILM:
Prioritise atmosphere and emotional resonance over product information.
• Camera: wide establishing shots to set mood; slow floating moves (drone-style or slider); golden-hour and blue-hour lighting; silhouette moments; reflections and natural light play.
• Pacing: long unhurried scenes (4–6s); silence and space are assets; let the emotion arrive slowly.
• Color grading: rich, cinematic LUT-style; warm amber and rose for golden-hour scenes; deep teals in shadows; anamorphic lens flare where appropriate.
• Composition: negative space is intentional; talent or product is small against a large beautiful environment.
• Text overlays: one evocative word or brand tagline only; fade in gently.
• Transitions: slow cross-dissolves; long fades to black between major moments.
• Energy: contemplative and aspirational — sell a feeling, not a feature.""",

    "product_explosion": """VIDEO STYLE — PRODUCT EXPLOSION:
Use dynamic, physics-defying visuals to make the product look spectacular.
• Camera: orbiting 360° rotation around the hero product; extreme close-up fly-throughs along product surface; dramatic upward reveal from below; slow-motion splashes or bursts of brand-colored particles.
• Pacing: fast movement with sudden freeze-frames on the most dramatic angles.
• Color grading: high contrast, deep blacks, hyper-saturated brand-coloured product and glow accents; light trails and glow effects.
• Composition: product isolated against solid dark or gradient backgrounds; multiple product angles layered.
• Text overlays: product name in bold as a climactic reveal; key feature callouts with short animated labels.
• Transitions: instant cut at peak energy moments; burst/flash transitions.
• Energy: maximum visual spectacle — this product deserves to be shown off.""",

    "testimonial_style": """VIDEO STYLE — TESTIMONIAL STYLE:
Create the feel of an authentic user-generated or interview-style testimonial.
• Camera: talking-head framing (person at slight angle, not dead-center); subtle natural reframe mid-scene; background shows real-life context relevant to the product.
• Pacing: conversational rhythm — let spoken cadence guide cuts; natural pauses are okay.
• Color grading: warm, natural, slightly faded — feels real not over-produced; avoid heavy LUTs.
• Lighting: natural window light or simple ring-light feel; imperfect is fine.
• Composition: person occupies 60% of frame; product visible but not forced into foreground.
• Text overlays: quote highlights as bold lower-thirds; result stat or name/title for social proof.
• Transitions: jump cuts (intentionally casual) or simple cross-dissolve.
• Dialogue: this is a talking-head video — write ONE continuous spoken script for the
  on-camera speaker and populate every scene's `dialogue` field with its segment of that
  script, in order, as if it's one uninterrupted take cut into scenes.
• Energy: honest and relatable — the viewer should think "that could be me." """,

    "menu_showcase": """VIDEO STYLE — MENU SHOWCASE:
Make every scene look so good the viewer gets hungry.
• Camera: overhead flat-lay for composition shots; 45° "glamour angle" for plated dishes; slow close-up pull-back revealing the full dish; extreme macro on textures (sauce drizzle, cheese pull, steam rising).
• Pacing: linger 2–3s on the most appetizing textures; quick cut away just before it becomes static.
• Color grading: warm, saturated food tones — enhance reds and ambers; clean white plates; lush green garnishes.
• Lighting: soft overhead with subtle rim light; use steam and condensation as visual elements.
• Composition: food fills 80% of the frame; minimal props.
• Text overlays: dish name in an elegant script or bold sans; "Order now" CTA on final scene.
• Transitions: match cut from raw ingredient to finished dish; wipe on a plating action.
• Energy: indulgent and irresistible — trigger appetite, then provide the CTA.""",

    "countdown_hype": """VIDEO STYLE — COUNTDOWN HYPE:
Build urgency and excitement that escalates scene by scene.
• Camera: each scene zooms in slightly tighter than the last — start wide, end extreme close-up on product; quick snap zooms on key moments.
• Pacing: deliberately increase cut speed across scenes (scene 1: 4s, scene 2: 3s, scene 3: 2s, final: 1s flash); final scene holds on product.
• Color grading: pumped saturation; brand-coloured elements pushed to max; subtle red/warm vignette to signal urgency.
• Composition: countdown number or timer element visible in corner; product dominant in frame.
• Text overlays: bold countdown numbers each scene ("3…", "2…", "1…"); CTA on final frame ("Available now", "Limited drop", "Shop today").
• Transitions: fast whip cuts, flash frames between countdown moments.
• Energy: builds to a peak — the viewer must feel compelled to act immediately.""",
}


def _frame_jobs_collection():
    return get_db()["storyboard_frame_jobs"]


def _storyboard_jobs_collection():
    return get_db()["storyboard_jobs"]


def _scene_people(scene: dict) -> str:
    from . import brand_brief
    return brand_brief.scene_people_line(scene)


class VideoStoryboardService:

    @staticmethod
    def _decode_brand_image(img_data: str) -> bytes:
        """Extract raw bytes from a base64 data URL or plain base64 string."""
        if img_data.startswith("data:"):
            _, encoded = img_data.split(",", 1)
        else:
            encoded = img_data
        return base64.b64decode(encoded)

    @staticmethod
    async def _generate_scene_frame(
        scene: dict, brand_images: List[str], chained_frame_url: Optional[str] = None
    ) -> Optional[str]:
        """
        Edit the reference brand image for this scene using gpt-image-2 so the frame
        is faithfully grounded in the real brand visual rather than hallucinated.

        chained_frame_url: when a PRIOR scene already established this same subject
        (same reference_image_index — see run_frame_job), pass that scene's own
        generated frame here instead of re-deriving fresh from the original brand
        photo. Each independent edit of the same source photo is its own generative
        draw — same nominal subject, but gpt-image-2 can render a visibly different
        face/outfit/hair each time. Editing forward from the LAST generated frame
        instead compounds the same likeness scene to scene, the standard trick for
        keeping a consistent character across a sequence with a single-image-edit
        model. Falls back to the original brand photo if the chained frame can't be
        downloaded, rather than failing the whole scene over a transient fetch error.
        """
        try:
            ref_idx = scene.get("reference_image_index", 0)
            if not brand_images:
                return None

            ref_idx = max(0, min(ref_idx, len(brand_images) - 1))
            img_bytes: Optional[bytes] = None
            if chained_frame_url:
                try:
                    async with httpx.AsyncClient(timeout=30) as client:
                        resp = await client.get(chained_frame_url)
                        resp.raise_for_status()
                        img_bytes = resp.content
                except Exception as e:
                    print(f"[StoryboardFrame] chained frame fetch failed ({e}), using original brand photo")
            if img_bytes is None:
                img_bytes = VideoStoryboardService._decode_brand_image(brand_images[ref_idx])

            shot = scene.get("shot_type", "").replace("_", " ")
            video_prompt = scene.get("video_prompt", "")
            motion = scene.get("motion", "")
            text = scene.get("text_overlay") or ""
            continuity = scene.get("continuity_note") or ""

            prompt = (
                f"Cinematic storyboard frame, {shot} shot. "
                f"{video_prompt} "
                f"Camera movement: {motion}. "
                + (f"Continuity with the surrounding scenes: {continuity}. " if continuity else "")
                # Drawn onto the finished clip by ffmpeg (video_text_overlay.py), not by the image model.
                + ("The on-screen text is added in editing, so draw NO text, captions, titles or lettering of your own in the "
                "picture, and keep the lower third of the frame calm and uncluttered. " if text else "")
                + "Keep the brand product, colors, and visual identity exactly as shown. "
                "Photorealistic, dramatic lighting. Vertical 9:16 composition."
                # Who any person or hand in the shot is (set on every scene by the script step).
                + _scene_people(scene)
            )

            img_file = BytesIO(img_bytes)
            img_file.name = "reference.png"

            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None,
                lambda: openai_client.images.edit(
                    extra_headers=image_engine.GPT_ONLY,  # video frames must match each other: always GPT
                    image=img_file,
                    model=ai_models.IMAGE_EDIT,
                    prompt=prompt,
                    n=1,
                    size="1024x1536",
                    quality="medium",
                ),
            )
            out_bytes = base64.b64decode(resp.data[0].b64_json)
            url = await upload_bytes(
                out_bytes,
                folder="uri-social/storyboard-frames",
                resource_type="image",
            )
            return url
        except Exception as e:
            print(f"[StoryboardFrame] Scene {scene.get('scene_number')} frame failed: {e}")
            return None

    @staticmethod
    async def create_frame_job(scenes: list, user_id: Optional[str] = None) -> str:
        job_id = uuid.uuid4().hex
        await _frame_jobs_collection().insert_one({
            "job_id": job_id,
            "user_id": user_id,
            "status": "generating",
            "total_scenes": len(scenes),
            "frames": [],
        })
        return job_id

    @staticmethod
    async def run_frame_job(job_id: str, scenes: list, brand_images: List[str] = None) -> None:
        """Background task: generate one frame image per scene, store progressively.

        Scenes are already processed in order (needed for the chaining below, not
        just incidental) — when a later scene shares a reference_image_index with
        an earlier one (the storyboard's own signal that it's the SAME subject —
        see generate_storyboard's continuity rules), its frame is edited forward
        from that earlier scene's own generated frame instead of the raw brand
        photo again, so the same likeness compounds across scenes rather than each
        one being an independent, visually-driftable draw from the same source."""
        col = _frame_jobs_collection()
        brand_images = brand_images or []
        last_frame_by_subject: Dict[int, str] = {}
        for scene in scenes:
            ref_idx = scene.get("reference_image_index", 0)
            # A scene with no frame cannot become a clip at all, so a failed picture gets one more try.
            url = None
            for _attempt in range(2):
                url = await VideoStoryboardService._generate_scene_frame(
                    scene, brand_images, chained_frame_url=last_frame_by_subject.get(ref_idx)
                )
                if url:
                    break
            if url:
                last_frame_by_subject[ref_idx] = url
                await col.update_one(
                    {"job_id": job_id},
                    {"$push": {"frames": {
                        "scene_number": scene.get("scene_number"),
                        "frame_image_url": url,
                    }}},
                )
        await col.update_one({"job_id": job_id}, {"$set": {"status": "complete"}})

    @staticmethod
    async def get_frame_job(job_id: str) -> Optional[Dict]:
        return await _frame_jobs_collection().find_one({"job_id": job_id}, {"_id": 0})

    @staticmethod
    def _brand_image_mime(img_data: str) -> str:
        """Best-effort mime type from a data URL prefix; jpeg default matches
        what _decode_brand_image already assumes for a bare base64 string."""
        if img_data.startswith("data:") and ";base64," in img_data:
            return img_data.split(";base64,", 1)[0][len("data:"):] or "image/jpeg"
        return "image/jpeg"

    @staticmethod
    async def generate_storyboard(
        brand_images: List[str],
        optional_text: Optional[str],
        brand_context: Dict[str, Any],
        target_platform: str = "instagram_reels",
        target_duration_seconds: int = 15,
        video_style: Optional[str] = "clean_commercial",
    ) -> Dict[str, Any]:
        """
        Send brand images + optional creative text to Gemini 3.5 Flash-Lite
        (moved off gpt-5.4 — this call is read-images-then-write-structured-JSON,
        exactly the "simple data extraction" shape Flash-Lite is built for, at
        roughly 1/8th the per-token cost; the actual media generation steps below
        — frame stills, scene animation — are untouched and stay on their own
        models, since Flash-Lite has no image/video output capability at all).
        Returns a structured storyboard JSON dict. Frame images are generated
        separately via the /generate-storyboard-frames background job.
        """
        if not brand_images:
            return {"status": False, "error": "At least one brand image is required."}
        if not _gemini_client:
            return {"status": False, "error": "Storyboard generation is not configured."}

        brand_images = brand_images[:5]
        target_duration_seconds = max(5, min(target_duration_seconds, 60))
        num_scenes = max(1, round(target_duration_seconds / 5))

        brand_colors = brand_context.get("brand_colors") or []
        color_str = ", ".join(str(c) for c in brand_colors[:4]) if brand_colors else ""
        brand_name = brand_context.get("brand_name") or "this brand"
        industry = brand_context.get("industry") or "general"
        region = brand_context.get("region") or ""
        voice = brand_context.get("brand_voice") or ""
        platform_label = target_platform.replace("_", " ").title()

        preamble_lines = [
            f"Brand: {brand_name}",
            f"Industry: {industry}",
            f"Target platform: {platform_label}",
            f"Video length: {target_duration_seconds}s total | {num_scenes} scenes (~5s each)",
            f"Aspect ratio: 9:16 vertical",
        ]
        if color_str:
            preamble_lines.append(f"Brand colors (accents where they make sense — logo, product, packaging, graphics, text; NOT the colour of every scene): {color_str}")
        if voice:
            preamble_lines.append(f"Brand voice: {voice}")
        if region:
            preamble_lines.append(f"Market/region: {region}")
        if optional_text and optional_text.strip():
            preamble_lines.append(f"\nCreative direction from marketer:\n{optional_text.strip()}")
        preamble_lines.append(
            f"\n{len(brand_images)} brand image(s) attached below (indices 0–{len(brand_images) - 1}). "
            "Study each carefully — they define the visual identity.\n"
            f"Generate exactly {num_scenes} scenes totalling {target_duration_seconds}s."
        )

        style_directive = VIDEO_STYLE_DIRECTIVES.get(video_style or "clean_commercial", "")
        system_prompt = _SYSTEM_PROMPT
        if style_directive:
            system_prompt = f"{_SYSTEM_PROMPT}\n\n{style_directive}"

        # Everything from here down — decoding each real uploaded image, building
        # the multimodal request, and the actual model call — is wrapped in ONE
        # try/except. It used to only wrap the generate_content() call itself, which
        # left image decoding (base64.b64decode on whatever the browser actually
        # sent) able to raise unhandled straight through the router with no fail-
        # soft response at all — live-confirmed 2026-09-30: a real attempt against
        # a real uploaded photo produced no POST access-log line whatsoever (only
        # the OPTIONS preflight), meaning the request never got as far as sending
        # ANY response back, unlike a clean model-call failure which does log a
        # normal 400. A malformed/unexpected data URL from a real upload is a much
        # more plausible trigger for that than a network blip on this endpoint
        # specifically. Broadening the guard makes every real failure a logged,
        # clean 400 instead of a request that just vanishes.
        try:
            # Shared Brand Brief: hard rules (avoid topics, banned words, compliance,
            # language), who it's for, what the business offers and what's on now —
            # video scripts used to get only name, industry, region, voice and colours.
            from . import brand_brief
            _platform = brand_brief.video_platform(target_platform)
            brand_context = brand_brief.for_platform(brand_context, _platform)
            _brief = brand_brief.build(brand_context, sections=("rules", "voice", "audience", "offer", "pulse"),
                                       platform=_platform, kind="video")
            if _brief:
                preamble_lines.append("")
                # The brief is about WORDS. video_prompt goes to the video model and must stay
                # plain-English and visual, or rules/promotions get rendered into the footage.
                preamble_lines.append(
                    "The BRAND BRIEF below governs the words people will read or hear — every "
                    "text_overlay — and which ideas the video is built around. Each video_prompt "
                    "stays a plain-English VISUAL description: never write rules, promotions, prices "
                    "or brand copy into a video_prompt."
                )
                preamble_lines.append(_brief)
            preamble_lines.append("")
            preamble_lines.append(brand_brief.visual_branding_rule(brand_context))
            _people = brand_brief.people_look_rule(brand_context)
            if _people:
                preamble_lines.append(_people)
            _visual = brand_brief.video_visual_rules(brand_context, _platform)
            if _visual:
                preamble_lines.append("")
                preamble_lines.append(_visual)
            contents: List[Any] = [genai_types.Part.from_text(text="\n".join(preamble_lines))]

            for i, img_data in enumerate(brand_images):
                contents.append(genai_types.Part.from_text(text=f"Image {i} (use reference_image_index={i}):"))
                img_bytes = VideoStoryboardService._decode_brand_image(img_data)
                mime = VideoStoryboardService._brand_image_mime(img_data)
                contents.append(genai_types.Part.from_bytes(data=img_bytes, mime_type=mime))

            config = genai_types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.7,
                # 3000 was already close to the ceiling for a 6-scene (30s)
                # storyboard once continuity_note/dialogue were added to each
                # scene. Duration now goes up to 60s (12 scenes) — doubled
                # the budget rather than risk the same truncated-JSON failure
                # at the new, larger size.
                max_output_tokens=6000,
                response_mime_type="application/json",
            )

            loop = asyncio.get_running_loop()
            response = await loop.run_in_executor(
                None,
                lambda: _gemini_client.models.generate_content(
                    model=STORYBOARD_MODEL,
                    contents=contents,
                    config=config,
                ),
            )
        except Exception as e:
            print(f"[VideoStoryboardService] storyboard generation error: {type(e).__name__}: {e}", flush=True)
            return {"status": False, "error": "Failed to generate storyboard."}

        raw = (response.text or "").strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)

        try:
            storyboard = json.loads(raw)
        except json.JSONDecodeError as e:
            print(f"Storyboard JSON parse error: {e}\nRaw: {raw[:300]}")
            return {"status": False, "error": "Failed to parse storyboard from model response."}

        # The Playbook's word rules, guaranteed on what viewers read and hear.
        brand_brief.enforce_video_script(storyboard, brand_context)
        # Who the people are, on every scene, so the pictures and clips follow the brief, not a default.
        brand_brief.apply_people_look(storyboard, brand_context)

        return {"status": True, "storyboard": storyboard}

    # ── Job wrapper around generate_storyboard above — this step was a plain
    #    blocking request-response (unlike frame/video generation, already
    #    job_id+background_tasks based), so a refresh while it was still running
    #    lost the in-flight work entirely, with nothing to resume. Same shape as
    #    VideoCreativeService's create_storyboard_job/run_storyboard_job (the
    #    "Describe It" flow's equivalent fix), own Mongo collection since a
    #    storyboard-generation job and a frame-generation job are different
    #    things with different lifetimes. ──

    @staticmethod
    async def create_storyboard_job(user_id: Optional[str] = None) -> str:
        job_id = uuid.uuid4().hex
        await _storyboard_jobs_collection().insert_one({
            "job_id": job_id,
            "user_id": user_id,
            "status": "generating",
            "storyboard": None,
            "error": None,
        })
        return job_id

    @staticmethod
    async def run_storyboard_job(
        job_id: str,
        brand_images: List[str],
        optional_text: Optional[str],
        brand_context: Dict[str, Any],
        target_platform: str = "instagram_reels",
        target_duration_seconds: int = 15,
        video_style: Optional[str] = "clean_commercial",
    ) -> None:
        result = await VideoStoryboardService.generate_storyboard(
            brand_images=brand_images,
            optional_text=optional_text,
            brand_context=brand_context,
            target_platform=target_platform,
            target_duration_seconds=target_duration_seconds,
            video_style=video_style,
        )
        if result.get("status"):
            await _storyboard_jobs_collection().update_one(
                {"job_id": job_id},
                {"$set": {"status": "complete", "storyboard": result["storyboard"]}},
            )
        else:
            await _storyboard_jobs_collection().update_one(
                {"job_id": job_id},
                {"$set": {"status": "failed", "error": result.get("error", "Storyboard generation failed")}},
            )

    @staticmethod
    async def get_storyboard_job(job_id: str) -> Optional[Dict[str, Any]]:
        return await _storyboard_jobs_collection().find_one({"job_id": job_id}, {"_id": 0})
