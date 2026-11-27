"""
test/test_phase0_golden.py -- Phase 0 Golden Oracle & End-to-End Replay Test.

Uses captured raw run fixtures (D-35) to:
  1. Replay stage resolution through production stage modules (maps, links, social, ads).
  2. Verify byte and field-level parity against the golden CSV (london_sports_academies.csv).
  3. Verify incomplete-session export behavior (R-9).
"""
import csv
import json
import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

# Ensure repository root is on sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent if (Path(__file__).resolve().parent.name == "test") else Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import contracts as C
import export
from actors import ads, links, maps, social

GOLDEN_CSV_PATH = REPO_ROOT / "london_sports_academies.csv"
if not GOLDEN_CSV_PATH.exists():
    GOLDEN_CSV_PATH = REPO_ROOT / "New CSV-Current" / "london_sports_academies.csv"

FIXTURES_DIR = REPO_ROOT / "test" / "fixtures" / "golden_oracle"
SESSION_DB_PATH = REPO_ROOT / "sessions" / "archive" / "session_20260801_201829.db"


class TestPhase0GoldenRun(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # 1. Load golden CSV rows
        if not GOLDEN_CSV_PATH.exists():
            cls.golden_rows = []
            return

        with open(GOLDEN_CSV_PATH, mode="r", encoding="utf-8-sig") as f:
            cls.golden_rows = list(csv.DictReader(f))

        # 2. Load committed fixtures (D-35) or extract from archive DB if missing
        places_fixture = FIXTURES_DIR / "golden_places.json"
        maps_fixture = FIXTURES_DIR / "raw_maps.json"
        ig_fixture = FIXTURES_DIR / "raw_instagram.json"

        if places_fixture.exists() and maps_fixture.exists() and ig_fixture.exists():
            cls.golden_places = json.loads(places_fixture.read_text(encoding="utf-8"))
            cls.raw_maps = json.loads(maps_fixture.read_text(encoding="utf-8"))
            cls.raw_instagram = json.loads(ig_fixture.read_text(encoding="utf-8"))
            cls.eval_time = datetime(2026, 8, 1, 14, 48, 29, tzinfo=timezone.utc)
        elif SESSION_DB_PATH.exists():
            conn = sqlite3.connect(SESSION_DB_PATH)
            cur = conn.cursor()
            cur.execute("SELECT started_at FROM execution_log LIMIT 1")
            row = cur.fetchone()
            cls.eval_time = datetime.fromisoformat(row[0]) if row else datetime(2026, 8, 1, 14, 48, 29, tzinfo=timezone.utc)

            cur.execute("""
                SELECT place_id, raw_maps_json, instagram_url, instagram_handle,
                       facebook_url, playwright_status, fallback_status,
                       passed_filter_check, running_active_ads, instagram_followers,
                       last_post_date, ad_id, ads_run_id
                FROM places
            """)
            db_places = cur.fetchall()
            cls.golden_places = []
            cls.raw_maps = []
            for r in db_places:
                m = json.loads(r[1])
                cls.raw_maps.append(m)
                cls.golden_places.append({
                    "place_id": r[0], "raw_maps": m, "instagram_url": r[2],
                    "instagram_handle": r[3], "facebook_url": r[4],
                    "playwright_status": r[5], "fallback_status": r[6],
                    "passed_filter_check": r[7], "running_active_ads": r[8],
                    "instagram_followers": r[9], "last_post_date": r[10],
                    "ad_id": r[11], "ads_run_id": r[12],
                })

            cur.execute("SELECT raw_results_json FROM instagram_batch LIMIT 1")
            ig_row = cur.fetchone()
            cls.raw_instagram = json.loads(ig_row[0]) if ig_row and ig_row[0] else []
            conn.close()
        else:
            cls.golden_places = []
            cls.raw_maps = []
            cls.raw_instagram = []

    def setUp(self):
        if not self.golden_rows or not self.golden_places:
            self.skipTest("Golden CSV or raw fixtures not available in this environment.")

    def test_golden_dataset_integrity(self):
        """Verify baseline fixture contains all 82 places matching the golden CSV."""
        self.assertEqual(len(self.golden_places), 82)
        self.assertEqual(len(self.golden_rows), 82)

    def test_end_to_end_stage_resolution_parity(self):
        """
        Verify that pure stage resolvers (maps, links, social, ads) replayed against
        raw inputs produce 100% exact parity with the golden CSV (D-35).
        """
        golden_by_url = {r["Maps Place URL"]: r for r in self.golden_rows}
        self.assertEqual(len(golden_by_url), 82)

        # 1. Replay Maps resolution
        maps_call = C.Call("maps", {}, ())
        ctx_maps = C.CallContext({}, "SUCCEEDED", 1, self.eval_time)
        maps_res = maps.resolve(maps_call, [], self.raw_maps, ctx_maps)
        self.assertEqual(len(maps_res.spawn), 82)
        self.assertEqual(len(maps_res.outcomes), 82)

        leads_by_id = {l["place_id"]: dict(l) for l in maps_res.spawn}
        kinds_by_id = {pid: {"maps": "definitive"} for pid in leads_by_id}

        # 2. Replay Links (local executor crawl results from golden session)
        for p in self.golden_places:
            pid = p["place_id"]
            lead = leads_by_id[pid]
            ig_url = p["instagram_url"]
            fb_url = p["facebook_url"]
            pw_status = p["playwright_status"]
            fb_status = p["fallback_status"]

            # Evaluate skip or resolution
            skipped = links.skip(lead, {})
            if skipped is not None:
                lead.update(skipped.fields)
                kinds_by_id[pid]["links"] = skipped.kind.value
            else:
                call_item = {"ig": ig_url, "fb": fb_url, "pw_status": pw_status, "fb_status": fb_status}
                link_res = links.resolve(C.Call(pid, {}, (pid,)), [lead], [call_item], C.CallContext({}, "LOCAL", 1, self.eval_time))
                lead.update(link_res.outcomes[pid].fields)
                kinds_by_id[pid]["links"] = link_res.outcomes[pid].kind.value

        # 3. Replay Social resolution
        leads_with_ig = [l for l in leads_by_id.values() if l.get("Instagram Handle")]
        social_call = C.Call("batch", {}, tuple(l["place_id"] for l in leads_with_ig))
        ctx_social = C.CallContext({}, "SUCCEEDED", 1, self.eval_time)
        social_res = social.resolve(social_call, leads_with_ig, self.raw_instagram, ctx_social)

        for l in leads_by_id.values():
            pid = l["place_id"]
            if pid in social_res.outcomes:
                outcome = social_res.outcomes[pid]
                l.update(outcome.fields)
                l["Instagram Proceed"] = outcome.proceed
                kinds_by_id[pid]["social"] = outcome.kind.value
            else:
                skipped = social.skip(l, {})
                if skipped:
                    l.update(skipped.fields)
                    l["Instagram Proceed"] = skipped.proceed
                    kinds_by_id[pid]["social"] = skipped.kind.value

        # 4. Replay Ads resolution & skips
        cfg_ads = {"extras": {"ad_id_fields": ["ad_archive_id", "adArchiveID", "adId", "id"]}}
        ads_map = {p["place_id"]: p for p in self.golden_places}
        for l in leads_by_id.values():
            pid = l["place_id"]
            p_data = ads_map[pid]
            skipped = ads.skip(l, cfg_ads)
            if skipped is not None:
                l.update(skipped.fields)
                kinds_by_id[pid]["ads"] = skipped.kind.value
            else:
                # Place reached Step 4 Ads
                # In the golden session, 26 places had ADS_NOT_FOUND, 1 had PAGE_PRIVATE
                if p_data["running_active_ads"] == "Other (PAGE_PRIVATE)":
                    raw_ad_item = [{"errorCode": "PAGE_PRIVATE"}]
                elif p_data["ad_id"]:
                    raw_ad_item = [{"ad_archive_id": p_data["ad_id"]}]
                else:
                    raw_ad_item = [{"errorCode": "ADS_NOT_FOUND"}]

                ctx_ads = C.CallContext(cfg_ads, "SUCCEEDED", 1, self.eval_time)
                ads_res = ads.resolve(C.Call(pid, {}, (pid,)), [l], raw_ad_item, ctx_ads)
                l.update(ads_res.outcomes[pid].fields)
                kinds_by_id[pid]["ads"] = ads_res.outcomes[pid].kind.value

        # 5. Export rows and verify exact parity with golden CSV
        stages = [maps, links, social, ads]
        exported_rows = export.ordered_rows(list(leads_by_id.values()), kinds_by_id, stages, ("ads", "social", "maps"))
        cols = export.columns(stages, [
            "Business Name", "Website", "Maps Place URL", "Total Score", "Reviews Count",
            "Instagram URL", "Facebook URL", "Instagram Followers", "Last Post Date",
            "Passed Filter Check", "Running Active Ads", "Ad ID (Manual Verify)",
            "Playwright Status", "Fallback Status",
        ])

        self.assertEqual(len(exported_rows), 82)
        for exp_row in exported_rows:
            url = exp_row["Maps Place URL"]
            self.assertIn(url, golden_by_url)
            gold = golden_by_url[url]
            for c in cols:
                self.assertEqual(
                    str(exp_row.get(c, "")),
                    str(gold.get(c, "")),
                    f"Mismatch in business {exp_row.get('Business Name')!r} for column {c!r}: "
                    f"got {exp_row.get(c)!r}, expected {gold.get(c)!r}",
                )

    def test_incomplete_session_export(self):
        """
        Verify R-9: incomplete session export correctly applies on_pending() and DEFAULTS.
        """
        stages = [maps, links, social, ads]
        lead = {
            "place_id": "test_incomplete",
            "name": "Incomplete Club",
        }
        kinds = {}  # No stages settled yet

        row = export.row_for(lead, kinds, stages)

        self.assertTrue(
            "Pending" in row.get("Playwright Status", ""),
            f"Playwright Status should show pending, got: {row.get('Playwright Status')}"
        )
        self.assertTrue(
            row.get("Passed Filter Check", "").startswith("undefined"),
            f"Passed Filter Check should show undefined, got: {row.get('Passed Filter Check')}"
        )
        self.assertEqual(row.get("Running Active Ads"), "Not Checked")


if __name__ == "__main__":
    unittest.main()
