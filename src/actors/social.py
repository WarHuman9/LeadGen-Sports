"""actors/social.py -- Instagram scraper stage module.
Pure planning and interpretation; constants live with the stage.
"""
import logging
from datetime import datetime, timezone
from typing import Optional
from contracts import Call, Kind, Outcome, Resolution
from . import _instagram

logger = logging.getLogger(__name__)

KEY, ACTOR_ID, MAX_ATTEMPTS, DRIFT_GATED = "social", "apify/instagram-scraper", 3, True
STREAM_LOGS = False
FIELDS = (
    "Instagram Followers",
    "Last Post Date",
    "Passed Filter Check",
    "Instagram Proceed",
    "ig_reject_reason",
)
NEEDS = frozenset({"Instagram Handle"})
DEFAULTS = {
    "Instagram Followers": None,
    "Last Post Date": "Unknown",
    "Passed Filter Check": "No",
    "Instagram Proceed": False,
    "ig_reject_reason": None,
}

MIN_FOLLOWERS = 420
MAX_FOLLOWERS = 90000
MAX_RECENCY_DAYS = 210
LOW_POST_WARNING_THRESHOLD = 12
PARTIAL_MISSING_THRESHOLD = 0.20
NGO_KEYWORDS = ["ngo", "npo", "non-profit", "nonprofit", "charity", "government"]


def _o(
    followers: Optional[int],
    last_post: Optional[str],
    label: str,
    ok: bool,
    kind: Kind,
    reject_reason: Optional[str] = None,
) -> Outcome:
    return Outcome(
        {
            "Instagram Followers": followers,
            "Last Post Date": last_post,
            "Passed Filter Check": label,
            "Instagram Proceed": ok,
            "ig_reject_reason": reject_reason,
        },
        kind,
        ok,
    )


def skip(lead, cfg):
    if not lead.get("Instagram Handle"):
        return _o(None, "Unknown", "No", False, Kind.SKIPPED, reject_reason=None)
    return None


def plan(pending, cfg, history):
    if not pending:
        return []
    handles = [l["Instagram Handle"] for l in pending]
    direct_urls = list(dict.fromkeys(f"https://www.instagram.com/{h}/" for h in handles))
    logger.info(
        "📸 [SOCIAL] Batch Instagram call for %d unique profile(s) (%d lead(s))...",
        len(direct_urls),
        len(pending),
    )
    run_input = cfg.get("run_input", {}) if isinstance(cfg, dict) else {}
    return [
        Call(
            "batch",
            {
                **run_input,
                "directUrls": direct_urls,
                "resultsLimit": len(direct_urls),
            },
            tuple(l["place_id"] for l in pending),
        )
    ]


def _parse_ts(ts):
    """Parse Instagram timestamp with 2010 epoch floor (FX-12 / B-5)."""
    if isinstance(ts, bool) or ts in (None, ""):
        return None
    if isinstance(ts, str):
        try:
            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except (ValueError, TypeError):
            pass
    if isinstance(ts, (int, float, str)):
        try:
            dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
            if dt.year >= 2010:
                return dt
        except (ValueError, TypeError, OSError, OverflowError):
            pass
    return None


def resolve(call, leads, items, ctx):
    by = {}
    unkeyed_count = 0
    for i in (items or []):
        h = _instagram.identity(i)
        if h:
            by[h] = i
        else:
            unkeyed_count += 1
    if unkeyed_count:
        logger.warning(
            "    ⚠️ [SOCIAL] Ignored %d batch item(s) missing extractable Instagram identity (inputUrl/username).",
            unkeyed_count,
        )
    out = {}
    now = ctx.now if ctx.now.tzinfo else ctx.now.replace(tzinfo=timezone.utc)

    # Missing handles analysis and 20% partial missing threshold
    missing_leads = [l for l in leads if not by.get(l.get("Instagram Handle"))]
    total_count = len(leads)
    missing_ratio = len(missing_leads) / total_count if total_count > 0 else 0.0

    # Retry if status not SUCCEEDED or missing ratio > 20% (up to MAX_ATTEMPTS)
    retry_needed = (ctx.attempt < MAX_ATTEMPTS) and (
        ctx.status != "SUCCEEDED" or (missing_ratio > PARTIAL_MISSING_THRESHOLD and missing_leads)
    )

    logger.info(
        "[SOCIAL] Batch status=%s: %d matched handle(s), %d missing lead(s) of %d.",
        ctx.status,
        len(by),
        len(missing_leads),
        total_count,
    )
    if retry_needed:
        logger.warning(
            "    ⚠️ [SOCIAL RETRY] Attempt %d/%d retrying (status=%s, missing=%.0f%%).",
            ctx.attempt,
            MAX_ATTEMPTS,
            ctx.status,
            missing_ratio * 100,
        )

    if not retry_needed and missing_leads:
        missing_label = (
            "undefined (instagram batch call failed)"
            if ctx.status != "SUCCEEDED"
            else "undefined (missing from batch response)"
        )
        for l in missing_leads:
            out[l["place_id"]] = _o(
                None, "Unknown", missing_label, False, Kind.AMBIGUOUS, reject_reason="no_usable_ig"
            )

    for l in leads:
        h = l.get("Instagram Handle")
        it = by.get(h)
        if it is None:
            # Either handled above as terminal, or omitted for retry
            continue

        # 1. Accessibility / error conditions
        if it.get("private") is True:
            out[l["place_id"]] = _o(None, "Unknown", "Other (Private)", False, Kind.DEFINITIVE, reject_reason="no_usable_ig")
            continue
        err = it.get("error")
        if err == "Restricted profile":
            out[l["place_id"]] = _o(None, "Unknown", "Other (Restricted)", False, Kind.DEFINITIVE, reject_reason="no_usable_ig")
            continue
        elif err == "not_found":
            out[l["place_id"]] = _o(None, "Unknown", "Other (Not Found)", False, Kind.DEFINITIVE, reject_reason="no_usable_ig")
            continue
        elif err:
            out[l["place_id"]] = _o(None, "Unknown", f"undefined ({str(err)[:60]})", False, Kind.AMBIGUOUS, reject_reason="no_usable_ig")
            continue

        # 2. NGO keywords in bio/category
        bio = (it.get("biography") or "").lower()
        cat = (it.get("businessCategoryName") or "").lower()
        followers = it.get("followersCount")
        if any(kw in bio or kw in cat for kw in NGO_KEYWORDS):
            logger.info("    🚫 [FILTERED] Dropping %r — NGO/NPO detected.", h)
            out[l["place_id"]] = _o(None, "Unknown", "Other (NGO/Non-Profit)", False, Kind.DEFINITIVE, reject_reason="no_usable_ig")
            continue

        # 3. Follower counts (bounds: 420 to 90000)
        if followers is None or followers < MIN_FOLLOWERS:
            out[l["place_id"]] = _o(
                followers, None, f"No (Below {MIN_FOLLOWERS} Followers)", False, Kind.DEFINITIVE, reject_reason="low_followers"
            )
            continue
        if followers >= MAX_FOLLOWERS:
            out[l["place_id"]] = _o(
                followers, None, f"No (Above 90K Followers)", False, Kind.DEFINITIVE, reject_reason="high_followers"
            )
            continue

        # 4. Post count & recency
        posts = it.get("latestPosts") or []
        if not posts:
            out[l["place_id"]] = _o(
                followers, "No Posts Yet", "No Posts Yet", False, Kind.DEFINITIVE, reject_reason="no_posts"
            )
            continue

        dates = [d for p in posts if (d := _parse_ts(p.get("timestamp")))]
        post_count = len(posts)
        if dates:
            most_recent = max(dates)
            last_post_str = most_recent.strftime("%Y-%m-%d")
            days = (now - most_recent).days
            passed_shortlist = days <= MAX_RECENCY_DAYS
        else:
            last_post_str = "Unknown"
            passed_shortlist = False

        base_label = "Yes" if passed_shortlist else "No"
        if post_count < LOW_POST_WARNING_THRESHOLD:
            passed_label = f"{base_label} (Only {post_count} Posts Found)"
        else:
            passed_label = base_label

        reject_reason = None if passed_shortlist else "failed_recency"
        out[l["place_id"]] = _o(
            followers,
            last_post_str,
            passed_label,
            passed_shortlist,
            Kind.DEFINITIVE,
            reject_reason=reject_reason,
        )

    return Resolution(out, retry=bool(retry_needed))


def on_pending(lead):
    return {"Passed Filter Check": "undefined (missing from batch response)"}


def rank(lead):
    return (-(lead.get("Instagram Followers") or 0),)
