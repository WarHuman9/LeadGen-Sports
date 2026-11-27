"""
Dedicated verification unittest suite for Part C (C1 & C2) of improvement_plan_1.md,
including config.py HEALTH_MONITOR_KWARGS validation and FX-10 rolling-window refinements.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

# Mock missing third-party packages if not installed in the active Python environment
for mod_name in ["requests", "dotenv", "apify_client"]:
    if mod_name not in sys.modules:
        try:
            __import__(mod_name)
        except ImportError:
            sys.modules[mod_name] = MagicMock()

os.environ.setdefault("APIFY_API_TOKEN", "mock_apify_token_for_tests")

import config
import health_monitor


class _StubDetector:
    def __init__(self, name: str, enabled: bool, result: str | None) -> None:
        self.name = name
        self.enabled = enabled
        self._result = result
        self.calls = 0

    def check(self) -> str | None:
        self.calls += 1
        return self._result


class TestImprovementPlan1PartC(unittest.TestCase):
    # -----------------------------------------------------------------
    # C1: CPUDetector frequency-based tolerance
    # -----------------------------------------------------------------
    def test_c1_tolerates_deep_dips_above_min_fraction(self):
        """C1: Deep dips (0%, 5%) must be tolerated when qualifying fraction >= min_fraction_above."""
        mock_psutil = MagicMock()
        mock_psutil.cpu_percent.return_value = 0.0
        with patch.object(health_monitor, "psutil", mock_psutil):
            detector = health_monitor.CPUDetector(
                threshold_percent=95.0,
                sustained_seconds=8.0,
                min_fraction_above=0.7,
                enabled=True,
            )
            try:
                detector.stop()
                base = 1000.0
                # 9 samples across 8.0s with 2 deep dips (0%, 5%) -> 7/9 = 77.8% >= 70%.
                # Note: arithmetic mean here is (7*98 + 0 + 5)/9 = 76.8% (< 95%), proving
                # frequency tolerance works independently of dip depth.
                samples = [98.0, 98.0, 0.0, 98.0, 98.0, 5.0, 98.0, 98.0, 98.0]
                for idx, val in enumerate(samples):
                    detector.record_sample(val, base + idx * 1.0)

                with patch("time.monotonic", return_value=base + 8.0):
                    reason = detector.check()

                assert reason is not None
                self.assertIn("CPU sustained >= 95.0% for 8.0s", reason)
                self.assertIn("78% of samples qualifying", reason)
            finally:
                detector.stop()

    def test_c1_early_dip_does_not_reset_window(self):
        """C1 + FX-10: An early dip (index 1 or 2) must not permanently abort a valid 8s episode."""
        mock_psutil = MagicMock()
        with patch.object(health_monitor, "psutil", mock_psutil):
            detector = health_monitor.CPUDetector(
                threshold_percent=95.0,
                sustained_seconds=8.0,
                min_fraction_above=0.7,
                enabled=True,
            )
            try:
                detector.stop()
                base = 2000.0
                # Early dip at t=2 (where growing prefix would only be 2/3 = 66.7% < 70%).
                # Rolling 8s evaluation still sees 8/9 = 88.9% >= 70% at t=8.
                samples = [99.0, 99.0, 10.0, 99.0, 99.0, 99.0, 99.0, 99.0, 99.0]
                for idx, val in enumerate(samples):
                    detector.record_sample(val, base + idx * 1.0)

                with patch("time.monotonic", return_value=base + 8.0):
                    reason = detector.check()

                assert reason is not None
                self.assertIn("CPU sustained >= 95.0% for 8.0s", reason)
            finally:
                detector.stop()

    def test_c1_below_min_fraction_returns_none_and_threshold_is_inclusive(self):
        """C1: < min_fraction_above returns None; exact threshold equality counts as qualifying."""
        mock_psutil = MagicMock()
        with patch.object(health_monitor, "psutil", mock_psutil):
            detector = health_monitor.CPUDetector(
                threshold_percent=95.0,
                sustained_seconds=8.0,
                min_fraction_above=0.7,
                enabled=True,
            )
            try:
                detector.stop()
                base = 3000.0
                # 6 highs + 3 dips = 6/9 = 66.7% < 70% -> must NOT trip.
                for idx, val in enumerate([95.0, 95.0, 94.9, 95.0, 94.9, 95.0, 94.9, 95.0, 95.0]):
                    detector.record_sample(val, base + idx * 1.0)

                with patch("time.monotonic", return_value=base + 8.0):
                    self.assertIsNone(detector.check())

                # Exact threshold 95.0 on 7 of 9 samples (77.8% >= 70%) -> MUST trip.
                detector._samples.clear()
                for idx, val in enumerate([95.0, 95.0, 94.9, 95.0, 94.9, 95.0, 95.0, 95.0, 95.0]):
                    detector.record_sample(val, base + idx * 1.0)

                with patch("time.monotonic", return_value=base + 8.0):
                    reason = detector.check()
                assert reason is not None
                self.assertIn("78% of samples qualifying", reason)

                # Recovery after episode cools down (trailing dips push qualifying ratio below 0.7).
                for idx, val in enumerate([10.0, 10.0, 10.0], start=9):
                    detector.record_sample(val, base + idx * 1.0)
                with patch("time.monotonic", return_value=base + 11.0):
                    # Rolling [3..11] has [95, 94.9, 95, 95, 95, 95, 10, 10, 10] = 5/9 = 55.6% < 70%.
                    self.assertIsNone(detector.check())
            finally:
                detector.stop()

    def test_c1_disabled_and_missing_psutil_degrade_safely(self):
        """C1: Disabled CPUDetector never trips; missing psutil forces enabled=False."""
        with patch.object(health_monitor, "psutil", None):
            d_missing = health_monitor.CPUDetector(enabled=True)
            self.assertFalse(d_missing.enabled)
            self.assertIsNone(d_missing.check())

        mock_psutil = MagicMock()
        with patch.object(health_monitor, "psutil", mock_psutil):
            d_off = health_monitor.CPUDetector(enabled=False, min_fraction_above=0.7)
            self.assertIsNone(d_off.check())

    # -----------------------------------------------------------------
    # C2: Aggregate health failures in check_health()
    # -----------------------------------------------------------------
    def test_c2_check_health_aggregates_all_reasons_and_skips_disabled(self):
        """C2: check_health collects every enabled failing detector reason joined by ' | '."""
        d1 = _StubDetector("network", enabled=True, result="no internet")
        d2 = _StubDetector("disabled_failing", enabled=False, result="should be ignored")
        d3 = _StubDetector("ram_threshold", enabled=True, result="RAM at 95.0% >= threshold 90.0%")
        d4 = _StubDetector("healthy", enabled=True, result=None)
        d5 = _StubDetector("cpu_sustained", enabled=True, result="CPU sustained >= 95.0% for 8.0s")

        # Multiple failing -> all active reasons preserved in order, disabled skipped.
        combined = health_monitor.check_health([d1, d2, d3, d4, d5])
        self.assertEqual(
            combined,
            "network: no internet | ram_threshold: RAM at 95.0% >= threshold 90.0% | "
            "cpu_sustained: CPU sustained >= 95.0% for 8.0s",
        )
        self.assertEqual(d2.calls, 0)

        # Single failing -> no trailing separator.
        self.assertEqual(health_monitor.check_health([d4, d3]), "ram_threshold: RAM at 95.0% >= threshold 90.0%")

        # All healthy or disabled -> None.
        self.assertIsNone(health_monitor.check_health([d2, d4]))

    def test_c2_pipeline_health_monitor_aggregates_multiple_real_detectors(self):
        """C1 + C2 end-to-end: PipelineHealthMonitor reports consecutive failures + RAM + CPU together."""
        mock_psutil = MagicMock()
        mock_psutil.virtual_memory.return_value = MagicMock(percent=94.2)
        mock_psutil.cpu_percent.return_value = 99.0

        with (
            patch.object(health_monitor, "psutil", mock_psutil),
            patch.object(health_monitor.NetworkListManagerDetector, "check", return_value=None),
        ):
            monitor = health_monitor.PipelineHealthMonitor(
                ram_enabled=True,
                ram_threshold_percent=90.0,
                cpu_enabled=True,
                cpu_threshold_percent=95.0,
                cpu_sustained_seconds=8.0,
                cpu_min_fraction_above=0.7,
            )
            try:
                cpu_d = next(d for d in monitor.detectors if d.name == "cpu_sustained")
                cpu_d.stop()
                self.assertEqual(cpu_d.min_fraction_above, 0.7)

                # Trigger ConsecutiveFailureDetector (default threshold=5)
                for _ in range(5):
                    monitor.record_network_result(False)

                # Populate CPUDetector window with 8s sustained high + 1 momentary dip
                base = 5000.0
                for idx, val in enumerate([99.0, 99.0, 20.0, 99.0, 99.0, 99.0, 99.0, 99.0, 99.0]):
                    cpu_d.record_sample(val, base + idx * 1.0)

                with patch("time.monotonic", return_value=base + 8.0):
                    reason = monitor.check_health()

                assert reason is not None
                parts = reason.split(" | ")
                self.assertEqual(len(parts), 3)
                self.assertTrue(any(p.startswith("consecutive_network_failures:") for p in parts))
                self.assertTrue(any(p.startswith("ram_threshold:") for p in parts))
                self.assertTrue(any(p.startswith("cpu_sustained:") for p in parts))
            finally:
                monitor.close()

    # -----------------------------------------------------------------
    # Config tunables & validation for cpu_min_fraction_above
    # -----------------------------------------------------------------
    def test_config_cpu_min_fraction_above_validation_and_defaults(self):
        """Part C config: cpu_min_fraction_above exists in HEALTH_MONITOR_KWARGS and validates (0, 1.0]."""
        self.assertEqual(config.HEALTH_MONITOR_KWARGS["cpu_min_fraction_above"], 0.7)
        self.assertFalse(config.HEALTH_MONITOR_KWARGS["ram_enabled"])
        self.assertFalse(config.HEALTH_MONITOR_KWARGS["cpu_enabled"])

        valid = dict(config.HEALTH_MONITOR_KWARGS)
        valid["cpu_min_fraction_above"] = 1.0
        config._validate_health_monitor_config(valid)  # type: ignore[arg-type]

        for bad_val in (0, 0.0, -0.2, 1.01, True, False, "0.7"):
            invalid = dict(config.HEALTH_MONITOR_KWARGS)
            invalid["cpu_min_fraction_above"] = bad_val  # type: ignore[assignment]
            with self.assertRaises(config.ConfigError):
                config._validate_health_monitor_config(invalid)  # type: ignore[arg-type]

        missing = dict(config.HEALTH_MONITOR_KWARGS)
        del missing["cpu_min_fraction_above"]  # type: ignore[misc]
        with self.assertRaises(config.ConfigError):
            config._validate_health_monitor_config(missing)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
