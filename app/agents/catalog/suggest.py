"""Jane suggests tags and attributes for a product the vendor is uploading, from its name, category,
description and photo. The vendor accepts or edits them. This is what makes same-purpose matching
sharp (catalog/embeddings.py) without the vendor having to think of every keyword a customer might
use. Best-effort: any failure returns empty suggestions, never an error the upload form must handle."""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel

from app.core import ai_models
from app.services.AIService import AIService


class _Attr(BaseModel):
    name: str
    value: str


class _Suggestion(BaseModel):
    tags: list[str]
    attributes: list[_Attr]


class _Labels(BaseModel):
    labels: list[str]


_SYSTEM = (
    "You help a Nigerian small business tag a product so its chat assistant can match it to what "
    "customers ask for. From the product's name, category, description and photo, return two things.\n"
    "- tags: 4 to 10 short lowercase keywords for what it is and what it is for: its purpose, who it "
    "suits, key features, in the words a customer would use (for example 'moisturiser', 'for dry "
    "skin', 'unisex', 'waterproof', 'gift'). No brand names unless the brand is part of the product, "
    "no prices, nothing you cannot tell from what you are given.\n"
    "- attributes: up to 8 name and value specifics that the name, description or photo actually show, "
    "for example material: leather, colour: black, size: 200ml, scent: aloe. Never invent one; leave "
    "it out if you are not sure. Keep names and values short."
)


def _clean_tags(raw: list[str]) -> list[str]:
    out: list[str] = []
    for t in raw or []:
        t = (t or "").strip().lower()[:40]
        if t and t not in out:
            out.append(t)
    return out[:12]


def _clean_attrs(raw: list) -> dict[str, str]:
    out: dict[str, str] = {}
    seen = set()
    for a in raw or []:
        name, value = (a.name or "").strip()[:40], (a.value or "").strip()[:120]
        if name and value and name.lower() not in seen:
            seen.add(name.lower())
            out[name] = value
        if len(out) >= 12:
            break
    return out


_LABEL_SYSTEM = (
    "You label a product's photos so a chat assistant can send the exact one a customer asks for "
    "('do you have it in silver?', 'show me the back'). You get the product's name and category and "
    "its photos in order. Return one short label per photo, in the same order, saying what sets THAT "
    "photo apart from the others for a shopper: usually the colour or design it shows ('gold', "
    "'silver', 'red'), otherwise the view ('back view', 'close-up', 'on the wrist'). Use the plain "
    "word a customer would say, lowercase, 1 to 3 words. When photos differ mainly by colour, give "
    "each its colour. If a photo shows nothing distinct, label it 'main'. Never invent a colour you "
    "cannot see. Return exactly one label for each photo given."
)


def _clean_labels(raw: list[str], count: int) -> dict:
    """{"0": "gold", "1": "silver"} aligned to the photos, labels the model was unsure of dropped."""
    out: dict = {}
    for i, label in enumerate(raw or []):
        if i >= count:
            break
        label = (label or "").strip().lower()[:60]
        if label and label not in ("main", "none", "n/a", "unknown", ""):
            out[str(i)] = label
    return out


async def suggest_image_labels(name: str, category: str, image_urls: list[str]) -> dict:
    """{"labels": {"0": "gold", "1": "silver"}} for a product's photos, so Jane can send the colour or
    design a customer asks for. Best-effort: empty when there's nothing to go on or the model is
    unavailable, so the upload form simply shows no suggestions."""
    urls = [u for u in (image_urls or []) if str(u).startswith(("http://", "https://"))][:10]
    if not (name or "").strip() or len(urls) < 2:        # one photo needs no distinguishing label
        return {"labels": {}}
    facts = f"Name: {(name or '').strip()}\nCategory: {(category or '').strip() or '(none)'}\nPhotos: {len(urls)}, in order."
    content: list[dict] = [{"type": "text", "text": facts + "\n\nLabel each photo."}]
    for u in urls:
        content.append({"type": "image_url", "image_url": {"url": u, "detail": "low"}})
    try:
        req = AIService.build_ai_model(
            model=ai_models.SMALL,
            messages=[{"role": "system", "content": _LABEL_SYSTEM}, {"role": "user", "content": content}],
            temperature=0.2,
        )
        completion = await AIService.structured_chat_completion(req, response_model=_Labels)
        if isinstance(completion, dict) and "error" in completion:
            return {"labels": {}}
        choice = completion.choices[0]
        if getattr(choice.message, "refusal", None) or not choice.message.parsed:
            return {"labels": {}}
        parsed = choice.message.parsed
    except Exception as e:
        print(f"[catalog] image-label suggestion failed: {e}", flush=True)
        return {"labels": {}}
    return {"labels": _clean_labels(parsed.labels, len(urls))}


async def suggest_attributes(name: str, description: str = "", category: str = "",
                             image_url: Optional[str] = None) -> dict:
    """{"tags": [...], "attributes": {name: value}} for a product. Empty when there's nothing to go on
    or the model is unavailable, so the form just shows no suggestions rather than breaking."""
    name = (name or "").strip()
    if not name:
        return {"tags": [], "attributes": {}}
    facts = (f"Name: {name}\nCategory: {(category or '').strip() or '(none)'}\n"
             f"Description: {(description or '').strip() or '(none)'}")
    content: list[dict] = [{"type": "text", "text": facts + "\n\nSuggest tags and attributes."}]
    if image_url and str(image_url).startswith(("http://", "https://")):
        content.append({"type": "image_url", "image_url": {"url": image_url, "detail": "low"}})
    try:
        req = AIService.build_ai_model(
            model=ai_models.SMALL,
            messages=[{"role": "system", "content": _SYSTEM}, {"role": "user", "content": content}],
            temperature=0.2,
        )
        completion = await AIService.structured_chat_completion(req, response_model=_Suggestion)
        if isinstance(completion, dict) and "error" in completion:
            return {"tags": [], "attributes": {}}
        choice = completion.choices[0]
        if getattr(choice.message, "refusal", None) or not choice.message.parsed:
            return {"tags": [], "attributes": {}}
        parsed = choice.message.parsed
    except Exception as e:
        print(f"[catalog] attribute suggestion failed: {e}", flush=True)
        return {"tags": [], "attributes": {}}
    return {"tags": _clean_tags(parsed.tags), "attributes": _clean_attrs(parsed.attributes)}
