"""
The Studio tab of the video section, under /social-media/video-studio.

  GET  /options             what the screen may offer
  POST /quote, /clips       price a clip, make a clip (one job on the video engine)
  GET  /clips, /clips/{id}  recent clips, one clip
  POST /upload, /transcribe a photo or video; a voice note into words
  POST /finish              join clips in order, with the brand's logo if wanted
  POST /adverts/plan        a script to review before paying
  GET/POST/DELETE /assets   saved characters and locations
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field

from app.agents.social_media_manager.services import brand_brief
from app.agents.social_media_manager.services import video_generation_billing as billing
from app.agents.social_media_manager.services import video_generation_service as vgs
from app.agents.social_media_manager.services import video_studio_assets as assets
from app.agents.social_media_manager.services import video_studio_service as studio
from app.agents.social_media_manager.services.video_pricing import PricingError
from app.dependencies import get_active_brand_context, get_db_dependency
from app.domain.responses.uri_response import UriResponse

router = APIRouter(prefix="/video-studio", tags=["Video Studio"])

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_VIDEO_BYTES = 100 * 1024 * 1024
MAX_VOICE_BYTES = 10 * 1024 * 1024
_CHUNK = 1024 * 1024


class Reference(BaseModel):
    url: str
    role: Literal["product", "reference"] = "reference"


class ClipRequest(BaseModel):
    mode: Literal["text", "image", "reference", "edit", "extend"] = "text"
    kind: Literal["clip", "advert"] = "clip"
    title: str = Field("", max_length=80)
    prompt: str = Field("", max_length=3000)
    seconds: int = Field(5, ge=studio.MIN_SECONDS, le=studio.MAX_SECONDS)
    shape: Literal["9:16", "1:1", "16:9", "4:3", "3:4", "match"] = "9:16"
    quality: Literal["480p", "720p"] = "720p"
    sound: Literal["on", "no_music", "off"] = "on"
    image_url: str = ""
    video_url: str = ""
    references: List[Reference] = Field(default_factory=list, max_length=studio.MAX_REFERENCES)
    asset_ids: List[str] = Field(default_factory=list, max_length=4)
    spoken_line: str = Field("", max_length=600)
    on_camera: bool = False
    use_logo: bool = False


class PlanRequest(BaseModel):
    brief: str = Field(..., min_length=3, max_length=2000)
    subject: Literal["product", "service", "idea"] = "product"
    style: str = "showcase"
    seconds: int = Field(10, ge=5, le=studio.MAX_SECONDS)
    business_name: str = Field("", max_length=80)
    has_product_photo: bool = False
    asset_ids: List[str] = Field(default_factory=list, max_length=4)


class FinishRequest(BaseModel):
    job_ids: List[str] = Field(..., min_length=1, max_length=studio.MAX_JOINED_CLIPS)
    use_logo: bool = False


class AssetRequest(BaseModel):
    kind: Literal["character", "location"]
    name: str = Field(..., min_length=1, max_length=60)
    description: str = Field("", max_length=600)
    image_url: str = ""


async def _brand(ctx: dict, db) -> Dict[str, Any]:
    from app.agents.social_media_manager.routers.complete_social_manager import _video_brand_context
    return await _video_brand_context(ctx, db)


def _declined(e: billing.BillingDeclined) -> JSONResponse:
    return JSONResponse(status_code=402, content={
        "status": False, "responseCode": 402, "responseMessage": e.message, "responseData": e.details})


async def _prepare(request: ClipRequest, ctx: dict, brand: Dict[str, Any]) -> tuple[Dict[str, Any], str]:
    """The scene and outcome for a request. Everything that could be refused is refused here, before charging."""
    mode, seconds, shape = request.mode, request.seconds, request.shape
    if not request.prompt.strip() and mode != studio.IMAGE:
        raise studio.StudioError("Please describe what you want first.")

    if mode in (studio.EDIT, studio.EXTEND):
        video_url = studio.own_media(request.video_url, "video")
        if mode == studio.EDIT:
            # Charged by the video's real length, measured here, never by what the browser says.
            length = (await asyncio.to_thread(studio.probe, video_url))["seconds"]
            if length > studio.MAX_EDIT_SOURCE_SECONDS + 0.5:
                raise studio.StudioError(f"You can edit videos up to {studio.MAX_EDIT_SOURCE_SECONDS} seconds long. "
                                         f"This one is {round(length)} seconds.")
            seconds = max(1, min(studio.MAX_EDIT_SOURCE_SECONDS, round(length + 0.49)))
        elif seconds > studio.MAX_EXTEND_SECONDS:
            raise studio.StudioError(f"You can add up to {studio.MAX_EXTEND_SECONDS} seconds at a time.")
        return studio.scene(mode, request.prompt.strip(), seconds, video_url=video_url), studio.OUTCOMES[mode]

    if request.sound != "off":
        studio.check_speech(request.spoken_line, seconds)
    references = [{"url": studio.own_media(r.url, "photo"), "role": r.role, "name": ""} for r in request.references]
    if request.asset_ids:
        saved = await assets.ready(ctx["brand_id"], request.asset_ids)
        if len(saved) != len(set(request.asset_ids)):
            raise studio.StudioError("One of the saved characters or locations is not available. Please pick it again.")
        references += [{"url": a["image_url"], "role": a["kind"], "name": a["name"]} for a in saved]
    if len(references) > studio.MAX_REFERENCES:
        raise studio.StudioError(f"You can use up to {studio.MAX_REFERENCES} pictures in one clip.")

    image_url = ""
    if mode == studio.IMAGE:
        if references:
            raise studio.StudioError("To use characters, locations or several photos, switch to Reference.")
        image_url = studio.own_media(request.image_url, "photo")
    elif references:
        mode = studio.REFERENCE       # words plus a saved character is a reference clip
    elif mode == studio.REFERENCE:
        raise studio.StudioError("Please add at least one photo, character or location.")
    if mode == studio.TEXT and shape == studio.MATCH_PHOTO:
        shape = "9:16"

    prompt = studio.build_prompt(
        request.prompt or "Bring this photo to life with gentle, natural movement.",
        spoken=request.spoken_line, on_camera=request.on_camera, sound=request.sound, references=references,
        people="" if mode == studio.IMAGE else brand_brief.market_people(brand))
    return studio.scene(mode, prompt, seconds, shape=shape, quality=request.quality, sound=request.sound,
                        image_url=image_url, reference_urls=[r["url"] for r in references]), studio.OUTCOMES[mode]


@router.get("/options")
async def get_options(ctx: dict = Depends(get_active_brand_context)):
    data = studio.options()
    data["draw_credits"] = assets.DRAW_CREDITS if billing.mode() == "on" else 0
    return UriResponse.get_single_data_response("studio_options", data)


class QuoteRequest(BaseModel):
    mode: Literal["text", "image", "reference", "edit", "extend"] = "text"
    seconds: int = Field(5, ge=1, le=studio.MAX_SECONDS)


@router.post("/quote")
async def quote(request: QuoteRequest, ctx: dict = Depends(get_active_brand_context)):
    """The price to show on the button. An edit is priced again from the video's measured length when it starts."""
    storyboard = {"scenes": [{"duration_seconds": request.seconds}]}
    return UriResponse.get_single_data_response(
        "studio_quote", await billing.quote(ctx["user_id"], storyboard, studio.OUTCOMES[request.mode]))


@router.post("/clips")
async def make_clip(
    request: ClipRequest,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    user_id = ctx["user_id"]
    try:
        scene, outcome = await _prepare(request, ctx, await _brand(ctx, db))
        storyboard = {"scenes": [scene]}
        started = await billing.start(user_id, storyboard, outcome, "", idempotency_key)
    except (studio.StudioError, PricingError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except billing.BillingDeclined as e:
        return _declined(e)

    job_id = started["job_id"]
    if started["existing"]:
        job = await vgs.get_job(job_id) or {"job_id": job_id, "status": "queued"}
        return UriResponse.get_single_data_response("studio_clip", studio.public_job(job, started["billing"]))

    about = {"title": request.title.strip() or request.prompt.strip()[:80], "kind": request.kind, "mode": request.mode,
             "seconds": scene["duration_seconds"], "shape": scene["studio"]["shape"], "use_logo": request.use_logo}
    created = datetime.utcnow()
    try:
        await vgs.VideoGenerationService.create_job(
            storyboard, outcome, job_id=job_id, user_id=user_id, billing=started["billing"])
        await vgs._jobs_collection().update_one(
            {"job_id": job_id}, {"$set": {"studio": about, "brand_id": ctx["brand_id"], "created_at": created}})
    except Exception:
        await billing.settle(job_id, job={"total_scenes": 1, "clips": []})
        raise
    background_tasks.add_task(vgs.VideoGenerationService.run_job_and_settle, job_id, storyboard, [], outcome)
    return UriResponse.get_single_data_response("studio_clip", studio.public_job(
        {"job_id": job_id, "status": "queued", "studio": about, "created_at": created}, started["billing"]))


def _mine(ctx: dict) -> Dict[str, Any]:
    return {"brand_id": ctx["brand_id"], "studio": {"$exists": True}}


@router.get("/clips")
async def recent_clips(ctx: dict = Depends(get_active_brand_context)):
    jobs = await vgs._jobs_collection().find(_mine(ctx), {"_id": 0, "resume": 0}).sort("created_at", -1).to_list(length=24)
    return UriResponse.get_single_data_response("studio_clips", {"clips": [studio.public_job(j) for j in jobs]})


@router.get("/clips/{job_id}")
async def one_clip(job_id: str, ctx: dict = Depends(get_active_brand_context)):
    job = await vgs._jobs_collection().find_one({**_mine(ctx), "job_id": job_id}, {"_id": 0, "resume": 0})
    if not job:
        raise HTTPException(status_code=404, detail="That clip was not found.")
    return UriResponse.get_single_data_response("studio_clip", studio.public_job(job, await billing.for_job(job_id)))


async def _to_temp(file: UploadFile, limit: int, suffix: str = "") -> str:
    """Stream an upload to disk, refusing it as soon as it passes `limit`. The caller deletes the file."""
    fd, path = tempfile.mkstemp(suffix=suffix)
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while chunk := await file.read(_CHUNK):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(status_code=413, detail=f"That file is over {limit // (1024 * 1024)} MB.")
                out.write(chunk)
        if not size:
            raise HTTPException(status_code=400, detail="That file is empty.")
        return path
    except BaseException:
        os.unlink(path)
        raise


def _kind_of(head: bytes) -> Optional[str]:
    if head.startswith((b"\x89PNG", b"\xff\xd8\xff")) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
        return "image"
    if head[4:8] == b"ftyp" and head[8:12] not in (b"heic", b"heix", b"mif1", b"avif", b"msf1"):
        return "video"
    return None


@router.post("/upload")
async def upload(file: UploadFile = File(...), ctx: dict = Depends(get_active_brand_context)):
    from app.utils.s3_upload import upload_file_path

    path = await _to_temp(file, MAX_VIDEO_BYTES)
    try:
        with open(path, "rb") as f:
            kind = _kind_of(f.read(16))
        if kind is None:
            raise HTTPException(status_code=400, detail="Please use a JPG, PNG or WEBP photo, or an MP4 or MOV video.")
        if kind == "image" and os.path.getsize(path) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="That photo is over 10 MB.")
        details: Dict[str, Any] = {"kind": kind}
        if kind == "video":
            try:
                details["seconds"] = round((await asyncio.to_thread(studio.probe, path))["seconds"], 1)
            except studio.StudioError as e:
                raise HTTPException(status_code=400, detail=str(e))
        details["url"] = await upload_file_path(path, folder="uri-social/studio-uploads", resource_type=kind)
        return UriResponse.get_single_data_response("studio_upload", details)
    finally:
        os.unlink(path)


_VOICE_SUFFIX = {"audio/webm": ".webm", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/mpeg": ".mp3",
                 "audio/ogg": ".ogg", "audio/wav": ".wav", "audio/x-wav": ".wav"}


@router.post("/transcribe")
async def transcribe(audio: UploadFile = File(...), ctx: dict = Depends(get_active_brand_context)):
    """A voice note into words, for the prompt box. Nothing is kept."""
    from app.services.AIService import client

    suffix = _VOICE_SUFFIX.get((audio.content_type or "").split(";")[0].strip().lower())
    if not suffix:
        raise HTTPException(status_code=400, detail="That recording could not be read. Please try again.")
    path = await _to_temp(audio, MAX_VOICE_BYTES, suffix)

    def listen() -> str:
        with open(path, "rb") as f:
            return client.audio.transcriptions.create(model="whisper-1", file=f).text or ""

    try:
        text = (await asyncio.to_thread(listen)).strip()
    except Exception as e:
        print(f"[VideoStudio] voice note failed: {type(e).__name__}: {e}", flush=True)
        raise HTTPException(status_code=502, detail="We could not turn that into words. Please try again or type it.")
    finally:
        os.unlink(path)
    if not text:
        raise HTTPException(status_code=400, detail="We could not hear any words. Please try again.")
    return UriResponse.get_single_data_response("voice_note", {"text": text})


@router.post("/finish")
async def finish(request: FinishRequest, db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                 ctx: dict = Depends(get_active_brand_context)):
    """One video from these clips, in this order. A single clip without a logo is returned as it is."""
    from app.agents.social_media_manager.services.video_logo_overlay import logo_from_brand_context
    from app.agents.social_media_manager.services.video_merge_service import VideoMergeError, VideoMergeService

    jobs = await vgs._jobs_collection().find({**_mine(ctx), "job_id": {"$in": request.job_ids}}).to_list(length=50)
    urls_by_id = {j["job_id"]: studio.public_job(j)["video_url"] for j in jobs}
    urls = [urls_by_id.get(i) for i in request.job_ids]
    if not all(urls):
        raise HTTPException(status_code=400, detail="One of these clips is not ready yet.")
    logo = logo_from_brand_context(await _brand(ctx, db)) if request.use_logo else None
    if len(urls) == 1 and not logo:
        return UriResponse.get_single_data_response("studio_video", {"video_url": urls[0]})
    try:
        video_url = await VideoMergeService.merge_clips(urls, logo=logo, keep_shape=True)
    except (VideoMergeError, subprocess.CalledProcessError) as e:
        print(f"[VideoStudio] joining {request.job_ids} failed: {e}", flush=True)
        raise HTTPException(status_code=502, detail="The video could not be put together. Please try again.")
    return UriResponse.get_single_data_response("studio_video", {"video_url": video_url})


@router.post("/adverts/plan")
async def plan_advert(request: PlanRequest, db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                      ctx: dict = Depends(get_active_brand_context)):
    saved = await assets.ready(ctx["brand_id"], request.asset_ids) if request.asset_ids else []
    references = ([{"role": "product"}] if request.has_product_photo else []) + [
        {"role": a["kind"], "name": f"{a['name']}. {a.get('description') or ''}".strip()} for a in saved]
    try:
        plan = await studio.plan_advert(request.brief, request.subject, request.style, request.seconds,
                                        await _brand(ctx, db), request.business_name, references)
    except studio.StudioError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        print(f"[VideoStudio] advert plan failed: {type(e).__name__}: {e}", flush=True)
        raise HTTPException(status_code=502, detail="The advert script could not be written. Please try again.")
    return UriResponse.get_single_data_response("advert_plan", plan)


@router.get("/assets")
async def list_assets(ctx: dict = Depends(get_active_brand_context)):
    return UriResponse.get_single_data_response("studio_assets", {"assets": await assets.list_saved(ctx["brand_id"])})


@router.post("/assets")
async def add_asset(
    request: AssetRequest,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    """Save an uploaded photo (free), or draw one from the description."""
    user_id, brand_id = ctx["user_id"], ctx["brand_id"]
    name, description = request.name.strip(), request.description.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Please give it a name.")
    if await assets.is_full(brand_id):
        raise HTTPException(status_code=400, detail=f"You can save up to {assets.MAX_SAVED}. Please delete one first.")
    if request.image_url:
        try:
            url = studio.own_media(request.image_url, "photo")
        except studio.StudioError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return UriResponse.get_single_data_response(
            "studio_asset", await assets.save(user_id, brand_id, request.kind, name, description, url))
    if len(description) < 3:
        raise HTTPException(status_code=400, detail="Add a photo, or describe what it should look like.")
    brand = await _brand(ctx, db)
    try:
        started = await assets.charge(user_id, idempotency_key)
    except billing.BillingDeclined as e:
        return _declined(e)
    if started["existing"]:
        existing = await assets.find(brand_id, started["job_id"])
        if existing:
            return UriResponse.get_single_data_response("studio_asset", existing)
        raise HTTPException(status_code=409, detail="That is already being made. Please refresh.")
    try:
        saved = await assets.save(user_id, brand_id, request.kind, name, description, asset_id=started["job_id"])
    except Exception:
        await billing.settle(started["job_id"], job={"total_scenes": 1, "clips": []})
        raise
    background_tasks.add_task(assets.draw, started["job_id"], request.kind, description, brand)
    return UriResponse.get_single_data_response("studio_asset", saved)


@router.delete("/assets/{asset_id}")
async def delete_asset(asset_id: str, ctx: dict = Depends(get_active_brand_context)):
    if not await assets.delete(ctx["brand_id"], asset_id):
        raise HTTPException(status_code=404, detail="That was not found.")
    return UriResponse.get_single_data_response("studio_asset", {"deleted": True})
