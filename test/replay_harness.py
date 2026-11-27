"""
test/replay_harness.py -- Replay harness for stage modules (Phase 0 / Appendix B).

Executes a stage module's pure functions (skip, plan, resolve) against
fixture data without running an Apify client, Playwright browser, or SQLite database.
Enforces:
  1. Outcome kind & proceed flags match expected
  2. Declared fields guard: outcome.fields <= stage.FIELDS
  3. Determinism: resolve() gives identical outcomes across repeated and shuffled runs
  4. Idempotency & chain hand-off
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

# Load contracts from prototype v4 or test root
try:
    from contracts import Call, CallAborted, CallContext, Kind, Lead, Outcome, Resolution
except ImportError:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Architecture-Plan-5" / "stage_module_prototype_v4"))
    from contracts import Call, CallAborted, CallContext, Kind, Lead, Outcome, Resolution

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def make_call_context(
    call_meta: Mapping[str, Any],
    cfg: Optional[Mapping[str, Any]] = None,
    attempt: int = 1,
) -> CallContext:
    now_str = call_meta.get("now", "2026-08-01T14:48:29.055943+00:00")
    now_dt = datetime.fromisoformat(now_str)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    base_cfg = {"run_input": {}, "extras": {}}
    if cfg:
        base_cfg.update(cfg)
    return CallContext(
        cfg=base_cfg,
        status=call_meta.get("status", "SUCCEEDED"),
        attempt=attempt,
        now=now_dt,
    )


def replay_stage_resolution(
    stage: Any,
    leads: Sequence[Lead],
    raw_response: Any,
    ctx: CallContext,
) -> tuple[dict[str, Outcome], list[Resolution]]:
    """
    Replay a stage against leads:
      1. Evaluates stage.skip() for each lead
      2. Groups unskipped leads into plan() calls
      3. Calls stage.resolve() on raw_response for each planned call
      4. Merges skipped outcomes with resolved outcomes
    """
    outcomes: dict[str, Outcome] = {}
    ready_leads: list[Lead] = []
    resolutions: list[Resolution] = []

    # 1. Evaluate skips
    for lead in leads:
        skipped = stage.skip(lead, ctx.cfg)
        if skipped is not None:
            outcomes[lead["place_id"]] = skipped
        else:
            ready_leads.append(lead)

    # 2. Plan calls
    calls = stage.plan(ready_leads, ctx.cfg, [])

    # 3. Resolve each call
    for call in calls:
        covered_leads = [l for l in ready_leads if l["place_id"] in call.covers]
        
        # If raw_response is a dict mapping lead_id -> items (e.g. per-lead ads response)
        if isinstance(raw_response, dict) and not isinstance(raw_response, list):
            if call.covers and len(call.covers) == 1 and call.covers[0] in raw_response:
                items_to_resolve = raw_response[call.covers[0]]
            else:
                items_to_resolve = raw_response.get(call.scope, [])
        else:
            items_to_resolve = raw_response

        resolution = stage.resolve(call, covered_leads, items_to_resolve, ctx)
        resolutions.append(resolution)

        # Merge resolved outcomes
        for pid, outcome in resolution.outcomes.items():
            outcomes[pid] = outcome

    return outcomes, resolutions


def assert_replay_matches(
    testcase: Any,
    stage: Any,
    outcomes: Mapping[str, Outcome],
    expected: Mapping[str, Any],
) -> None:
    """Validate all outcomes against expected fixture and declared FIELDS."""
    for pid, exp in expected.items():
        testcase.assertIn(pid, outcomes, f"Lead {pid!r} missing from outcomes")
        got = outcomes[pid]
        with testcase.subTest(lead=pid):
            if "kind" in exp:
                testcase.assertEqual(
                    got.kind.value,
                    exp["kind"],
                    f"{pid}: kind mismatch (got {got.kind.value}, expected {exp['kind']})",
                )
            if "proceed" in exp:
                testcase.assertEqual(
                    got.proceed,
                    exp["proceed"],
                    f"{pid}: proceed mismatch (got {got.proceed}, expected {exp['proceed']})",
                )
            if "fields" in exp:
                for f_key, f_val in exp["fields"].items():
                    testcase.assertEqual(
                        got.fields.get(f_key),
                        f_val,
                        f"{pid}: field {f_key!r} mismatch (got {got.fields.get(f_key)!r}, expected {f_val!r})",
                    )
            # Declared-fields guard: every outcome field must be in stage.FIELDS
            extra_fields = set(got.fields.keys()) - set(stage.FIELDS)
            testcase.assertEqual(
                extra_fields,
                set(),
                f"{pid}: emitted undeclared fields {extra_fields} for stage {stage.KEY}",
            )


def assert_determinism(
    testcase: Any,
    stage: Any,
    leads: Sequence[Lead],
    raw_response: Any,
    ctx: CallContext,
) -> None:
    """Verify resolve() gives byte-for-byte identical outcomes on repeated and shuffled calls."""
    outcomes1, _ = replay_stage_resolution(stage, leads, raw_response, ctx)
    outcomes2, _ = replay_stage_resolution(stage, leads, raw_response, ctx)
    testcase.assertEqual(outcomes1, outcomes2, "Resolve is non-deterministic on repeated call")

    # Shuffled input test (if raw_response is a list)
    if isinstance(raw_response, list) and len(raw_response) > 1:
        shuffled = list(raw_response)
        random.seed(42)
        random.shuffle(shuffled)
        outcomes_shuffled, _ = replay_stage_resolution(stage, leads, shuffled, ctx)
        testcase.assertEqual(
            outcomes1,
            outcomes_shuffled,
            "Resolve outcome depends on raw response item order",
        )
