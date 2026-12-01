"""actors/maps.py -- Google Maps source stage module.
Creates leads. Runs once (call history), union-only spawn, aborts on failed-empty.
"""
import logging
from contracts import Call, CallAborted, Kind, Outcome, Resolution
import session_helpers as H

logger = logging.getLogger(__name__)

KEY, ACTOR_ID, MAX_ATTEMPTS, DRIFT_GATED = "maps", "compass/crawler-google-places", 1, False
STREAM_LOGS = True
FIELDS = ("Business Name", "Website", "Maps Place URL", "Total Score", "Reviews Count")
NEEDS = frozenset()
DEFAULTS = {"Website": "", "Maps Place URL": "", "Total Score": "", "Reviews Count": ""}


def describe(block):
    ext = block.get("extras") or {}
    geo = ext.get("custom_geolocation")
    return {
        "keywords": ext.get("search_keywords"),
        "location": ext.get("location_query"),
        "polygon_labels": ext.get("polygon_labels"),
        "geo_hash": H.polygon_content_hash(geo) if geo else None,
    }


def skip(lead, cfg):
    return None


def plan(pending, cfg, history):
    if history:
        return []  # source stage: runs once per session
    ext = cfg.get("extras") or {}
    req = dict(cfg.get("run_input", {}))
    if ext.get("custom_geolocation"):
        req["customGeolocation"] = ext["custom_geolocation"]
    elif ext.get("location_query"):
        req["locationQuery"] = ext["location_query"]
    if ext.get("category_filter_words"):
        req["categoryFilterWords"] = list(ext["category_filter_words"])
    return [Call("maps", req, ())]


def resolve(call, leads, items, ctx):
    if not items:
        if ctx.status != "SUCCEEDED":
            # failed-empty: abort so it is re-planned on resume and never enters history (B-3/D-29)
            raise CallAborted(f"failed-empty maps run (status={ctx.status})", halt_stage=True)
        # Genuinely empty area on SUCCEEDED: completes with 0 leads spawned
        logger.warning("⚠️ [MAPS] Maps returned 0 places for this query (status=SUCCEEDED).")
        return Resolution({}, spawn=(), retry=False)
    spawn = []
    outcomes = {}
    for item in items:
        place_id = str(item.get("placeId") or H.stable_content_hash_id(item))
        title = str(item.get("title", ""))
        website = str(item.get("website", ""))
        maps_url = item.get("url") or ""
        total_score = item.get("totalScore") if item.get("totalScore") is not None else ""
        reviews_count = item.get("reviewsCount") if item.get("reviewsCount") is not None else ""
        lead = {
            "place_id": place_id,
            "Business Name": title,
            "Website": website,
            "Maps Place URL": maps_url,
            "Total Score": total_score,
            "Reviews Count": reviews_count,
            "raw_maps_json": item,
            "permanently_closed": item.get("permanentlyClosed") is True,
        }
        spawn.append(lead)
        outcomes[place_id] = Outcome(
            {
                "Business Name": title,
                "Website": website,
                "Maps Place URL": maps_url,
                "Total Score": total_score,
                "Reviews Count": reviews_count,
            },
            Kind.DEFINITIVE,
            True,
        )
    logger.info("✅ [MAPS] Extracted %d place(s) (status=%s).", len(spawn), ctx.status)
    return Resolution(outcomes, spawn=tuple(spawn))


def rank(lead):
    return (str(lead.get("Business Name") or "").lower(),)
