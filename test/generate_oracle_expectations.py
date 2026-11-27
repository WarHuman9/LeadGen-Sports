"""
test/generate_oracle_expectations.py -- Oracle expectations generator (D-35, D-36).

Runs legacy classification functions from actors/_legacy.py against:
  1. Golden session raw data (82 Maps items, 33 IG batch profiles, 27 Ads responses).
  2. Synthetic boundary and edge cases (all classes from Appendix B-2 #3).

Writes committed fixtures to test/fixtures/golden_oracle/:
  - raw_maps.json
  - raw_instagram.json
  - golden_places.json
  - synthetic_cases.json
  - expected_oracle.json
"""
from __future__ import annotations

import csv
import json
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import actors._legacy as legacy

FIXTURES_DIR = REPO_ROOT / "test" / "fixtures" / "golden_oracle"
FIXTURES_DIR.mkdir(parents=True, exist_ok=True)

SESSION_DB_PATH = REPO_ROOT / "sessions" / "archive" / "session_20260801_201829.db"
GOLDEN_CSV_PATH = REPO_ROOT / "london_sports_academies.csv"
if not GOLDEN_CSV_PATH.exists():
    GOLDEN_CSV_PATH = REPO_ROOT / "New CSV-Current" / "london_sports_academies.csv"


def extract_golden_raw():
    if not SESSION_DB_PATH.exists():
        print(f"Warning: {SESSION_DB_PATH} not found, skipping extraction from DB.")
        return

    conn = sqlite3.connect(SESSION_DB_PATH)
    cur = conn.cursor()

    # 1. Execution timestamp
    cur.execute("SELECT started_at FROM execution_log LIMIT 1")
    eval_time_str = cur.fetchone()[0]

    # 2. Places
    cur.execute("""
        SELECT place_id, raw_maps_json, instagram_url, instagram_handle,
               facebook_url, playwright_status, fallback_status,
               step2_completed_at, passed_filter_check, running_active_ads,
               instagram_followers, last_post_date, ad_id, ads_run_id,
               step4_completed_at
        FROM places
        ORDER BY place_id ASC
    """)
    db_places = cur.fetchall()

    raw_maps = []
    golden_places = []
    for row in db_places:
        pid, raw_maps_str, ig_url, ig_handle, fb_url, pw_status, fb_status, \
            s2_done, passed_filter, running_ads, ig_followers, last_post, \
            ad_id, ads_run_id, s4_done = row
        maps_item = json.loads(raw_maps_str)
        raw_maps.append(maps_item)
        golden_places.append({
            "place_id": pid,
            "raw_maps": maps_item,
            "instagram_url": ig_url,
            "instagram_handle": ig_handle,
            "facebook_url": fb_url,
            "playwright_status": pw_status,
            "fallback_status": fb_status,
            "passed_filter_check": passed_filter,
            "running_active_ads": running_ads,
            "instagram_followers": ig_followers,
            "last_post_date": last_post,
            "ad_id": ad_id,
            "ads_run_id": ads_run_id,
        })

    # 3. Instagram batch
    cur.execute("SELECT raw_results_json FROM instagram_batch LIMIT 1")
    ig_raw_str = cur.fetchone()[0]
    raw_instagram = json.loads(ig_raw_str)

    conn.close()

    # Save extracted fixtures
    (FIXTURES_DIR / "raw_maps.json").write_text(json.dumps(raw_maps, indent=2), encoding="utf-8")
    (FIXTURES_DIR / "raw_instagram.json").write_text(json.dumps(raw_instagram, indent=2), encoding="utf-8")
    (FIXTURES_DIR / "golden_places.json").write_text(json.dumps(golden_places, indent=2), encoding="utf-8")
    print(f"Extracted {len(raw_maps)} maps items, {len(raw_instagram)} IG items, and {len(golden_places)} places.")


def build_synthetic_cases(eval_time: datetime) -> dict[str, Any]:
    """Generate high-density synthetic cases covering all Appendix B-2 #3 classes."""
    recent_ts = (eval_time - timedelta(days=30)).isoformat()
    boundary_209_ts = (eval_time - timedelta(days=209)).isoformat()
    boundary_210_ts = (eval_time - timedelta(days=210)).isoformat()
    boundary_211_ts = (eval_time - timedelta(days=211)).isoformat()

    social_cases = {
        # Follower boundaries
        "follower_419": {
            "input": {"username": "f419", "followersCount": 419, "latestPosts": [{"timestamp": recent_ts}]},
            "expected_label": "No (Below 420 Followers)",
            "expected_proceed": False,
        },
        "follower_420": {
            "input": {"username": "f420", "followersCount": 420, "latestPosts": [{"timestamp": recent_ts}]},
            "expected_label": "Yes (Only 1 Posts Found)",
            "expected_proceed": True,
        },
        "follower_89999": {
            "input": {"username": "f89999", "followersCount": 89999, "latestPosts": [{"timestamp": recent_ts}]},
            "expected_label": "Yes (Only 1 Posts Found)",
            "expected_proceed": True,
        },
        "follower_90000": {
            "input": {"username": "f90000", "followersCount": 90000, "latestPosts": [{"timestamp": recent_ts}]},
            "expected_label": "Yes (Only 1 Posts Found)",
            "expected_proceed": True,
        },
        "follower_90001": {
            "input": {"username": "f90001", "followersCount": 90001, "latestPosts": [{"timestamp": recent_ts}]},
            "expected_label": "No (Above 90K Followers)",
            "expected_proceed": False,
        },
        # Recency boundaries (with 12 posts so no suffix)
        "recency_209": {
            "input": {"username": "r209", "followersCount": 1000, "latestPosts": [{"timestamp": boundary_209_ts}] * 12},
            "expected_label": "Yes",
            "expected_proceed": True,
        },
        "recency_210": {
            "input": {"username": "r210", "followersCount": 1000, "latestPosts": [{"timestamp": boundary_210_ts}] * 12},
            "expected_label": "Yes",
            "expected_proceed": True,
        },
        "recency_211": {
            "input": {"username": "r211", "followersCount": 1000, "latestPosts": [{"timestamp": boundary_211_ts}] * 12},
            "expected_label": "No (Last Post > 210 Days Ago)",
            "expected_proceed": False,
        },
        # Post counts and suffix
        "posts_5": {
            "input": {"username": "p5", "followersCount": 1000, "latestPosts": [{"timestamp": recent_ts}] * 5},
            "expected_label": "Yes (Only 5 Posts Found)",
            "expected_proceed": True,
        },
        "posts_0_empty_list": {
            "input": {"username": "p0", "followersCount": 1000, "latestPosts": []},
            "expected_label": "No Posts Yet",
            "expected_proceed": False,
        },
        # Timestamps: pre-2010 epoch & integer dates
        "timestamp_pre_2010_epoch": {
            "input": {"username": "ts_epoch", "followersCount": 1000, "latestPosts": [{"timestamp": 31536000}]},
            "expected_label": "No (No Posts Yet)",
            "expected_proceed": False,
        },
        "timestamp_integer_date": {
            "input": {"username": "ts_int", "followersCount": 1000, "latestPosts": [{"timestamp": 20240101}]},
            "expected_label": "No (No Posts Yet)",
            "expected_proceed": False,
        },
        # Special statuses
        "status_private": {
            "input": {"username": "priv", "private": True, "followersCount": 1000},
            "expected_label": "Other (Private)",
            "expected_proceed": False,
        },
        "status_restricted": {
            "input": {"username": "restr", "error": "restricted"},
            "expected_label": "Other (Restricted)",
            "expected_proceed": False,
        },
        "status_not_found": {
            "input": {"username": "nf", "error": "not_found"},
            "expected_label": "Other (Not Found)",
            "expected_proceed": False,
        },
        "status_ngo": {
            "input": {"username": "ngo", "biography": "Official charity and non-profit sports", "followersCount": 1000},
            "expected_label": "Other (NGO/Non-Profit)",
            "expected_proceed": False,
        },
    }

    ads_cases = {
        "ads_none_dataset": {
            "input": None,
            "expected_running_ads": "undefined",
            "expected_ad_id": "No dataset ID returned",
            "expected_kind": "ambiguous",
        },
        "ads_empty_dataset": {
            "input": [],
            "expected_running_ads": "undefined",
            "expected_ad_id": "Empty dataset returned",
            "expected_kind": "ambiguous",
        },
        "ads_real_ad_hit": {
            "input": [{"ad_archive_id": "99999"}],
            "expected_running_ads": "Yes",
            "expected_ad_id": "99999",
            "expected_kind": "definitive",
        },
        "ads_error_item_then_ad": {
            "input": [{"errorCode": "ADS_NOT_FOUND"}, {"adArchiveID": "88888"}],
            "expected_running_ads": "Yes",
            "expected_ad_id": "88888",
            "expected_kind": "definitive",
        },
        "ads_not_found": {
            "input": [{"errorCode": "ADS_NOT_FOUND"}],
            "expected_running_ads": "No (Page Exists, No Active Ads)",
            "expected_ad_id": "",
            "expected_kind": "definitive",
        },
        "ads_page_not_found": {
            "input": [{"errorCode": "PAGE_NOT_FOUND"}],
            "expected_running_ads": "Other (PAGE_NOT_FOUND)",
            "expected_ad_id": "",
            "expected_kind": "definitive",
        },
        "ads_page_private": {
            "input": [{"errorCode": "PAGE_PRIVATE"}],
            "expected_running_ads": "Other (PAGE_PRIVATE)",
            "expected_ad_id": "",
            "expected_kind": "definitive",
        },
        "ads_unrecognized_shape": {
            "input": [{"foo": 1, "bar": "baz"}],
            "expected_running_ads": "undefined",
            "expected_ad_id": json.dumps({"foo": 1, "bar": "baz"})[:300],
            "expected_kind": "ambiguous",
        },
        "ads_weird_error": {
            "input": [{"errorCode": "WEIRD_CODE"}],
            "expected_running_ads": "undefined",
            "expected_ad_id": json.dumps({"errorCode": "WEIRD_CODE"})[:300],
            "expected_kind": "ambiguous",
        },
    }

    for c in social_cases.values():
        h = c["input"].get("username", "test")
        c["input"].setdefault("inputUrl", f"https://www.instagram.com/{h}/")

    return {"social": social_cases, "ads": ads_cases}


def run_legacy_oracle():
    """Execute legacy classification functions and generate expected_oracle.json."""
    eval_time = datetime(2026, 8, 1, 14, 48, 29, tzinfo=timezone.utc)
    ad_id_fields = ["ad_archive_id", "adArchiveID", "adId", "id"]

    synthetics = build_synthetic_cases(eval_time)
    (FIXTURES_DIR / "synthetic_cases.json").write_text(json.dumps(synthetics, indent=2), encoding="utf-8")

    oracle: dict[str, Any] = {"synthetic": {"social": {}, "ads": {}}, "golden": {"social": {}, "ads": {}}}

    # 1. Evaluate synthetic social cases via legacy
    for name, c in synthetics["social"].items():
        profile = c["input"]
        handle, override, usable = legacy.classify_ig_batch_item(profile)
        if override:
            oracle["synthetic"]["social"][name] = {
                "instagram_followers": None,
                "last_post_date": "Unknown",
                "passed_filter_check": override,
                "passed_shortlist": False,
                "running_active_ads": "Skipped (No Usable IG Data)",
            }
        elif usable:
            res = legacy.evaluate_ig_profile(usable, eval_time)
            oracle["synthetic"]["social"][name] = {
                "instagram_followers": res["instagram_followers"],
                "last_post_date": res["last_post_date"],
                "passed_filter_check": res["passed_filter_check"],
                "passed_shortlist": res["passed_shortlist"],
                "running_active_ads": res["running_active_ads"],
            }

    # 2. Evaluate synthetic ads cases via legacy
    for name, c in synthetics["ads"].items():
        items = c["input"]
        running_ads, ad_id = legacy.classify_ad_results(items, ad_id_fields)
        oracle["synthetic"]["ads"][name] = {
            "running_active_ads": running_ads,
            "ad_id": ad_id,
        }

    # 3. Evaluate golden raw IG items via legacy
    raw_ig_path = FIXTURES_DIR / "raw_instagram.json"
    if raw_ig_path.exists():
        raw_ig = json.loads(raw_ig_path.read_text(encoding="utf-8"))
        for item in raw_ig:
            handle = legacy.extract_ig_identity(item)
            if handle:
                _, override, usable = legacy.classify_ig_batch_item(item)
                if override:
                    oracle["golden"]["social"][handle] = {
                        "instagram_followers": None,
                        "last_post_date": "Unknown",
                        "passed_filter_check": override,
                        "passed_shortlist": False,
                        "running_active_ads": "Skipped (No Usable IG Data)",
                    }
                elif usable:
                    res = legacy.evaluate_ig_profile(usable, eval_time)
                    oracle["golden"]["social"][handle] = {
                        "instagram_followers": res["instagram_followers"],
                        "last_post_date": res["last_post_date"],
                        "passed_filter_check": res["passed_filter_check"],
                        "passed_shortlist": res["passed_shortlist"],
                        "running_active_ads": res["running_active_ads"],
                    }

    # Write oracle expectations
    (FIXTURES_DIR / "expected_oracle.json").write_text(json.dumps(oracle, indent=2), encoding="utf-8")
    print(f"Generated {FIXTURES_DIR / 'expected_oracle.json'}")


if __name__ == "__main__":
    extract_golden_raw()
    run_legacy_oracle()
