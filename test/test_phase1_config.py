"""test/test_phase1_config.py -- Phase 1 unit tests for config.py structural validation and STAGE_CONFIGS."""
import unittest
from typing import Any
import config


class TestPhase1Config(unittest.TestCase):
    def test_stage_configs_structure(self):
        """STAGE_CONFIGS contains the 4 registered stages with expected block keys."""
        self.assertEqual(set(config.STAGE_CONFIGS.keys()), {"maps", "links", "social", "ads"})

        # maps
        maps_block = config.STAGE_CONFIGS["maps"]
        self.assertIn("run_input", maps_block)
        self.assertEqual(maps_block["run_timeout_minutes"], 20)
        self.assertIn("extras", maps_block)
        self.assertIn("search_keywords", maps_block["extras"])

        # links
        links_block = config.STAGE_CONFIGS["links"]
        self.assertNotIn("run_input", links_block)
        self.assertIn("extras", links_block)
        self.assertEqual(links_block["extras"]["session_batch_limit"], 10)

        # social
        social_block = config.STAGE_CONFIGS["social"]
        self.assertIn("run_input", social_block)
        self.assertEqual(social_block["run_timeout_minutes"], 20)

        # ads
        ads_block = config.STAGE_CONFIGS["ads"]
        self.assertIn("run_input", ads_block)
        self.assertEqual(ads_block["run_timeout_minutes"], 5)
        self.assertIn("extras", ads_block)
        self.assertIn("ad_id_fields", ads_block["extras"])

    def test_validate_stage_block_valid(self):
        """Valid blocks pass validate_stage_block."""
        valid_apify = {"run_input": {"a": 1}, "run_timeout_minutes": 10.5, "extras": {"foo": "bar"}}
        config.validate_stage_block("valid_apify", valid_apify)

        valid_local = {"extras": {"batch_limit": 5}}
        config.validate_stage_block("valid_local", valid_local)

        empty_block = {}
        config.validate_stage_block("empty", empty_block)

    def test_validate_stage_block_not_a_dict(self):
        """Non-dict block raises ConfigError."""
        for bad in (None, "string", [1, 2], 42):
            with self.assertRaises(config.ConfigError) as ctx:
                config.validate_stage_block("test", bad)
            self.assertIn("must be a dict", str(ctx.exception))

    def test_validate_stage_block_unknown_keys(self):
        """Unknown keys in block raise ConfigError."""
        bad_block = {"run_input": {}, "unknown_key": 123}
        with self.assertRaises(config.ConfigError) as ctx:
            config.validate_stage_block("test", bad_block)
        self.assertIn("unknown keys", str(ctx.exception))

    def test_validate_stage_block_bad_run_input(self):
        """run_input not a dict raises ConfigError."""
        for bad in ("string", [1, 2], 42, None):
            with self.assertRaises(config.ConfigError) as ctx:
                config.validate_stage_block("test", {"run_input": bad})
            self.assertIn("run_input must be a dict", str(ctx.exception))

    def test_validate_stage_block_bad_extras(self):
        """extras not a dict raises ConfigError."""
        for bad in ("string", [1, 2], 42, None):
            with self.assertRaises(config.ConfigError) as ctx:
                config.validate_stage_block("test", {"extras": bad})
            self.assertIn("extras must be a dict", str(ctx.exception))

    def test_validate_stage_block_bad_run_timeout_minutes(self):
        """run_timeout_minutes invalid/negative/boolean raises ConfigError."""
        for bad in (0, -1, -0.5, True, False, "10", [10], None):
            with self.assertRaises(config.ConfigError) as ctx:
                config.validate_stage_block("test", {"run_timeout_minutes": bad})
            self.assertIn("run_timeout_minutes must be a positive number", str(ctx.exception))

    def test_validate_all_catches_invalid_block_in_dict(self):
        """validate_all verifies all blocks in the mapping."""
        blocks = {
            "s1": {"run_input": {}},
            "s2": {"run_timeout_minutes": "invalid"},
        }
        with self.assertRaises(config.ConfigError) as ctx:
            config.validate_all(blocks)
        self.assertIn("s2.run_timeout_minutes must be a positive number", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
