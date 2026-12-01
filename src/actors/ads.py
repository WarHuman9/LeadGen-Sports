"""actors/ads.py -- Facebook Ads Library stage module.
Pure planning and interpretation; constants live with the stage.
"""
import json
import logging
from urllib.parse import urlparse
from contracts import Call, Kind, Outcome, Resolution, StageConfigError

logger = logging.getLogger(__name__)

KEY, ACTOR_ID, MAX_ATTEMPTS, DRIFT_GATED = "ads", "curious_coder/facebook-ads-library-scraper", 1, True
STREAM_LOGS = False
FIELDS, NEEDS = ("Running Active Ads", "Ad ID (Manual Verify)"), frozenset({"Instagram Proceed", "Facebook URL"})
DEFAULTS = {"Running Active Ads": "Not Checked", "Ad ID (Manual Verify)": ""}


def _o(label: str, ad_id: str = "", kind: Kind = Kind.SKIPPED, proceed: bool = False) -> Outcome:
    return Outcome({"Running Active Ads": label, "Ad ID (Manual Verify)": ad_id}, kind, proceed)


def validate_cfg(block):
    ids = (block.get("extras") or {}).get("ad_id_fields")
    if not ids or not all(isinstance(i, str) for i in ids):
        raise StageConfigError("extras.ad_id_fields must be a non-empty list of strings")


def skip(lead, cfg):
    if not lead.get("Instagram Proceed"):
        # D-30: inspect structured ig_reject_reason instead of parsing label text
        reason_code = lead.get("ig_reject_reason")
        if reason_code == "low_followers":
            label = "Skipped (Low Follower Count)"
        elif reason_code == "high_followers":
            label = "Skipped (High Follower Count)"
        elif reason_code == "no_posts":
            label = "Skipped (No Posts Yet)"
        elif reason_code == "no_usable_ig":
            label = "Skipped (No Usable IG Data)"
        elif reason_code in ("failed_filter", "failed_recency"):
            label = "Skipped (Failed IG Filter)"
        else:
            # Fallback for leads from older sessions or fixtures without ig_reject_reason
            reason = str(lead.get("Passed Filter Check") or "")
            if "Below" in reason or "420" in reason:
                label = "Skipped (Low Follower Count)"
            elif "Above" in reason or "90" in reason:
                label = "Skipped (High Follower Count)"
            elif "No Posts" in reason:
                label = "Skipped (No Posts Yet)"
            elif "undefined" in reason or "Other" in reason:
                label = "Skipped (No Usable IG Data)"
            elif reason == "No":
                label = "Not Checked"
            else:
                label = "Skipped (Failed IG Filter)"
        return _o(label)
    if not lead.get("Facebook URL"):
        return _o("No Facebook URL Found")
    if "/groups/" in urlparse(lead["Facebook URL"]).path.lower():
        name = lead.get("Business Name") or lead.get("place_id") or "Unknown"
        logger.info("    ↳ [FB GROUP] %s — skipping ads check, link is a Group not a Page.", name)
        return _o("Skipped (Facebook Group, Not a Page)")
    return None


def plan(pending, cfg, history):
    req_base = cfg.get("run_input", {}) if isinstance(cfg, dict) else {}
    total = len(pending)
    if total:
        logger.info("📣 [ADS] Planning Meta Ads checks for %d eligible lead(s)...", total)
    return [
        Call(
            l["place_id"],
            {**req_base, "urls": [{"url": l["Facebook URL"]}]},
            (l["place_id"],),
        )
        for l in pending
    ]


def resolve(call, leads, items, ctx):
    ids = tuple(ctx.cfg.get("extras", {}).get("ad_id_fields", ["ad_archive_id", "adArchiveID", "adId", "id"]))
    place_id = call.covers[0]
    name = (leads[0].get("Business Name") if leads else None) or place_id

    if items is None:
        logger.info("    ↳ [UNDEFINED] %s — no dataset ID returned.", name)
        return Resolution({place_id: _o("undefined", ad_id="No dataset ID returned", kind=Kind.AMBIGUOUS, proceed=False)})

    if not items:
        logger.info("    ↳ [UNDEFINED] %s — empty dataset returned.", name)
        return Resolution({place_id: _o("undefined", ad_id="Empty dataset returned", kind=Kind.AMBIGUOUS, proceed=False)})

    # Fix A1 (B-4/D-32): Scan ALL returned items for a valid Ad ID before checking error codes
    item_list = items if isinstance(items, list) else [items]
    actual_ads = [i for i in item_list if isinstance(i, dict) and any(i.get(f) for f in ids)]
    if actual_ads:
        ad_id = next((str(actual_ads[0].get(f)) for f in ids if actual_ads[0].get(f)), "")
        logger.info("    ↳ [ADS = Yes] %s — Ad ID: %s", name, ad_id)
        return Resolution({place_id: _o("Yes", ad_id=ad_id, kind=Kind.DEFINITIVE, proceed=True)})

    # No ad found -- inspect index-0 error code if recognized
    first = item_list[0] if isinstance(item_list[0], dict) else {}
    error_code = first.get("errorCode")
    if error_code == "ADS_NOT_FOUND":
        logger.info("    ↳ [ADS = No] %s", name)
        return Resolution({place_id: _o("No (Page Exists, No Active Ads)", ad_id="", kind=Kind.DEFINITIVE, proceed=False)})
    elif error_code == "PAGE_NOT_FOUND":
        logger.info("    ↳ [PAGE NOT FOUND] %s", name)
        return Resolution({place_id: _o("Other (PAGE_NOT_FOUND)", ad_id="", kind=Kind.DEFINITIVE, proceed=False)})
    elif error_code == "PAGE_PRIVATE":
        logger.info("    ↳ [PAGE PRIVATE] %s", name)
        return Resolution({place_id: _o("Other (PAGE_PRIVATE)", ad_id="", kind=Kind.DEFINITIVE, proceed=False)})

    # Unrecognized shape or unknown error code -> ambiguous with raw preview in Ad ID column
    raw_preview = json.dumps(item_list[0])[:300]
    logger.info("    ↳ [UNDEFINED] %s — unrecognized response: %s", name, raw_preview[:100])
    return Resolution({place_id: _o("undefined", ad_id=raw_preview, kind=Kind.AMBIGUOUS, proceed=False)})


def rank(lead):
    return (0 if lead.get("Running Active Ads") == "Yes" else 1,)
