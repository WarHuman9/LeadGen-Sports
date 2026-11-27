"""
test/test_phase0_replay.py -- Phase 0 replay test suite.

Verifies pure stage functions against fixtures covering all classification
classes, recency boundaries, skipped outcomes, determinism, and chain hand-off.
"""
import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
import contracts as C
from actors import ads, links, maps, social
from test.replay_harness import (
    FIXTURES_DIR,
    assert_determinism,
    assert_replay_matches,
    load_json,
    make_call_context,
    replay_stage_resolution,
)


class TestSocialReplay(unittest.TestCase):
    def setUp(self):
        self.stage = social
        self.fixture_dir = FIXTURES_DIR / "social"
        self.leads = load_json(self.fixture_dir / "leads.json")
        self.raw = load_json(self.fixture_dir / "raw.json")
        self.call_meta = load_json(self.fixture_dir / "call.json")
        self.expected = load_json(self.fixture_dir / "expected.json")
        self.ctx = make_call_context(self.call_meta, cfg={"run_input": {}})

    def test_social_replay_all_classes(self):
        outcomes, _ = replay_stage_resolution(self.stage, self.leads, self.raw, self.ctx)
        assert_replay_matches(self, self.stage, outcomes, self.expected)

    def test_social_determinism(self):
        assert_determinism(self, self.stage, self.leads, self.raw, self.ctx)


class TestAdsReplay(unittest.TestCase):
    def setUp(self):
        self.stage = ads
        self.fixture_dir = FIXTURES_DIR / "ads"
        self.leads = load_json(self.fixture_dir / "leads.json")
        self.raw = load_json(self.fixture_dir / "raw.json")
        self.call_meta = load_json(self.fixture_dir / "call.json")
        self.expected = load_json(self.fixture_dir / "expected.json")
        self.cfg = {"run_input": {}, "extras": {"ad_id_fields": ["ad_archive_id", "adArchiveID", "adId", "id"]}}
        self.ctx = make_call_context(self.call_meta, cfg=self.cfg)

    def test_ads_replay_all_classes(self):
        outcomes, _ = replay_stage_resolution(self.stage, self.leads, self.raw, self.ctx)
        assert_replay_matches(self, self.stage, outcomes, self.expected)

    def test_ads_determinism(self):
        assert_determinism(self, self.stage, self.leads, self.raw, self.ctx)


class TestChainHandoff(unittest.TestCase):
    """Verify that IG -> Ads handoff lives entirely in the stage contracts with no main script glue."""

    def test_social_to_ads_chain(self):
        leads = [
            {"place_id": "c1", "Instagram Handle": "acadone", "Facebook URL": "https://facebook.com/c1"},
            {"place_id": "c2", "Instagram Handle": "tinyclub", "Facebook URL": "https://facebook.com/c2"},
            {"place_id": "c3", "Instagram Handle": "acadone", "Facebook URL": "https://facebook.com/groups/c3"},
            {"place_id": "c4", "Instagram Handle": "acadone"},
        ]
        raw_ig = load_json(FIXTURES_DIR / "social" / "raw.json")
        ctx_ig = make_call_context(load_json(FIXTURES_DIR / "social" / "call.json"), cfg={"run_input": {}})

        # Step 1: Run Social stage
        ig_outcomes, _ = replay_stage_resolution(social, leads, raw_ig, ctx_ig)
        for lead in leads:
            pid = lead["place_id"]
            lead.update(ig_outcomes[pid].fields)
            lead["Instagram Proceed"] = ig_outcomes[pid].proceed

        # Step 2: Run Ads stage
        raw_ads = {"c1": [{"ad_archive_id": "ad_999"}]}
        ctx_ads = make_call_context(load_json(FIXTURES_DIR / "ads" / "call.json"), cfg={"extras": {"ad_id_fields": ["ad_archive_id"]}})
        ads_outcomes, _ = replay_stage_resolution(ads, leads, raw_ads, ctx_ads)

        # Assert outcomes
        self.assertEqual(ads_outcomes["c1"].fields["Running Active Ads"], "Yes")
        self.assertEqual(ads_outcomes["c1"].kind, C.Kind.DEFINITIVE)

        # Low followers on IG -> Skipped in Ads
        self.assertEqual(ads_outcomes["c2"].fields["Running Active Ads"], "Skipped (Low Follower Count)")
        self.assertEqual(ads_outcomes["c2"].kind, C.Kind.SKIPPED)

        # Facebook Group -> Skipped in Ads
        self.assertEqual(ads_outcomes["c3"].fields["Running Active Ads"], "Skipped (Facebook Group, Not a Page)")
        self.assertEqual(ads_outcomes["c3"].kind, C.Kind.SKIPPED)

        # No Facebook URL -> Skipped in Ads
        self.assertEqual(ads_outcomes["c4"].fields["Running Active Ads"], "No Facebook URL Found")
        self.assertEqual(ads_outcomes["c4"].kind, C.Kind.SKIPPED)


class TestSyntheticOracleReplay(unittest.TestCase):
    """Test all synthetic edge cases against legacy oracle expectations (D-35, D-36)."""

    def setUp(self):
        self.oracle_dir = REPO_ROOT / "test" / "fixtures" / "golden_oracle"
        self.synthetics = load_json(self.oracle_dir / "synthetic_cases.json")
        self.expected = load_json(self.oracle_dir / "expected_oracle.json")
        self.eval_time = datetime(2026, 8, 1, 14, 48, 29, tzinfo=timezone.utc)

    def test_all_synthetic_social_classes(self):
        """Verify social stage resolution matches legacy oracle on all classes and boundaries."""
        cases = self.synthetics["social"]
        exp_cases = self.expected["synthetic"]["social"]

        for name, case_data in cases.items():
            with self.subTest(case=name):
                profile = case_data["input"]
                h = profile.get("username", name)
                lead = {"place_id": name, "Instagram Handle": h}
                call = C.Call("batch", {}, (name,))
                ctx = C.CallContext({}, "SUCCEEDED", 1, self.eval_time)

                # Add inputUrl if not present
                raw_item = dict(profile)
                if "inputUrl" not in raw_item:
                    raw_item["inputUrl"] = f"https://www.instagram.com/{h}/"

                res = social.resolve(call, [lead], [raw_item], ctx)
                self.assertIn(name, res.outcomes)
                outcome = res.outcomes[name]
                exp = exp_cases[name]

                self.assertEqual(
                    outcome.fields.get("Passed Filter Check"),
                    exp["passed_filter_check"],
                    f"Case {name}: label mismatch",
                )
                self.assertEqual(
                    outcome.proceed,
                    exp["passed_shortlist"],
                    f"Case {name}: proceed mismatch",
                )
                if exp["instagram_followers"] is not None:
                    self.assertEqual(
                        outcome.fields.get("Instagram Followers"),
                        exp["instagram_followers"],
                        f"Case {name}: followers mismatch",
                    )
                if exp["last_post_date"] is not None:
                    self.assertEqual(
                        outcome.fields.get("Last Post Date"),
                        exp["last_post_date"],
                        f"Case {name}: last post mismatch",
                    )

    def test_all_synthetic_ads_classes(self):
        """Verify ads stage resolution matches legacy oracle on all cases (B-4 / D-32)."""
        cases = self.synthetics["ads"]
        exp_cases = self.expected["synthetic"]["ads"]
        cfg = {"extras": {"ad_id_fields": ["ad_archive_id", "adArchiveID", "adId", "id"]}}

        for name, case_data in cases.items():
            with self.subTest(case=name):
                items = case_data["input"]
                lead = {"place_id": name, "Facebook URL": "https://facebook.com/test"}
                call = C.Call(name, {}, (name,))
                ctx = C.CallContext(cfg, "SUCCEEDED", 1, self.eval_time)

                res = ads.resolve(call, [lead], items, ctx)
                self.assertIn(name, res.outcomes)
                outcome = res.outcomes[name]
                exp = exp_cases[name]

                self.assertEqual(
                    outcome.fields.get("Running Active Ads"),
                    exp["running_active_ads"],
                    f"Case {name}: running ads label mismatch",
                )
                self.assertEqual(
                    outcome.fields.get("Ad ID (Manual Verify)"),
                    exp["ad_id"],
                    f"Case {name}: ad id mismatch",
                )


if __name__ == "__main__":
    unittest.main()
