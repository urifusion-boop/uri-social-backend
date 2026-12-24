"""Reading the words drawn on a post's picture, exactly as drawn, and checking a text edit really landed.

Live-reported 23 Dec 2026 (prod, Macariusville): the picture said "www.macsriusvilledates.com", but the reader
returned the correct spelling, so the owner saw nothing to fix. On 24 Dec, correcting one letter of a website
through Edit Image left the old spelling in the new picture: the edit model redraws what it sees unless told
exactly which letters change. So the edit is told the changes, and the new picture is read back to check them."""
from __future__ import annotations

import asyncio
import difflib
import re

from app.core import ai_models

PROMPT = (
    "Copy out the design text on this image: every headline, sentence, call to action, price, date, phone number, "
    "website and handle that is part of the post's design.\n"
    "- Copy it EXACTLY as it is drawn, letter for letter. Keep every spelling mistake, wrong letter, missing letter "
    "and odd capital just as it appears. Never correct, complete or improve anything: the owner needs to see the "
    "mistakes to fix them.\n"
    "- One line of the design per line, top to bottom, left to right. Miss nothing, however small.\n"
    "- Leave out the words inside the brand logo or badge, and the words printed on products or their packaging "
    "(labels, packets, bottles): those are part of the product photo, not the post's text.\n"
    "- Return only the text: no quotes, no labels, no notes.\n"
    "If there is no design text, return 'No text found'."
)
NONE = "No text found"


async def read(image_url: str) -> str:
    """DEEP, not SMALL: on the real picture the small model still "fixed" the typo in half its reads; DEEP copied
    it exactly in 6 of 6, in 2-5 seconds."""
    from app.services.AIService import client
    response = await asyncio.get_running_loop().run_in_executor(None, lambda: client.chat.completions.create(
        model=ai_models.DEEP,
        messages=[{"role": "user", "content": [{"type": "text", "text": PROMPT},
                                               {"type": "image_url", "image_url": {"url": image_url, "detail": "high"}}]}],
        max_tokens=800,
        reasoning_effort="low",
    ))
    return (response.choices[0].message.content or "").strip()


def _lines(text: str) -> list[str]:
    return [re.sub(r"\s+", " ", x).strip() for x in (text or "").splitlines() if x.strip() and x.strip() != NONE]


def changes(old: str, new: str) -> list[tuple[str, str]]:
    """What a text edit changes, line by line: (old line, new line). An added line has old "", a removed one new ""."""
    a, b = _lines(old), _lines(new)
    out: list[tuple[str, str]] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        olds, news = a[i1:i2], b[j1:j2]
        for k in range(max(len(olds), len(news))):
            out.append((olds[k] if k < len(olds) else "", news[k] if k < len(news) else ""))
    return out


def _flat(text: str) -> str:
    return " ".join(_lines(text))


def missed(read_back: str, wanted: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The changes the new picture doesn't show: the new words are missing, or the old ones are still there."""
    seen = _flat(read_back)
    return [(o, n) for o, n in wanted if (n and n not in seen) or (o and o not in n and o in seen)]


def _spelled(s: str) -> str:
    return " ".join("(space)" if c == " " else c for c in s)


def changes_block(wanted: list[tuple[str, str]], still_wrong: list[tuple[str, str]] = ()) -> str:
    """The exact changes, spelled out: a one-letter fix is easy for the edit model to miss and redraw as it was."""
    if not wanted:
        return ""
    rows = []
    for o, n in wanted[:12]:
        if o and n:
            rows.append(f'- Change "{o}" to "{n}"' + (f"\n  spelled: {_spelled(n)}" if len(n) <= 60 else ""))
        elif n:
            rows.append(f'- Add the line "{n}"')
        else:
            rows.append(f'- Remove the line "{o}" completely')
    text = ("\n\nTHE CHANGES TO MAKE (draw each one exactly, letter for letter; every other line keeps its words):\n"
            + "\n".join(rows)
            + "\nA change can be a single letter. Make it anyway: draw the NEW spelling exactly as written above, even "
              "if it looks unusual, and never copy the old spelling back.")
    if still_wrong:
        text += ("\n\nA FIRST ATTEMPT GOT THIS WRONG: the picture still did not show "
                 + "; ".join(f'"{n}"' if n else f'the removal of "{o}"' for o, n in still_wrong)
                 + ". Get it right this time.")
    return text
