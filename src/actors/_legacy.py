"""
actors.py -- single home for all Apify-actor-specific knowledge in the
lead-generation pipeline (implementation_plan_5.md, Part A).

=============================================================================
DIVIDING LINE (implementation_plan_5.md A2)
=============================================================================
If logic would change because you swapped which Apify actor (or external
data source) you're using, it belongs here:
- Actor IDs and declared task shapes (`single` vs. `batch`)
- `run_input` construction helpers
- Identity-key extraction (`placeId` for Maps, normalized handle for IG)
- Response classification (Items 6, 7, 8, 8b, 9, 11, 19)
- Lead record hydration & per-actor CSV column contributions

Generic crash-recovery and reconciliation mechanics live in
`session_helpers.py`; DDL and migrations live in `session_schema.py`.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence, TypedDict
from urllib.parse import urlparse

from playwright_engine import ig_profile_regex
from session_helpers import stable_content_hash_id

logger = logging.getLogger(__name__)


# =====================================================================
# 1. GOOGLE MAPS ACTOR (compass/crawler-google-places)
# =====================================================================
MAPS_ACTOR_ID = "compass/crawler-google-places"
MAPS_ACTOR_SHAPE = "single"
MAPS_CSV_COLUMNS: list[str] = [
    "Business Name",
    "Website",
    "Maps Place URL",
    "Total Score",
    "Reviews Count",
]


def build_maps_run_input(
    base_run_input: Mapping[str, Any],
    custom_geolocation: Optional[dict[str, Any]],
    location_query: str,
    category_filter_words: Sequence[str],
) -> dict[str, Any]:
    """Build a fresh Maps actor run_input copy from validated config values."""
    run_input = dict(base_run_input)
    if custom_geolocation is not None:
        run_input["customGeolocation"] = custom_geolocation
    else:
        run_input["locationQuery"] = location_query

    # Empty categoryFilterWords is valid -- omit rather than sending [].
    if category_filter_words:
        run_input["categoryFilterWords"] = list(category_filter_words)
    return run_input


def extract_maps_identity(item: Mapping[str, Any]) -> str:
    """Return canonical business identity key for a Google Maps item."""
    return str(item.get("placeId") or stable_content_hash_id(item))


def extract_maps_name(place_data: Mapping[str, Any]) -> str:
    """Extract display business name from a Maps item."""
    return str(place_data.get("title", ""))


def extract_maps_website(place_data: Mapping[str, Any]) -> str:
    """Extract raw website string from a Maps item."""
    return str(place_data.get("website", ""))


def is_maps_place_permanently_closed(place_data: Mapping[str, Any]) -> bool:
    """True when Maps explicitly marks the listing permanently closed."""
    return place_data.get("permanentlyClosed") is True


def build_lead_record(
    place_data: Mapping[str, Any],
    state_row: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Construct a full lead record dict from raw Maps data and optional DB row.

    Used both during fresh Step 2 record creation (`state_row=None`) and
    session rehydration (`state_row=<places row>`) so defaults stay uniform.
    """
    if state_row is None:
        return {
            "Business Name": extract_maps_name(place_data),
            "Website": extract_maps_website(place_data),
            "Maps Place URL": place_data.get("url"),
            "Total Score": place_data.get("totalScore"),
            "Reviews Count": place_data.get("reviewsCount"),
            "Instagram URL": None,
            "Instagram Handle": None,
            "Facebook URL": None,
            "Instagram Followers": None,
            "Last Post Date": "Unknown",
            "Passed Filter Check": "No",
            "Running Active Ads": "Not Checked",
            "Ad ID (Manual Verify)": "",
            "Playwright Status": "",
            "Fallback Status": "",
        }

    return {
        "Business Name": extract_maps_name(place_data),
        "Website": extract_maps_website(place_data),
        "Maps Place URL": place_data.get("url"),
        "Total Score": place_data.get("totalScore"),
        "Reviews Count": place_data.get("reviewsCount"),
        "Instagram URL": state_row["instagram_url"],
        "Instagram Handle": state_row["instagram_handle"],
        "Facebook URL": state_row["facebook_url"],
        "Instagram Followers": state_row["instagram_followers"],
        "Last Post Date": state_row["last_post_date"] if state_row["last_post_date"] is not None else "Unknown",
        "Passed Filter Check": (
            state_row["passed_filter_check"] if state_row["passed_filter_check"] is not None else "No"
        ),
        "Running Active Ads": (
            state_row["running_active_ads"] if state_row["running_active_ads"] is not None else "Not Checked"
        ),
        "Ad ID (Manual Verify)": state_row["ad_id"] if state_row["ad_id"] is not None else "",
        "Playwright Status": state_row["playwright_status"] if state_row["playwright_status"] is not None else "",
        "Fallback Status": state_row["fallback_status"] if state_row["fallback_status"] is not None else "",
    }


# =====================================================================
# 2. INSTAGRAM ACTOR (apify/instagram-scraper)
# =====================================================================
IG_ACTOR_ID = "apify/instagram-scraper"
IG_ACTOR_SHAPE = "batch"
IG_CSV_COLUMNS: list[str] = [
    "Instagram Followers",
    "Last Post Date",
    "Passed Filter Check",
]

# Pipeline-level NGO/non-commercial filtering keywords (Items 6/7/8).
IG_BLOCK_KEYWORDS = ["ngo", "npo", "non-profit", "nonprofit", "charity", "government"]

IG_MIN_FOLLOWERS = 420
IG_MAX_FOLLOWERS = 90000
IG_RECENCY_MAX_DAYS = 210
IG_LOW_POST_WARNING_THRESHOLD = 12
IG_PARTIAL_MISSING_THRESHOLD = 0.20


class IGEvaluationResult(TypedDict):
    """Structured follower and recency qualification verdict for one IG profile."""

    instagram_followers: int
    last_post_date: Optional[str]
    passed_filter_check: str
    running_active_ads: Optional[str]
    passed_shortlist: bool


def extract_ig_handle_from_url(url: Any) -> Optional[str]:
    """Extract normalized lowercase handle from an Instagram profile URL."""
    if not isinstance(url, str) or not url:
        return None
    match = ig_profile_regex.search(url)
    if not match:
        return None
    return match.group(1).split("?")[0].strip("/").lower()


def extract_ig_identity(item: Mapping[str, Any]) -> Optional[str]:
    """Identity-key extraction for an Instagram scraper item (Item 6).

    Prefers URL-based extraction from `inputUrl` and falls back to raw
    `username` (which is populated even for `not_found` error responses).
    """
    handle = extract_ig_handle_from_url(item.get("inputUrl"))
    if handle:
        return handle
    raw_username = item.get("username")
    if isinstance(raw_username, str) and raw_username:
        return raw_username.split("?")[0].strip("/").lower()
    return None


def build_ig_run_input(run_input_base: Mapping[str, Any], handles: Sequence[str]) -> dict[str, Any]:
    """Construct batch run_input for apify/instagram-scraper."""
    run_input = dict(run_input_base)
    run_input["directUrls"] = [f"https://www.instagram.com/{h}/" for h in handles]
    # BUGFIX (2026-07-22): For apify/instagram-scraper in "details" mode with
    # multi-URL directUrls batches, `resultsLimit` caps the total number of
    # profiles returned across the dataset, not posts per profile. Recomputing
    # it to match this batch's handle count prevents partial truncation on both
    # initial and supplemental batches.
    run_input["resultsLimit"] = len(handles)
    return run_input


def parse_ig_timestamp(raw_timestamp: Any) -> Optional[datetime]:
    """Parse an Instagram post timestamp safely (ISO strings and epoch seconds).

    Rejects booleans and pre-2010 numeric epochs so compact date integers like
    20240101 are not misinterpreted as 1970 timestamps (FX-12).
    """
    if isinstance(raw_timestamp, bool) or raw_timestamp in (None, ""):
        return None
    if isinstance(raw_timestamp, str):
        try:
            parsed = datetime.fromisoformat(raw_timestamp.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except (TypeError, ValueError):
            pass  # not ISO-shaped -- fall through, might be a numeric-string epoch
    if isinstance(raw_timestamp, (int, float, str)):
        try:
            dt = datetime.fromtimestamp(float(raw_timestamp), tz=timezone.utc)
            if dt.year >= 2010:
                return dt
        except (TypeError, ValueError, OSError, OverflowError):
            pass
    logger.warning(f"[IG INVALID TIMESTAMP] Ignoring malformed timestamp: {raw_timestamp!r}")
    return None


def classify_ig_batch_item(
    profile: dict[str, Any],
) -> tuple[Optional[str], Optional[str], Optional[dict[str, Any]]]:
    """Classify one item returned by apify/instagram-scraper (Items 6/7/8/8b).

    Returns `(handle, status_override, usable_profile)`:
    - `(None, None, None)` when neither `inputUrl` nor `username` yields a key.
    - `(handle, override_label, None)` for private/restricted/not_found/error/NGO items.
    - `(handle, None, profile)` when the profile is valid for threshold scoring.
    """
    handle = extract_ig_identity(profile)
    if not handle:
        logger.warning(f"    ⚠️ [IG] Unattributable response, no url or username: {str(profile)[:120]}")
        return None, None, None

    error = profile.get("error")
    url = profile.get("inputUrl")

    if profile.get("private") is True:
        return handle, "Other (Private)", None
    if error == "Restricted profile":
        return handle, "Other (Restricted)", None
    if error == "not_found":
        return handle, "Other (Not Found)", None
    if error:
        return handle, f"undefined ({str(error)[:120]})", None
    if not url:
        return handle, f"undefined ({str(profile)[:120]})", None

    category = (profile.get("businessCategoryName") or "").lower()
    bio = (profile.get("biography") or "").lower()
    if any(kw in category or kw in bio for kw in IG_BLOCK_KEYWORDS):
        logger.info(f"    🚫 [FILTERED] Dropping '{handle}' — NGO/NPO detected.")
        return handle, "Other (NGO/Non-Profit)", None

    return handle, None, profile


def evaluate_ig_profile(
    profile_data: Mapping[str, Any],
    current_time: datetime,
) -> IGEvaluationResult:
    """Apply follower-tier and post-recency qualification rules (Items 9/15/19)."""
    followers = int(profile_data.get("followersCount", 0) or 0)
    latest_posts = list(profile_data.get("latestPosts") or [])

    if followers < IG_MIN_FOLLOWERS:
        return IGEvaluationResult(
            instagram_followers=followers,
            last_post_date=None,
            passed_filter_check=f"No (Below {IG_MIN_FOLLOWERS} Followers)",
            running_active_ads="Skipped (Low Follower Count)",
            passed_shortlist=False,
        )

    if followers >= IG_MAX_FOLLOWERS:
        # Item 9 (revised): 90K+ disqualifies as franchise/established-scale.
        return IGEvaluationResult(
            instagram_followers=followers,
            last_post_date=None,
            passed_filter_check="No (Above 90K Followers)",
            running_active_ads="Skipped (High Follower Count)",
            passed_shortlist=False,
        )

    if not latest_posts:
        return IGEvaluationResult(
            instagram_followers=followers,
            last_post_date="No Posts Yet",
            passed_filter_check="No Posts Yet",
            running_active_ads="Skipped (No Posts Yet)",
            passed_shortlist=False,
        )

    # Item 15: scan ALL returned posts rather than latestPosts[0] (pinned posts).
    parsed_dates = [
        parsed
        for post in latest_posts
        if (parsed := parse_ig_timestamp(post.get("timestamp"))) is not None
    ]

    if parsed_dates:
        most_recent = max(parsed_dates)
        days_since_post = (current_time - most_recent).days
        last_post_date = most_recent.strftime("%Y-%m-%d")
        passed_shortlist = days_since_post <= IG_RECENCY_MAX_DAYS
    else:
        last_post_date = "Unknown"
        passed_shortlist = False

    post_count = len(latest_posts)
    base_label = "Yes" if passed_shortlist else "No"
    if post_count < IG_LOW_POST_WARNING_THRESHOLD:
        passed_filter_check = f"{base_label} (Only {post_count} Posts Found)"
    else:
        passed_filter_check = base_label

    return IGEvaluationResult(
        instagram_followers=followers,
        last_post_date=last_post_date,
        passed_filter_check=passed_filter_check,
        running_active_ads=None,
        passed_shortlist=passed_shortlist,
    )


def classify_resumable_ig_handles(
    requested_handles: set[str],
    missing_handles: set[str],
    batch_status: Optional[str],
    batch_failed: bool,
    missing_threshold: float = IG_PARTIAL_MISSING_THRESHOLD,
) -> set[str]:
    """FX-11.3: Decide which missing IG handles stay un-checkpointed in Step 4 so
    `--resume` can re-request them.

    - Non-SUCCEEDED/FINISHED runs (TIMED-OUT, ABORTED, FAILED) or failed batches
      leave all missing handles resumable.
    - SUCCEEDED/FINISHED runs with >20% handles missing leave all missing
      handles resumable; <=20% missing is treated as terminal dead-account noise.
    """
    if not missing_handles:
        return set()

    clean_missing = {h for h in missing_handles if h is not None}
    if not clean_missing:
        return set()

    missing_ratio = (len(clean_missing) / len(requested_handles)) if requested_handles else 0.0
    if batch_failed or (batch_status and batch_status not in ("SUCCEEDED", "FINISHED")):
        logger.warning(
            f"    ⚠️ [IG RESUMABLE] Batch ended with status={batch_status!r} and "
            f"{len(clean_missing)}/{len(requested_handles)} handle(s) missing "
            f"({missing_ratio:.1%}) -- leaving un-checkpointed so --resume can retry."
        )
        return clean_missing

    if missing_ratio > missing_threshold:
        logger.warning(
            f"    ⚠️ [IG RESUMABLE] {len(clean_missing)}/{len(requested_handles)} handle(s) "
            f"missing ({missing_ratio:.1%} > {missing_threshold:.0%} threshold, "
            f"status={batch_status!r}) -- leaving un-checkpointed so --resume can retry."
        )
        return clean_missing

    logger.info(
        f"    ℹ️ [IG PARTIAL OK] {len(clean_missing)}/{len(requested_handles)} handle(s) "
        f"missing ({missing_ratio:.1%} <= {missing_threshold:.0%} threshold, "
        f"status={batch_status!r}) -- treating as terminal missing handles."
    )
    return set()


# =====================================================================
# 3. FACEBOOK ADS LIBRARY ACTOR (curious_coder/facebook-ads-library-scraper)
# =====================================================================
ADS_ACTOR_ID = "curious_coder/facebook-ads-library-scraper"
ADS_ACTOR_SHAPE = "single"
ADS_CSV_COLUMNS: list[str] = [
    "Running Active Ads",
    "Ad ID (Manual Verify)",
]

_AD_ERROR_CODE_MAP: dict[str, tuple[str, str]] = {
    "ADS_NOT_FOUND": ("No (Page Exists, No Active Ads)", "ADS = No"),
    "PAGE_NOT_FOUND": ("Other (PAGE_NOT_FOUND)", "PAGE NOT FOUND"),
    "PAGE_PRIVATE": ("Other (PAGE_PRIVATE)", "PAGE PRIVATE"),
}


def build_ads_run_input(run_input_base: Mapping[str, Any], fb_link: str) -> dict[str, Any]:
    """Construct per-place run_input for curious_coder/facebook-ads-library-scraper."""
    run_input = dict(run_input_base)
    run_input["urls"] = [{"url": fb_link}]
    return run_input


def is_facebook_group_url(fb_link: str) -> bool:
    """Item 10: Facebook Group URLs cannot be checked via Ads Library API."""
    return "/groups/" in urlparse(fb_link).path.lower()


def classify_ad_results(
    ad_results: Optional[list[dict[str, Any]]],
    ad_id_fields: Sequence[str],
    place_name: str = "",
) -> tuple[str, str]:
    """Classify Meta Ads Library actor output into `(Running Active Ads, Ad ID)`.

    Scans all returned items for a valid Ad ID before inspecting index-0
    error codes (A1 fix).
    """
    if ad_results is None:
        logger.warning(f"    ↳ ⚠️ [UNDEFINED] {place_name} — no dataset ID returned.")
        return "undefined", "No dataset ID returned"

    if not ad_results:
        # Item 11: empty dataset is ambiguous, not a confident "dead page".
        logger.info(f"    ↳ [UNDEFINED] {place_name} — empty dataset returned.")
        return "undefined", "Empty dataset returned"

    actual_ads = [item for item in ad_results if any(item.get(f) for f in ad_id_fields)]
    if actual_ads:
        ad_id = next((actual_ads[0].get(f) for f in ad_id_fields if actual_ads[0].get(f)), "")
        logger.info(f"    ↳ [ADS = Yes] {place_name} — Ad ID: {ad_id}")
        return "Yes", str(ad_id)

    error_code = ad_results[0].get("errorCode")
    if isinstance(error_code, str) and error_code in _AD_ERROR_CODE_MAP:
        status_label, log_tag = _AD_ERROR_CODE_MAP[error_code]
        logger.info(f"    ↳ [{log_tag}] {place_name}")
        return status_label, ""

    raw_preview = json.dumps(ad_results[0])[:300]
    logger.warning(f"    ↳ ⚠️ [UNDEFINED] {place_name} — unrecognized shape, raw: {raw_preview}")
    return "undefined", raw_preview


# =====================================================================
# 4. CSV EXPORT COLUMN CONFIGURATION (Implementation Plan 5 A1 / D4)
# =====================================================================
STEP2_LINK_CSV_COLUMNS: list[str] = ["Instagram URL", "Facebook URL"]
ENGINE_CSV_COLUMNS: list[str] = ["Playwright Status", "Fallback Status"]

CSV_HEADER: list[str] = [
    *MAPS_CSV_COLUMNS,
    *STEP2_LINK_CSV_COLUMNS,
    *IG_CSV_COLUMNS,
    *ADS_CSV_COLUMNS,
    *ENGINE_CSV_COLUMNS,
]
