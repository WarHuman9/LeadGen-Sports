"""test/test_phase2_actors.py -- Phase 2 verification suite for production stage modules in actors/."""
import unittest
from datetime import datetime, timezone
import contracts as C
import actors
from actors import ads, links, maps, social
from test.replay_harness import (
    FIXTURES_DIR,
    assert_determinism,
    assert_replay_matches,
    load_json,
    make_call_context,
    replay_stage_resolution,
)


class TestPhase2Actors(unittest.TestCase):
    def test_contracts_and_registry_validation(self):
        """Verify each stage module conforms to stage protocol and registry passes."""
        for stage in actors.STAGES:
            with self.subTest(stage=stage.KEY):
                C.validate_stage_module(stage)

        # Full registry ordering and field validation
        C.validate_registry(actors.STAGES)
        self.assertEqual([s.KEY for s in actors.STAGES], ["maps", "links", "social", "ads"])

    def test_social_replay_vs_fixtures(self):
        """Verify social stage against fixtures covering all classification boundaries."""
        fixture_dir = FIXTURES_DIR / "social"
        leads = load_json(fixture_dir / "leads.json")
        raw = load_json(fixture_dir / "raw.json")
        call_meta = load_json(fixture_dir / "call.json")
        expected = load_json(fixture_dir / "expected.json")
        ctx = make_call_context(call_meta, cfg={"run_input": {}})

        outcomes, _ = replay_stage_resolution(social, leads, raw, ctx)
        assert_replay_matches(self, social, outcomes, expected)
        assert_determinism(self, social, leads, raw, ctx)

    def test_social_plan_deduplicates_repeated_instagram_profiles(self):
        leads = [
            {"place_id": "p1", "Instagram Handle": "club_one"},
            {"place_id": "p2", "Instagram Handle": "club_two"},
            {"place_id": "p3", "Instagram Handle": "club_one"},
        ]

        call = social.plan(leads, {"run_input": {"resultsType": "details"}}, [])[0]

        self.assertEqual(
            call.request["directUrls"],
            [
                "https://www.instagram.com/club_one/",
                "https://www.instagram.com/club_two/",
            ],
        )
        self.assertEqual(call.request["resultsLimit"], 2)
        self.assertEqual(call.covers, ("p1", "p2", "p3"))

    def test_ads_replay_vs_fixtures(self):
        """Verify ads stage against fixtures covering all active status classes."""
        fixture_dir = FIXTURES_DIR / "ads"
        leads = load_json(fixture_dir / "leads.json")
        raw = load_json(fixture_dir / "raw.json")
        call_meta = load_json(fixture_dir / "call.json")
        expected = load_json(fixture_dir / "expected.json")
        ctx = make_call_context(call_meta, cfg={"run_input": {}, "extras": {"ad_id_fields": ["ad_archive_id"]}})

        outcomes, _ = replay_stage_resolution(ads, leads, raw, ctx)
        assert_replay_matches(self, ads, outcomes, expected)
        assert_determinism(self, ads, leads, raw, ctx)

    def test_maps_plan_and_resolve(self):
        """Verify maps source stage planning and lead spawning."""
        cfg = {
            "run_input": {"searchStringsArray": ["sports academy"]},
            "extras": {
                "location_query": "London, UK",
                "category_filter_words": ["tennis club"],
            },
        }
        # First run plans one call
        calls = maps.plan([], cfg, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].scope, "maps")
        self.assertEqual(calls[0].request["locationQuery"], "London, UK")
        self.assertEqual(calls[0].request["categoryFilterWords"], ["tennis club"])

        # Once in history, maps does not re-plan
        self.assertEqual(maps.plan([], cfg, [calls[0]]), [])

        # Resolve raw items spawns leads
        items = [
            {"placeId": "ChIJ123", "title": "Apex Tennis", "website": "https://apex.com", "totalScore": 4.8, "reviewsCount": 50},
            {"title": "No ID Club", "website": "https://noid.com"},
        ]
        ctx = C.CallContext(cfg=cfg, status="SUCCEEDED", attempt=1, now=datetime.now(timezone.utc))
        res = maps.resolve(calls[0], [], items, ctx)
        self.assertEqual(len(res.spawn), 2)
        self.assertEqual(res.spawn[0]["place_id"], "ChIJ123")
        self.assertEqual(res.spawn[0]["Business Name"], "Apex Tennis")
        self.assertEqual(res.spawn[0]["Website"], "https://apex.com")
        self.assertTrue(res.spawn[1]["place_id"].startswith("no_id_"))

        # Failed empty maps aborts (B-3/D-29)
        ctx_failed = C.CallContext({}, "FAILED", 1, datetime(2026, 8, 1, tzinfo=timezone.utc))
        with self.assertRaises(C.CallAborted) as abort_ctx:
            maps.resolve(calls[0], [], [], ctx_failed)
        self.assertTrue(abort_ctx.exception.halt_stage)

        # SUCCEEDED empty maps returns empty resolution without aborting (B-3/D-29)
        res_empty = maps.resolve(calls[0], [], [], ctx)
        self.assertEqual(len(res_empty.spawn), 0)

    def test_links_skip_and_resolve(self):
        """Verify links stage pre-crawl skip rules and outcome resolution."""
        cfg = {"extras": {"session_batch_limit": 10}}

        # Skip permanently closed
        s1 = links.skip({"permanently_closed": True, "Website": "https://a.com"}, cfg)
        self.assertIsNotNone(s1)
        self.assertEqual(s1.fields["Playwright Status"], "Skipped - Permanently Closed")

        # Skip no website
        s2 = links.skip({"permanently_closed": False, "Website": ""}, cfg)
        self.assertIsNotNone(s2)
        self.assertEqual(s2.fields["Playwright Status"], "Skipped - No Website")

        # Skip institutional domain
        s3 = links.skip({"permanently_closed": False, "Website": "https://hospital.nhs.uk"}, cfg)
        self.assertIsNotNone(s3)
        self.assertEqual(s3.fields["Playwright Status"], "Skipped - Institutional Domain")

        # Eligible lead
        lead = {"place_id": "p1", "Website": "https://club.com", "Business Name": "Club"}
        self.assertIsNone(links.skip(lead, cfg))

        calls = links.plan([lead], cfg, [])
        self.assertEqual(len(calls), 1)

        ctx = C.CallContext(cfg=cfg, status="LOCAL", attempt=1, now=datetime.now(timezone.utc))
        res = links.resolve(
            calls[0],
            [lead],
            [{"ig": "https://instagram.com/club_tennis", "fb": "https://facebook.com/club", "pw_status": "HTTP 200", "fb_status": "OK"}],
            ctx,
        )
        self.assertIn("p1", res.outcomes)
        out = res.outcomes["p1"]
        self.assertEqual(out.kind, C.Kind.DEFINITIVE)
        self.assertEqual(out.fields["Instagram Handle"], "club_tennis")
        self.assertEqual(out.fields["Playwright Status"], "HTTP 200")


if __name__ == "__main__":
    unittest.main()
