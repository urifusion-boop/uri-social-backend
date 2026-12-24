"""
The Studio tab: single clips made from words, a photo or references, plus adverts, edits and extensions.

A Studio clip is an ordinary one-scene job on the video engine (video_generation_service), so charging, refunds,
slow clips and restarts work exactly as they do for a storyboard video. What is different lives here: what the
customer may choose, how it is written into the prompt, and what each provider request looks like.

Model names never leave the server: the customer picks what to make, a shape and a quality.
"""
from __future__ import annotations

import re
import subprocess
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.agents.social_media_manager.services import brand_brief

TEXT, IMAGE, REFERENCE, EDIT, EXTEND = "text", "image", "reference", "edit", "extend"
MODES = (TEXT, IMAGE, REFERENCE, EDIT, EXTEND)

WAN_TEXT = "alibaba/wan-3.0/text-to-video"
WAN_IMAGE = "alibaba/wan-3.0/image-to-video"
WAN_REFERENCE = "alibaba/wan-3.0/reference-to-video"
OMNI_EDIT = "google/gemini-omni-flash/v1.2/edit"
OMNI_EXTEND = "google/gemini-omni-flash/v1.2/extend"

# Outcomes only this feature may start. The storyboard endpoint refuses them: its storyboard comes from the
# browser, so a length claimed there could not be trusted for an edit.
OUTCOME_PREFIX = "studio_"
OUTCOMES = {mode: f"{OUTCOME_PREFIX}{mode}" for mode in MODES}
MODEL_FOR_MODE = {TEXT: WAN_TEXT, IMAGE: WAN_IMAGE, REFERENCE: WAN_REFERENCE, EDIT: OMNI_EDIT, EXTEND: OMNI_EXTEND}

MATCH_PHOTO = "match"
SHAPES = ("9:16", "1:1", "16:9", "4:3", "3:4")
# 1080p costs twice as much to make and has no price in video_pricing, so it is not offered.
QUALITIES = ("480p", "720p")
SOUNDS = ("on", "no_music", "off")

MIN_SECONDS, MAX_SECONDS = 3, 15
MAX_EXTEND_SECONDS = 10
MAX_EDIT_SOURCE_SECONDS = 15
MAX_REFERENCES = 10
MAX_JOINED_CLIPS = 10
WORDS_PER_SECOND = 2.5

FAILED_MESSAGE = "This clip could not be made. Any credits taken for it have been returned. Please try again."

AD_STYLES: Dict[str, Dict[str, str]] = {
    "showcase": {"name": "Product showcase", "hint": "Let the details do the talking.",
                 "direction": "Slow, close, beautifully lit shots of the subject and its details. Any speech is a voiceover."},
    "demonstration": {"name": "Demonstration", "hint": "Show how it works, step by step.",
                      "direction": "A presenter uses it for real, handheld phone look, showing one clear step and its result."},
    "unboxing": {"name": "Unboxing", "hint": "Make the first reveal feel special.",
                 "direction": "A presenter opens the package at home and reacts naturally to the first look."},
    "problem_solution": {"name": "Problem and solution", "hint": "A relatable need, then your answer.",
                         "direction": "Open on a relatable everyday problem, then show the subject solving it."},
    "testimonial": {"name": "Presenter story", "hint": "A natural, personal way to introduce it.",
                    "direction": "A presenter talks to the camera like a friend. They introduce it for the business and "
                                 "must never claim to be a real customer or invent results."},
    "vlog": {"name": "Vlog", "hint": "Let it join an everyday moment.",
             "direction": "A handheld day-in-the-life moment where the subject appears naturally."},
}
AD_SUBJECTS = ("product", "service", "idea")


class StudioError(ValueError):
    """Something the customer can fix. The text is shown to them as it is."""


def is_studio_outcome(outcome: str) -> bool:
    return str(outcome or "").startswith(OUTCOME_PREFIX)


def options() -> Dict[str, Any]:
    """What the screen may offer, so the choices live in one place."""
    return {
        "shapes": list(SHAPES), "qualities": list(QUALITIES), "sounds": list(SOUNDS),
        "min_seconds": MIN_SECONDS, "max_seconds": MAX_SECONDS, "max_extend_seconds": MAX_EXTEND_SECONDS,
        "max_edit_seconds": MAX_EDIT_SOURCE_SECONDS, "max_references": MAX_REFERENCES,
        "max_joined_clips": MAX_JOINED_CLIPS, "words_per_second": WORDS_PER_SECOND,
        "ad_styles": [{"key": k, "name": v["name"], "hint": v["hint"]} for k, v in AD_STYLES.items()],
    }


def own_media(url: str, what: str = "file") -> str:
    """The URL if it is in our own storage. The server downloads these, so it must never be sent elsewhere."""
    from app.utils.s3_upload import key_from_public_url
    if not key_from_public_url(url or ""):
        raise StudioError(f"Please upload the {what} again.")
    return url


def words_that_fit(seconds: int) -> int:
    return max(1, int((seconds - 1) * WORDS_PER_SECOND))


def check_speech(line: str, seconds: int) -> None:
    said, room = len((line or "").split()), words_that_fit(seconds)
    if said > room:
        raise StudioError(f"That is {said} spoken words, but about {room} fit in {seconds} seconds. "
                          "Shorten the words or choose a longer clip.")


def build_prompt(prompt: str, *, spoken: str = "", on_camera: bool = True, sound: str = "on",
                 references: Optional[List[Dict[str, str]]] = None, people: str = "") -> str:
    """The customer's words, plus what the model must be told about their references, people and sound."""
    from app.agents.social_media_manager.services.video_generation_service import with_spoken_line

    parts = [(prompt or "").strip()]
    for i, ref in enumerate(references or [], start=1):
        role, name = ref.get("role") or "reference", (ref.get("name") or "").strip()
        described = f" ({name})" if name else ""
        parts.append({
            "character": f"Image {i} is the person{described}: keep exactly the same face, hair, skin tone and build.",
            "location": f"Image {i} is the place{described}: set the scene there.",
            "product": f"Image {i} is the real product{described}: keep its shape, colours, label and proportions exactly.",
        }.get(role, f"Image {i} is a reference{described}: keep what it shows looking the same."))
    if people:
        parts.append(f"Unless the description above says otherwise, any people shown are {people}.")
    text = " ".join(p for p in parts if p)
    if (spoken or "").strip() and sound != "off":
        text = with_spoken_line(text, spoken, on_camera=on_camera)
    if sound == "no_music":
        text += " Natural sound only, with no background music."
    return text


def scene(mode: str, prompt: str, seconds: int, *, shape: str = "9:16", quality: str = "720p", sound: str = "on",
          image_url: str = "", reference_urls: Optional[List[str]] = None, video_url: str = "") -> Dict[str, Any]:
    """The one scene of a Studio job. Everything needed to render it is in here, so a restart can carry on."""
    return {
        "scene_number": 1, "duration_seconds": seconds, "video_prompt": prompt,
        "studio": {"mode": mode, "shape": shape, "quality": quality, "sound": sound, "image_url": image_url,
                   "reference_urls": list(reference_urls or []), "video_url": video_url},
    }


def build_arguments(scene_: Dict[str, Any], model: str) -> tuple[Dict[str, Any], int]:
    """The provider request for a Studio scene, and the seconds it will make."""
    studio = scene_.get("studio") or {}
    seconds, prompt = int(scene_["duration_seconds"]), scene_["video_prompt"]
    if model == OMNI_EDIT:
        return {"prompt": prompt, "video_url": studio["video_url"], "resolution": "720p"}, seconds
    if model == OMNI_EXTEND:
        return {"prompt": prompt, "video_url": studio["video_url"], "duration": seconds, "resolution": "720p"}, seconds
    arguments: Dict[str, Any] = {
        "prompt": prompt, "duration": seconds, "resolution": studio["quality"],
        "aspect_ratio": "adaptive" if studio["shape"] == MATCH_PHOTO else studio["shape"],
        "audio": studio["sound"] != "off",
    }
    if model == WAN_IMAGE:
        arguments["start_image_url"] = studio["image_url"]
    elif model == WAN_REFERENCE:
        arguments["reference_image_urls"] = studio["reference_urls"]
    return arguments, seconds


# ── Extending: some providers return only the new part, some the whole video ─────────────────────────────────

def is_only_the_new_part(result_seconds: float, source_seconds: float, added_seconds: float) -> bool:
    return abs(result_seconds - added_seconds) < abs(result_seconds - (source_seconds + added_seconds))


def probe(path_or_url: str) -> Dict[str, float]:
    """Length and size of a video. Raises StudioError when it cannot be read as one."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height:format=duration", "-of", "default=noprint_wrappers=1", path_or_url],
            capture_output=True, text=True, timeout=60).stdout
        found = dict(re.findall(r"^(width|height|duration)=([\d.]+)$", out, re.M))
        return {"seconds": float(found["duration"]), "width": int(found["width"]), "height": int(found["height"])}
    except (KeyError, ValueError, subprocess.TimeoutExpired, OSError):
        raise StudioError("That video could not be read. Please try an MP4 or MOV file.")


async def whole_video(clip_path: str, source_url: str, added_seconds: float) -> Optional[str]:
    """After an extension: our URL of source + new part joined, or None when the provider already sent it whole."""
    import asyncio
    from app.agents.social_media_manager.services.video_merge_service import VideoMergeService
    from app.utils.s3_upload import upload_file_path

    try:
        made, source = await asyncio.gather(asyncio.to_thread(probe, clip_path), asyncio.to_thread(probe, source_url))
        if not is_only_the_new_part(made["seconds"], source["seconds"], added_seconds):
            return None
        new_part = await upload_file_path(clip_path, folder="uri-social/generated-videos", resource_type="video")
        return await VideoMergeService.merge_clips([source_url, new_part], keep_shape=True)
    except Exception as e:
        # The new part is made and paid for: hand it over on its own rather than lose it.
        print(f"[VideoStudio] could not join an extension to its video: {type(e).__name__}: {e}", flush=True)
        return None


# ── Adverts: a script to review before anything is paid for ──────────────────────────────────────────────────

class AdPlan(BaseModel):
    title: str = Field(description="A short name for the advert, at most 6 words.")
    scene: str = Field(description="What is seen, in one continuous shot: subject, setting, action, camera, light. 50-90 words.")
    spoken_line: str = Field(description="The exact words spoken, ending with the call to action. No stage directions.")
    on_camera: bool = Field(description="True when a presenter says the line on camera, false for a voiceover.")


def plan_messages(brief: str, subject: str, style: str, seconds: int, brand: Optional[dict],
                  business_name: str = "", references: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, str]]:
    chosen = AD_STYLES[style]
    refs = "; ".join(f"{r.get('role')}: {r.get('name') or 'photo supplied'}" for r in references or []) or "none"
    system = (
        "You write short vertical video adverts for African businesses. The advert is ONE continuous shot.\n"
        f"Style: {chosen['name']}. {chosen['direction']}\n"
        f"The spoken line must be at most {words_that_fit(seconds)} words so it fits {seconds} seconds at a natural pace.\n"
        "Use only facts given below. Never invent prices, offers, results, statistics, reviews or guarantees.\n"
        "Do not ask for any text, captions or logos in the picture; they are added later.\n"
        f"People are {brand_brief.market_people(brand)}, unless the owner describes someone else."
    )
    user = f"What it promotes: a {subject}.\nThe owner's direction: {brief}\nReference photos: {refs}"
    if business_name:
        user += f"\nBusiness name: {business_name}"
    playbook = brand_brief.build(brand, sections=("rules", "voice", "offer"), kind="video")
    return [{"role": "system", "content": system}, {"role": "user", "content": f"{user}\n\n{playbook}".strip()}]


async def plan_advert(brief: str, subject: str, style: str, seconds: int, brand: Optional[dict],
                      business_name: str = "", references: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    from app.core import ai_models
    from app.services.AIService import AIService

    if subject not in AD_SUBJECTS or style not in AD_STYLES:
        raise StudioError("Please choose what you are promoting and a style.")
    request = AIService.build_ai_model(
        model=ai_models.WRITER, temperature=0.7,
        messages=plan_messages(brief, subject, style, seconds, brand, business_name, references))
    completion = await AIService.structured_chat_completion(request, response_model=AdPlan)
    if isinstance(completion, dict):
        raise RuntimeError(f"advert plan failed: {completion.get('error')}")
    plan: Optional[AdPlan] = completion.choices[0].message.parsed
    if not plan or not plan.scene.strip():
        raise RuntimeError("advert plan came back empty")
    line = brand_brief.enforce(" ".join(plan.spoken_line.split()), brand, append_cta=False)
    # A line that runs over gets a longer clip where there is room; the customer sees both before paying.
    needed = int(-(-len(line.split()) // WORDS_PER_SECOND)) + 1
    return {"title": plan.title.strip()[:80], "scene": plan.scene.strip(), "spoken_line": line,
            "on_camera": plan.on_camera, "seconds": min(MAX_SECONDS, max(seconds, needed))}


# ── What the customer sees of a job ──────────────────────────────────────────────────────────────────────────

def public_job(job: Dict[str, Any], billing: Optional[dict] = None) -> Dict[str, Any]:
    """A Studio job without provider names, costs or raw errors."""
    clip = (job.get("clips") or [{}])[0]
    video_url, state = clip.get("video_url"), job.get("status")
    if video_url:
        status = "ready"
    elif state == "failed" or (state == "complete" and not clip.get("pending")) or (clip.get("error") and not clip.get("pending")):
        status = "failed"
    else:
        status = "making"
    from app.services import fal_errors
    error = None
    if status == "failed":
        error = fal_errors.JOB_MESSAGE if (job.get("error_code") or clip.get("error_code")) else FAILED_MESSAGE
    about = job.get("studio") or {}
    created = job.get("created_at")
    return {
        "job_id": job.get("job_id"), "status": status, "video_url": video_url, "error": error,
        "slow": bool(clip.get("pending")), "title": about.get("title") or "", "kind": about.get("kind") or "clip",
        "mode": about.get("mode"), "seconds": about.get("seconds"), "shape": about.get("shape"),
        "use_logo": bool(about.get("use_logo")),
        "created_at": created.isoformat() + "Z" if hasattr(created, "isoformat") else created, "billing": billing,
    }
