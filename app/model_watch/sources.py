"""What the providers say: their deprecation pages, and the models our API keys can see today."""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from datetime import date, datetime
from typing import Optional

import httpx

OPENAI_DEPRECATIONS = "https://developers.openai.com/api/docs/deprecations.md"
GOOGLE_DEPRECATIONS = "https://aistudio.google.com/docs/deprecations.md.txt"  # was ai.google.dev/gemini-api/docs/...; redirects are followed

_SNAPSHOT = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_BACKTICKED = re.compile(r"`([^`]+)`")


@dataclass
class Retirement:
    model: str
    provider: str
    shutdown: Optional[date]  # None: deprecated but no date announced
    replacement: str

    def to_dict(self) -> dict:
        d = asdict(self)
        d["shutdown"] = self.shutdown.isoformat() if self.shutdown else None
        return d


def _parse_date(text: str) -> Optional[date]:
    text = re.sub(r"[*`]", "", text).strip()
    m = re.search(r"([A-Z][a-z]+)\.? (\d{1,2}), (\d{4})", text)
    if m:
        month, day, year = m.groups()
        for name, fmt in ((month, "%B %d %Y"), (month[:3], "%b %d %Y")):
            try:
                return datetime.strptime(f"{name} {day} {year}", fmt).date()
            except ValueError:
                pass
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


def _clean_replacement(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)  # markdown links -> their text
    text = re.sub(r"\(`[^`]*`[^)]*\)", "", text)  # "(`gpt-...`)" notes after a name
    return re.sub(r"\s+", " ", text.replace("`", "")).strip()


def _add(table: dict[str, Retirement], item: Retirement) -> None:
    """Keep the earliest shutdown when a model is listed more than once."""
    old = table.get(item.model)
    if old is None or (item.shutdown and (old.shutdown is None or item.shutdown < old.shutdown)):
        table[item.model] = item


def parse_openai(markdown: str) -> dict[str, Retirement]:
    """Rows look like  | **Dec 11, 2026** | `gpt-5`, `gpt-5-2025-08-07` | Deprecated | `gpt-6.2-sol` | Jun 11, 2026 |
    (older tables have no Status column; the replacement is always third from the end)."""
    out: dict[str, Retirement] = {}
    for line in markdown.splitlines():
        if not line.startswith("| **"):
            continue
        cells = [c.strip() for c in line.split("|")]
        if len(cells) < 6:
            continue
        shutdown = _parse_date(cells[1])
        replacement = _clean_replacement(cells[-3])
        for raw in _BACKTICKED.findall(cells[2]):
            model = raw.strip().lower()
            if model.startswith("/"):  # endpoints, not models
                continue
            _add(out, Retirement(model, "openai", shutdown, replacement))
    return out


def parse_google(markdown: str) -> dict[str, Retirement]:
    """Markdoc tables: {% table %} ... rows of '* cell' lines separated by '---' ... {% /table %}."""
    out: dict[str, Retirement] = {}
    for block in re.findall(r"\{% table %\}(.*?)\{% /table %\}", markdown, flags=re.S):
        rows = [r for r in re.split(r"^\s*---\s*$", block, flags=re.M) if r.strip()]
        if not rows:
            continue

        def cells(row: str) -> list[str]:
            return [m.strip() for m in re.findall(r"^\s*\*[ \t]?(.*)$", row, flags=re.M)]

        header = [h.lower() for h in cells(rows[0])]
        try:
            i_model = next(i for i, h in enumerate(header) if "model" in h)
            i_shut = next(i for i, h in enumerate(header) if "shutdown" in h)
        except StopIteration:
            continue
        i_repl = next((i for i, h in enumerate(header) if "replacement" in h), None)
        for row in rows[1:]:
            c = cells(row)
            if len(c) <= max(i_model, i_shut):
                continue
            replacement = _clean_replacement(c[i_repl]) if i_repl is not None and i_repl < len(c) else ""
            shutdown = _parse_date(c[i_shut])
            if shutdown is None:  # Google lists current models too, as "No shutdown date announced"
                continue
            for raw in _BACKTICKED.findall(c[i_model]) or [c[i_model]]:
                _add(out, Retirement(raw.strip().lower(), "google", shutdown, replacement))
    return out


def find(table: dict[str, Retirement], model: str) -> Optional[Retirement]:
    """The deprecation entry for a model. A bare name also matches its dated snapshots
    (OpenAI lists "GPT-4o (`gpt-4o-2024-08-06`)" without the bare `gpt-4o`). The bare name keeps
    working until its newest snapshot goes, so the latest snapshot date is the one that counts
    (gpt-4o-2024-05-13 went on 23 Oct 2026, but gpt-4o itself runs until 14 Jan 2027)."""
    if model in table:
        return table[model]
    hits = [r for name, r in table.items() if _SNAPSHOT.sub("", name) == model]
    if not hits:
        return None
    dated = [r for r in hits if r.shutdown]
    return max(dated, key=lambda r: r.shutdown) if dated else hits[0]


async def _get(url: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30, follow_redirects=True, headers={"User-Agent": "model-watch/1.0"}) as c:
        r = await c.get(url, **kw)
        r.raise_for_status()
        return r


async def fetch_openai_deprecations() -> dict[str, Retirement]:
    table = parse_openai((await _get(OPENAI_DEPRECATIONS)).text)
    if len(table) < 20:  # the page moved or changed shape; don't report "all clear" on an empty table
        raise ValueError(f"OpenAI deprecations page parsed to only {len(table)} models")
    return table


async def fetch_google_deprecations() -> dict[str, Retirement]:
    table = parse_google((await _get(GOOGLE_DEPRECATIONS)).text)
    if len(table) < 10:
        raise ValueError(f"Google deprecations page parsed to only {len(table)} models")
    return table


async def openai_models(api_key: str) -> set[str]:
    """Model ids the OpenAI key can see right now."""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=api_key)
    return {m.id async for m in client.models.list()}


async def gemini_models(api_key: str) -> set[str]:
    out: set[str] = set()
    token = None
    for _ in range(20):
        params = {"pageSize": 1000}
        if token:
            params["pageToken"] = token
        # Key in a header, not the URL, so it can never end up in an error message or the report.
        data = (await _get("https://generativelanguage.googleapis.com/v1beta/models", params=params,
                           headers={"x-goog-api-key": api_key})).json()
        out |= {m["name"].split("/", 1)[-1] for m in data.get("models", [])}
        token = data.get("nextPageToken")
        if not token:
            break
    return out
