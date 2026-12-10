"""
Performance Analytics Service — Data-Driven Content Calendar (Phase 1)
Aggregates a user's historical post engagement to inform content scoring.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from motor.motor_asyncio import AsyncIOMotorDatabase


_LAGOS = timezone(timedelta(hours=1))  # West Africa Time; no daylight saving


# Topic keyword → canonical topic label
# Rules: every keyword must be a whole word (matched with \b boundaries).
# Avoid generic words that appear in unrelated contexts:
#   - "growth" removed from motivation (too common in business/finance: "revenue growth")
#   - "success" → kept but only matches standalone "success" (not "successful", "customer success" as phrase)
#   - "process" removed from story (matches "acquisition process", "sales process")
#   - "off" removed from offer (matches "lay off", "take off", "off the record")
#   - "land" removed from real estate (matches "land a client", "landing page")
#   - "buy" removed from real estate (matches any sales/e-commerce copy)
#   - "wear" removed from fashion (matches "don't wear your emotions", "swear")
_TOPIC_KEYWORDS: Dict[str, List[str]] = {
    "finance":    ["money", "finance", "investment", "savings", "profit", "revenue", "cost", "budget"],
    "education":  ["learn", "guide", "tips", "how to", "beginner", "mistakes", "advice", "tutorial"],
    "motivation": ["achieve", "goals", "mindset", "challenge", "inspire", "discipline", "consistency"],
    "marketing":  ["marketing", "brand", "audience", "content", "social media", "engagement", "campaign"],
    "business":   ["business", "startup", "entrepreneur", "client", "customer", "sales", "revenue", "growth"],
    "technology": ["tech", "software", "app", "digital", "automation", "AI", "platform", "tool"],
    "health":     ["health", "wellness", "fitness", "mental health", "wellbeing", "nutrition"],
    "real estate":["property", "real estate", "house", "rent", "mortgage", "landlord", "tenant"],
    "fashion":    ["fashion", "style", "outfit", "clothing", "streetwear"],
    "food":       ["food", "meal", "recipe", "cook", "restaurant", "catering"],
    "offer":      ["discount", "promo", "offer", "sale", "deal", "combo", "price"],
    "story":      ["behind the scenes", "our story", "journey", "our team", "how we", "case study"],
}


class PerformanceAnalyticsService:

    @staticmethod
    async def get_user_performance(
        user_id: str,
        db: AsyncIOMotorDatabase,
        brand_id: str = None,
    ) -> Dict[str, Any]:
        """
        Return aggregated performance metrics scoped to the active brand.
        When brand_id is an agency brand, only that brand's drafts are analysed.
        When brand_id is the user's personal brand (or None), falls back to user_id.
        """
        from app.models.brand_account import BrandAccount as _BA

        def _draft_scope() -> Dict[str, Any]:
            personal_bid = _BA.personal_brand_id(user_id)
            if brand_id and brand_id != personal_bid:
                return {"brand_id": brand_id, "status": "published"}
            # Personal brand: never the drafts of agency brands, which also carry the user_id.
            return {
                "user_id": user_id,
                "status": "published",
                "$or": [{"brand_id": None}, {"brand_id": personal_bid}],
            }

        try:
            brand_pillars = await PerformanceAnalyticsService.brand_pillars(user_id, db, brand_id)

            drafts_cursor = db["content_drafts"].find(
                _draft_scope(),
                {"id": 1, "platform": 1, "content": 1, "has_image": 1, "media_type": 1,
                 "video_url": 1, "published_date": 1},
            )
            drafts = await drafts_cursor.to_list(length=None)

            if not drafts:
                return PerformanceAnalyticsService._empty()

            draft_ids = [d["id"] for d in drafts if d.get("id")]

            analytics_cursor = db["content_analytics"].find(
                {"draft_id": {"$in": draft_ids}},
                {"draft_id": 1, "likes": 1, "comments": 1, "shares": 1, "views": 1,
                 "impressions": 1, "reach": 1},
            )
            analytics_map = {
                a["draft_id"]: a
                for a in await analytics_cursor.to_list(length=None)
                if PerformanceAnalyticsService.has_real_stats(a)
            }

            result = PerformanceAnalyticsService.summarise(drafts, analytics_map, brand_pillars)
            # Callers of this method schedule posts with it and need an hour either way.
            if result["best_posting_hour"] is None:
                result["best_posting_hour"] = 18
            return result

        except Exception as exc:
            print(f"[PerformanceAnalytics] error: {exc}")
            return PerformanceAnalyticsService._empty()

    @staticmethod
    async def brand_pillars(user_id: str, db: AsyncIOMotorDatabase, brand_id: str = None) -> List[str]:
        brand_filter = {"brand_id": brand_id} if brand_id else {"user_id": user_id}
        brand_doc = await db["brand_profiles"].find_one(brand_filter, {"content_pillars": 1, "_id": 0})
        return (brand_doc or {}).get("content_pillars") or []

    @staticmethod
    def has_real_stats(stats: Optional[Dict[str, Any]]) -> bool:
        """False for a missing record, and for the all-zero ones written when a post could
        not be read."""
        return bool(stats) and any(
            float(stats.get(k, 0) or 0) > 0
            for k in ("likes", "comments", "shares", "views", "impressions", "reach")
        )

    @staticmethod
    def summarise(
        drafts: List[Dict[str, Any]],
        stats_by_draft: Dict[str, Dict[str, Any]],
        brand_pillars: List[str] = None,
    ) -> Dict[str, Any]:
        """Engagement by format, topic, platform and hour. Only posts that have stats and an
        audience figure to divide by are averaged. The hour is Lagos time, None if unknown."""
        format_eng: Dict[str, List[float]] = defaultdict(list)
        topic_eng: Dict[str, List[float]] = defaultdict(list)
        hour_eng: Dict[int, List[float]] = defaultdict(list)
        platform_eng: Dict[str, List[float]] = defaultdict(list)

        for draft in drafts:
            ana = stats_by_draft.get(draft.get("id", "")) or {}
            impressions = float(ana.get("impressions", 0) or 0)
            if impressions <= 0:
                continue
            engagements = sum(float(ana.get(k, 0) or 0) for k in ("likes", "comments", "shares"))
            eng_rate = engagements / impressions * 100

            format_eng[PerformanceAnalyticsService._classify_format(draft)].append(eng_rate)

            platform = draft.get("platform")
            if platform:
                platform_eng[platform].append(eng_rate)

            for topic in PerformanceAnalyticsService._extract_topics(draft.get("content", ""), brand_pillars):
                topic_eng[topic].append(eng_rate)

            hour = PerformanceAnalyticsService._lagos_hour(draft.get("published_date"))
            if hour is not None:
                hour_eng[hour].append(eng_rate)

        def _averages(groups):
            return {key: round(sum(v) / len(v), 2) for key, v in groups.items()}

        def _ranked(averages):
            return [k for k, _ in sorted(averages.items(), key=lambda x: x[1], reverse=True)]

        avg_by_format = _averages(format_eng)
        avg_by_topic = _averages(topic_eng)
        avg_by_platform = _averages(platform_eng)
        best_hour = (
            max(hour_eng.items(), key=lambda x: sum(x[1]) / len(x[1]))[0]
            if hour_eng else None
        )

        return {
            "avg_engagement_by_format": avg_by_format,
            "avg_engagement_by_topic":  avg_by_topic,
            "avg_engagement_by_platform": avg_by_platform,
            "best_posting_hour": best_hour,
            "top_formats": _ranked(avg_by_format)[:3],
            "top_topics":  _ranked(avg_by_topic)[:5],
            "top_platforms": _ranked(avg_by_platform),
            "post_count": len(drafts),
            "analytics_count": len(stats_by_draft),
            "has_data": bool(avg_by_format or avg_by_topic or avg_by_platform),
        }

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _lagos_hour(published) -> Optional[int]:
        if not published:
            return None
        try:
            dt = datetime.fromisoformat(published.replace("Z", "+00:00")) if isinstance(published, str) else published
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)  # stored times are UTC
            return dt.astimezone(_LAGOS).hour
        except (ValueError, AttributeError):
            return None

    @staticmethod
    def _classify_format(draft: Dict[str, Any]) -> str:
        if draft.get("video_url") or draft.get("media_type") == "video":
            return "video"
        if draft.get("has_image"):
            return "image"
        content_len = len(draft.get("content", ""))
        return "long_form" if content_len > 500 else "text"

    @staticmethod
    def _extract_topics(content: str, brand_pillars: List[str] = None) -> List[str]:
        import re as _re
        text = content.lower()
        found = [
            topic for topic, keywords in _TOPIC_KEYWORDS.items()
            if any(_re.search(r'\b' + _re.escape(k) + r'\b', text) for k in keywords)
        ]
        for pillar in (brand_pillars or []):
            pillar_lower = pillar.lower().strip()
            if pillar_lower and pillar_lower not in found and _re.search(r'\b' + _re.escape(pillar_lower) + r'\b', text):
                found.append(pillar_lower)
        return found[:3]

    @staticmethod
    def _empty() -> Dict[str, Any]:
        return {
            "avg_engagement_by_format": {},
            "avg_engagement_by_topic":  {},
            "avg_engagement_by_platform": {},
            "best_posting_hour": 18,
            "top_formats": [],
            "top_topics":  [],
            "top_platforms": [],
            "post_count": 0,
            "analytics_count": 0,
            "has_data": False,
        }
