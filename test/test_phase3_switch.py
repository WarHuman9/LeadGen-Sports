"""test/test_phase3_switch.py -- Phase 3 gate tests for Runner, Store, Schema v3, and export."""
import contextlib
import csv
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Ensure repository root is on sys.path regardless of how test is invoked
REPO_ROOT = Path(__file__).resolve().parent if (Path(__file__).resolve().parent / "actors").exists() else Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import actors
import config
import contracts as C
import export
import session_manager as SM
import session_schema as SS
import session_store as ST

GOLDEN_CSV_PATH = REPO_ROOT / "london_sports_academies.csv"
if not GOLDEN_CSV_PATH.exists():
    GOLDEN_CSV_PATH = REPO_ROOT / "New CSV-Current" / "london_sports_academies.csv"
FIXTURES_DIR = REPO_ROOT / "test" / "fixtures" / "golden_oracle"
SESSION_V2_DB = REPO_ROOT / "sessions" / "archive" / "session_20260801_201829.db"


class FakeApifyClient:
    """Mock Apify client for crash/resume and golden replay testing."""

    def __init__(self, responses: dict[str, Any] = None):
        self.responses = responses or {}
        self.starts: list[dict[str, Any]] = []
        self.wait_counts: dict[str, int] = {}

    def start(self, actor_id: str, run_input: dict[str, Any], timeout: Any = None) -> str:
        run_id = f"run_{len(self.starts) + 1}_{actor_id.replace('/', '_')}"
        self.starts.append({"run_id": run_id, "actor_id": actor_id, "run_input": run_input, "timeout": timeout})
        return run_id

    def wait(self, run_id: str) -> tuple[str, Any]:
        self.wait_counts[run_id] = self.wait_counts.get(run_id, 0) + 1
        resp = self.responses.get(run_id, ("SUCCEEDED", []))
        return resp


class TestPhase3Switch(unittest.TestCase):
    def test_schema_v2_refusal(self):
        """Phase 3 Gate: Refuse older schema version files with SessionVersionMismatchError."""
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = Path(tmp.name)

        try:
            # Create a DB with PRAGMA user_version = 2
            conn = sqlite3.connect(str(tmp_path))
            conn.execute("PRAGMA user_version = 2;")
            conn.commit()
            conn.close()

            with self.assertRaises(SS.SessionVersionMismatchError) as ctx:
                SS.init_connection(tmp_path)
            self.assertIn("has schema version 2, expected 3", str(ctx.exception))

            # Opening via SessionStore also refuses v2
            with self.assertRaises(SS.SessionVersionMismatchError):
                ST.SessionStore(tmp_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

    def test_crash_and_resume_no_duplicate_starts(self):
        """Phase 3 Gate: Crash after raw commit resumes without re-calling client.start()."""
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = Path(tmp.name)

        try:
            fake_client = FakeApifyClient()
            prepared = SM.prepare(actors.STAGES)
            store = ST.SessionStore.create(tmp_path, "session_test", prepared.snapshot, prepared.fingerprints)

            # 1. Spawn a lead
            lead_raw = {
                "place_id": "test_lead_1",
                "Business Name": "Test Tennis Club",
                "Website": "https://testtennis.com",
                "Instagram URL": "https://instagram.com/testtennis",
                "Instagram Handle": "testtennis",
                "Facebook URL": "https://facebook.com/testtennis",
                "Instagram Proceed": True,
            }
            with store.conn:
                store.conn.execute(
                    "INSERT INTO leads (place_id, source_json, created_at) VALUES (?, ?, ?)",
                    ("test_lead_1", json.dumps(lead_raw), "2026-11-23T00:00:00Z"),
                )
                store.conn.execute(
                    "INSERT INTO lead_stage (place_id, stage_key, status, outcome_kind, fields_json, completed_at) "
                    "VALUES ('test_lead_1', 'maps', 'settled', 'definitive', '{}', '2026-11-23T00:00:00Z')",
                )
                store.conn.execute(
                    "INSERT INTO lead_stage (place_id, stage_key, status, outcome_kind, fields_json, completed_at) "
                    "VALUES ('test_lead_1', 'links', 'settled', 'definitive', '{}', '2026-11-23T00:00:00Z')",
                )
                store.conn.execute(
                    "INSERT INTO lead_stage (place_id, stage_key, status, outcome_kind, fields_json, completed_at) "
                    "VALUES ('test_lead_1', 'social', 'settled', 'definitive', '{\"Instagram Proceed\": true, \"Passed Filter Check\": \"Yes\"}', '2026-11-23T00:00:00Z')",
                )

            # Record completed call for maps so source stage does not plan a new run
            maps_call = store.new_call("maps", C.Call("maps", {}, ()), 1)
            store.apply_call(maps_call, "maps", actors.maps.FIELDS, outcomes={}, spawn=())

            # 2. Simulate started call for ads stage that was persisted before crash
            call_rec = store.new_call("ads", C.Call("test_lead_1", {"urls": [{"url": "https://facebook.com/testtennis"}]}, ("test_lead_1",)), 1)
            store.set_run_id(call_rec, "run_in_flight_123")

            # Configure client to answer for this run
            fake_client.responses["run_in_flight_123"] = ("SUCCEEDED", [{"ad_archive_id": "999"}])

            # Mock links open_executor to avoid launching 30s real browser in unit test
            @contextlib.contextmanager
            def mock_open_executor(cfg):
                yield C.Executor(run=lambda c: [], stats={})

            orig_open_exec = actors.links.open_executor
            actors.links.open_executor = mock_open_executor

            try:
                prepared = SM.prepare(actors.STAGES)
                runner = SM.Runner(store, fake_client, prepared, now=datetime(2026, 8, 1, tzinfo=timezone.utc))

                # Run should resume the started call and NOT make a second start()
                runner.run()

                # Verify no new start was initiated
                self.assertEqual(len(fake_client.starts), 0)
                self.assertEqual(fake_client.wait_counts.get("run_in_flight_123"), 1)

                # Verify lead was settled
                settled = store.kinds_by_lead()
                self.assertEqual(settled["test_lead_1"]["ads"], "definitive")
                self.assertEqual(store.leads["test_lead_1"]["Running Active Ads"], "Yes")
                self.assertEqual(store.leads["test_lead_1"]["Ad ID (Manual Verify)"], "999")
            finally:
                actors.links.open_executor = orig_open_exec
        finally:
            if 'store' in locals():
                store.close()
            if tmp_path.exists():
                tmp_path.unlink()

    def test_drift_gate_blocks_modified_run_input_with_progress(self):
        """Drift gate prevents resume if DRIFT_GATED stage run_input changes after progress."""
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = Path(tmp.name)

        try:
            store = ST.SessionStore.create(tmp_path, "session_drift", {})
            prepared1 = SM.prepare(actors.STAGES)

            runner1 = SM.Runner(store, FakeApifyClient(), prepared1)
            # Record progress for ads
            with store.conn:
                store.conn.execute(
                    "INSERT INTO lead_stage (place_id, stage_key, status, outcome_kind, fields_json, completed_at) "
                    "VALUES ('p1', 'ads', 'settled', 'definitive', '{}', '2026-11-23T00:00:00Z')"
                )

            # Now prepare with changed ads run_input
            modified_cfg = dict(config.STAGE_CONFIGS)
            modified_cfg["ads"] = dict(modified_cfg["ads"])
            modified_cfg["ads"]["run_input"] = {"changed": True}

            prepared2 = SM.prepare(actors.STAGES, stage_configs=modified_cfg)
            with self.assertRaises(SM.SessionConfigMismatchError) as ctx:
                SM.Runner(store, FakeApifyClient(), prepared2)
            self.assertIn("config run_input for stage 'ads' changed", str(ctx.exception))
        finally:
            if 'store' in locals():
                store.close()
            if tmp_path.exists():
                tmp_path.unlink()

    def test_golden_csv_end_to_end_parity(self):
        """Phase 3 Gate: Replay full golden run via Store and export to verify exact field equality."""
        if not GOLDEN_CSV_PATH.exists():
            self.skipTest("Golden CSV not found.")

        # Read golden CSV rows
        with open(GOLDEN_CSV_PATH, "r", encoding="utf-8-sig") as f:
            golden_rows = list(csv.DictReader(f))

        places_file = FIXTURES_DIR / "golden_places.json"
        if places_file.exists():
            places_data = json.loads(places_file.read_text(encoding="utf-8"))
            legacy_places = [
                (
                    p["place_id"], json.dumps(p["raw_maps"]), p["instagram_url"], p["instagram_handle"],
                    p["facebook_url"], p["playwright_status"], p["fallback_status"],
                    p["passed_filter_check"], p["running_active_ads"], p["instagram_followers"],
                    p["last_post_date"], p["ad_id"]
                )
                for p in places_data
            ]
        elif SESSION_V2_DB.exists():
            conn_v2 = sqlite3.connect(str(SESSION_V2_DB))
            cur_v2 = conn_v2.cursor()
            cur_v2.execute("""
                SELECT place_id, raw_maps_json, instagram_url, instagram_handle,
                       facebook_url, playwright_status, fallback_status,
                       passed_filter_check, running_active_ads, instagram_followers,
                       last_post_date, ad_id
                FROM places
            """)
            legacy_places = cur_v2.fetchall()
            conn_v2.close()
        else:
            self.skipTest("Neither golden places fixture nor session DB found.")

        # Replay database
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = Path(tmp.name)

        try:
            # Populate v3 store
            store = ST.SessionStore.create(tmp_path, "session_golden_v3", {})
            for row in legacy_places:
                (
                    pid, raw_maps_json, ig_url, ig_handle,
                    fb_url, pw_status, fb_status,
                    passed_filter, running_ads, ig_followers,
                    last_post, ad_id
                ) = row

                maps_item = json.loads(raw_maps_json)
                maps_lead = {
                    "place_id": pid,
                    "Business Name": str(maps_item.get("title", "")),
                    "Website": str(maps_item.get("website", "")),
                    "Maps Place URL": maps_item.get("url") or "",
                    "Total Score": maps_item.get("totalScore") if maps_item.get("totalScore") is not None else "",
                    "Reviews Count": maps_item.get("reviewsCount") if maps_item.get("reviewsCount") is not None else "",
                    "raw_maps_json": maps_item,
                    "permanently_closed": maps_item.get("permanentlyClosed") is True,
                }
                # 1. maps stage
                maps_outcome = C.Outcome(
                    {
                        "Business Name": maps_lead["Business Name"],
                        "Website": maps_lead["Website"],
                        "Maps Place URL": maps_lead["Maps Place URL"],
                        "Total Score": maps_lead["Total Score"],
                        "Reviews Count": maps_lead["Reviews Count"],
                    },
                    C.Kind.DEFINITIVE,
                )
                store.apply_call(
                    {"id": 1}, "maps", actors.maps.FIELDS,
                    outcomes={pid: maps_outcome},
                    spawn=(maps_lead,)
                )

                # 2. links stage
                links_kind = C.Kind.DEFINITIVE if (ig_url or fb_url) else C.Kind.SKIPPED
                store.settle(
                    "links", actors.links.FIELDS, pid,
                    C.Outcome({
                        "Instagram URL": ig_url,
                        "Instagram Handle": ig_handle,
                        "Facebook URL": fb_url,
                        "Playwright Status": pw_status or "",
                        "Fallback Status": fb_status or "",
                    }, links_kind)
                )

                # 3. social stage
                social_kind = C.Kind.DEFINITIVE if (passed_filter and "undefined" not in passed_filter) else (
                    C.Kind.SKIPPED if not ig_handle else C.Kind.AMBIGUOUS
                )
                store.settle(
                    "social", actors.social.FIELDS, pid,
                    C.Outcome({
                        "Instagram Followers": ig_followers,
                        "Last Post Date": last_post or "Unknown",
                        "Passed Filter Check": passed_filter or "No",
                        "Instagram Proceed": passed_filter == "Yes",
                    }, social_kind)
                )

                # 4. ads stage
                ads_kind = C.Kind.DEFINITIVE if (running_ads in ("Yes", "No (Page Exists, No Active Ads)")) else (
                    C.Kind.SKIPPED if (not fb_url or passed_filter != "Yes") else C.Kind.AMBIGUOUS
                )
                store.settle(
                    "ads", actors.ads.FIELDS, pid,
                    C.Outcome({
                        "Running Active Ads": running_ads or "Not Checked",
                        "Ad ID (Manual Verify)": ad_id or "",
                    }, ads_kind)
                )

            # Export rows
            all_leads = store.all_leads()
            kinds = store.kinds_by_lead()
            exported_rows = export.ordered_rows(all_leads, kinds, actors.STAGES, actors.RANK_ORDER)
            cols = export.columns(actors.STAGES, actors.CSV_COLUMNS)

            self.assertEqual(len(exported_rows), len(golden_rows))
            self.assertEqual(cols, list(golden_rows[0].keys()))

            # Verify field equality for every lead by Maps Place URL (100% unique per lead)
            golden_by_url = {r["Maps Place URL"]: r for r in golden_rows}
            for exp_row in exported_rows:
                place_url = exp_row["Maps Place URL"]
                self.assertIn(place_url, golden_by_url)
                gold = golden_by_url[place_url]
                for col in cols:
                    self.assertEqual(
                        str(exp_row.get(col, "")),
                        str(gold.get(col, "")),
                        f"Mismatch in business {exp_row.get('Business Name')!r} for column {col!r}: got {exp_row.get(col)!r}, expected {gold.get(col)!r}",
                    )
        finally:
            if 'store' in locals():
                store.close()
            if tmp_path.exists():
                tmp_path.unlink()


if __name__ == "__main__":
    unittest.main()
