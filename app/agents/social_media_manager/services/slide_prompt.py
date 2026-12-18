"""What a carousel slide's picture is told to show.

The slide loops used to send f"{seed}. This slide: {headline} {body}" as the picture's content. Image
models print what they are given, so slides came out with "This slide: Keep Enquiries Moving" on them,
"URI.." (the seed's own full stop plus ". This slide"), and the whole carousel's idea as every slide's
headline instead of the slide's own. Here the slide's words are named as the words to show, and the
carousel's idea is marked as background that must not be written on the picture.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional


def _clean(text: Any) -> str:
    text = " ".join(str(text or "").split())
    text = re.sub(r"\s*[—–]\s*", ", ", text)           # no dashes on pictures
    text = re.sub(r"([.!?,;:])\1+", r"\1", text)        # "URI.." -> "URI."
    return text.strip()


def slide_text(slide: Optional[Dict[str, Any]]) -> str:
    """The slide's own words: headline, then body."""
    slide = slide or {}
    return " ".join(p for p in (_clean(slide.get("headline")), _clean(slide.get("body"))) if p)


def slide_seed(seed: Any, slide: Optional[Dict[str, Any]]) -> str:
    """The content block for one slide's picture."""
    slide = slide or {}
    headline, body = _clean(slide.get("headline")), _clean(slide.get("body"))
    topic = _clean(seed).rstrip(" .")
    parts = []
    if headline:
        parts.append(f'Headline on this slide (write exactly this, as the main text): "{headline}"')
    if body:
        parts.append(f'Supporting line on this slide (optional, shorter is better): "{body}"')
    if topic:
        parts.append("What the whole carousel is about, for context only. Do NOT write this text on the "
                     f"picture: {topic}.")
    return "\n".join(parts) or topic
