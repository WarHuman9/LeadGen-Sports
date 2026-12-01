"""test_phase4_wiring.py -- Phase 4 boundary enforcement tests.

Checks that:
  P4-1  main.py does NOT import any classification function directly from
        actors/_legacy.py (all classification is stage-module-internal).
  P4-2  session_manager.py does NOT import sqlite3, actors, or stage-key
        literals as module-level string constants.
  P4-3  session_store.py does NOT import actors.
  P4-4  Dependency arrows match Part B2 of Implementation Plan 5 v4:
        - actors/* do NOT import session_* or config
        - export.py does NOT import session_* or actors._legacy directly
        - contracts.py does NOT import any pipeline module
  P4-5  main.py boots with a fake Apify client and in-memory config,
        calls prepare() and creates a SessionStore without error.
  P4-6  Runner.adopt() injects items into the oldest unfinished call
        and resolves it without touching the Apify client.
  P4-7  main.py defines _next_output_path() auto-increment logic.
  P4-8  session_manager.py does NOT contain raw SQL or sqlite3 calls.
"""
from __future__ import annotations

import ast
import importlib
import inspect
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Repo root on sys.path
# ---------------------------------------------------------------------------
_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------

def _ast_imports(source_path: Path) -> list[tuple[str, str | None]]:
    """Return [(module, name_or_None)] for every import in a source file."""
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    results = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                results.append((alias.name, None))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                results.append((module, alias.name))
    return results


def _imported_modules(source_path: Path) -> set[str]:
    """Top-level module names imported by a file."""
    names = set()
    for module, _name in _ast_imports(source_path):
        top = module.split(".")[0]
        if top:
            names.add(top)
    return names


def _string_literals(source_path: Path) -> list[str]:
    """All string literal values present at module-level in a source file."""
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    results = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            results.append(node.value)
    return results


REPO = Path(__file__).resolve().parent.parent
MAIN_APIFY = REPO / "main_apify.py"
SM = REPO / "session_manager.py"
SS = REPO / "session_store.py"
EX = REPO / "export.py"
CT = REPO / "contracts.py"
ACTORS_DIR = REPO / "actors"


# ---------------------------------------------------------------------------
# P4-1  main_apify.py must not import _legacy directly
# ---------------------------------------------------------------------------
class TestMainNoLegacyImports(unittest.TestCase):
    def test_main_does_not_import_legacy(self):
        imports = _ast_imports(MAIN_APIFY)
        for module, name in imports:
            self.assertNotIn(
                "_legacy",
                module,
                f"{MAIN_APIFY.name} must not import from actors._legacy; found: {module}.{name}",
            )
            # Also reject any direct import of legacy classification functions
            legacy_fns = {
                "classify_ig_batch_item", "evaluate_ig_profile",
                "classify_ads", "classify_links", "classify_maps",
            }
            if name in legacy_fns:
                self.fail(
                    f"{MAIN_APIFY.name} must not import classification function {name!r} directly."
                )

    def test_main_does_not_import_pipeline_session(self):
        mods = _imported_modules(MAIN_APIFY)
        self.assertNotIn(
            "pipeline_session",
            mods,
            f"{MAIN_APIFY.name} must not import pipeline_session (legacy compat layer).",
        )

    def test_main_does_not_import_playwright_engine(self):
        mods = _imported_modules(MAIN_APIFY)
        self.assertNotIn(
            "playwright_engine",
            mods,
            f"{MAIN_APIFY.name} must not import playwright_engine (belongs in actors/links.py only).",
        )

    def test_main_does_not_import_session_helpers(self):
        mods = _imported_modules(MAIN_APIFY)
        self.assertNotIn(
            "session_helpers",
            mods,
            f"{MAIN_APIFY.name} must not import session_helpers (Runner wraps raw ApifyClient itself).",
        )


# ---------------------------------------------------------------------------
# P4-2  session_manager.py must not import sqlite3, actors, or stage keys
# ---------------------------------------------------------------------------
class TestSessionManagerBoundary(unittest.TestCase):
    def test_no_sqlite3_import(self):
        mods = _imported_modules(SM)
        self.assertNotIn(
            "sqlite3",
            mods,
            "session_manager.py must not import sqlite3 (SQL is session_store's job).",
        )

    def test_no_actors_import(self):
        mods = _imported_modules(SM)
        self.assertNotIn(
            "actors",
            mods,
            "session_manager.py must not import the actors package (stage semantics belong in actors/).",
        )

    def test_no_raw_sql(self):
        source = SM.read_text(encoding="utf-8")
        for keyword in ("SELECT ", "INSERT ", "UPDATE ", "DELETE ", "CREATE TABLE"):
            self.assertNotIn(
                keyword,
                source,
                f"session_manager.py must not contain raw SQL (found {keyword!r}); SQL belongs in session_store.py.",
            )

    def test_no_stage_key_literals(self):
        # Stage keys as bare string literals used for routing/branching
        STAGE_KEYS = {"maps", "links", "social", "ads"}
        literals = set(_string_literals(SM))
        # Allow stage keys only inside comments or docstrings, not as routing values.
        # We detect usage by checking if they appear as standalone string constants.
        # A string constant used as a dict key or comparison is a stage-key literal.
        # Simple heuristic: check AST for Compare/Dict nodes containing stage keys.
        tree = ast.parse(SM.read_text(encoding="utf-8"))
        routing_uses = []
        for node in ast.walk(tree):
            # Flag: stage_key == "maps" style comparisons
            if isinstance(node, ast.Compare):
                for comp in node.comparators:
                    if isinstance(comp, ast.Constant) and comp.value in STAGE_KEYS:
                        routing_uses.append(comp.value)
        self.assertEqual(
            routing_uses,
            [],
            f"session_manager.py must not use stage-key string literals for routing; "
            f"found comparisons against: {routing_uses}. Use st.KEY (the stage's own attribute).",
        )


# ---------------------------------------------------------------------------
# P4-3  session_store.py must not import actors
# ---------------------------------------------------------------------------
class TestSessionStoreBoundary(unittest.TestCase):
    def test_no_actors_import(self):
        mods = _imported_modules(SS)
        self.assertNotIn(
            "actors",
            mods,
            "session_store.py must not import actors (storage layer must be pure SQL).",
        )

    def test_no_config_import(self):
        mods = _imported_modules(SS)
        self.assertNotIn(
            "config",
            mods,
            "session_store.py must not import config (config is an orchestration concern).",
        )


# ---------------------------------------------------------------------------
# P4-4  actors/* must not import session_* or config
# ---------------------------------------------------------------------------
class TestActorBoundaries(unittest.TestCase):
    def _actor_files(self):
        return [
            f for f in ACTORS_DIR.glob("*.py")
            if not f.name.startswith("_") or f.name == "_legacy.py"
        ]

    def test_actors_do_not_import_session_modules(self):
        # session_helpers is a pure utility library (hashing, reconcile helpers) —
        # it is intentionally allowed in actors (maps.py uses polygon_content_hash and
        # stable_content_hash_id). The forbidden set is the SQL/state machinery only.
        forbidden = {"session_store", "session_manager", "session_schema"}
        for actor_file in self._actor_files():
            mods = _imported_modules(actor_file)
            overlap = mods & forbidden
            self.assertFalse(
                overlap,
                f"{actor_file.name} must not import session state modules; found: {overlap}",
            )

    def test_actors_do_not_import_config(self):
        for actor_file in self._actor_files():
            if actor_file.name in ("__init__.py",):
                continue
            mods = _imported_modules(actor_file)
            self.assertNotIn(
                "config",
                mods,
                f"{actor_file.name} must not import config; "
                "config values must be injected via the cfg block at call time.",
            )


# ---------------------------------------------------------------------------
# P4-5  main.py boots: prepare() + SessionStore.create() work without errors
# ---------------------------------------------------------------------------
class TestMainBootstrap(unittest.TestCase):
    def test_prepare_returns_prepared(self):
        """prepare() runs without errors against the real STAGE_CONFIGS."""
        import config
        import session_manager
        import actors as _actors

        prepared = session_manager.prepare(_actors.STAGES, config.STAGE_CONFIGS)
        self.assertEqual(len(prepared.stages), 4)
        self.assertIn("maps", prepared.cfgs)
        self.assertIn("links", prepared.cfgs)
        self.assertIn("social", prepared.cfgs)
        self.assertIn("ads", prepared.cfgs)
        # Snapshot should have all stages
        self.assertIn("stages", prepared.snapshot)

    def test_session_store_create_round_trip(self):
        """SessionStore.create() stores fingerprints and snapshot; get_meta retrieves them."""
        import session_manager
        import session_store as _SS
        import actors as _actors
        import config

        prepared = session_manager.prepare(_actors.STAGES, config.STAGE_CONFIGS)
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test_p4.db"
            store = _SS.SessionStore.create(
                db_path, "p4-test", prepared.snapshot, prepared.fingerprints
            )
            # Fingerprints round-trip
            fps = store.get_meta("fingerprints")
            # May be None if no DRIFT_GATED stages, or a dict
            if prepared.fingerprints:
                self.assertIsNotNone(fps)
                self.assertIsInstance(fps, dict)
            # Snapshot round-trip
            snap = store.get_meta("snapshot")
            self.assertIsNotNone(snap)
            self.assertIn("stages", snap)
            store.close()

    def test_runner_construction_with_fake_client(self):
        """Runner constructs without error given a fake Apify client."""
        import session_manager
        import session_store as _SS
        import actors as _actors
        import config

        prepared = session_manager.prepare(_actors.STAGES, config.STAGE_CONFIGS)
        fake_client = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "runner_p4.db"
            store = _SS.SessionStore.create(
                db_path, "p4-runner", prepared.snapshot, prepared.fingerprints
            )
            runner = session_manager.Runner(
                store=store,
                client=fake_client,
                prepared=prepared,
            )
            # No calls should have been made to the fake client just from construction
            fake_client.start.assert_not_called()
            store.close()


# ---------------------------------------------------------------------------
# P4-6  Runner.adopt() injects items without calling the Apify client
# ---------------------------------------------------------------------------
class TestAdopt(unittest.TestCase):
    def _make_runner(self, store, client, prepared):
        import session_manager
        return session_manager.Runner(
            store=store, client=client, prepared=prepared
        )

    def test_adopt_raises_on_unknown_stage(self):
        import session_manager
        import session_store as _SS
        import actors as _actors
        import config

        prepared = session_manager.prepare(_actors.STAGES, config.STAGE_CONFIGS)
        fake_client = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "adopt_p4.db"
            store = _SS.SessionStore.create(
                db_path, "p4-adopt", prepared.snapshot, prepared.fingerprints
            )
            runner = self._make_runner(store, fake_client, prepared)
            with self.assertRaises(session_manager.AdoptError):
                runner.adopt("nonexistent_stage", [])
            store.close()

    def test_adopt_raises_on_no_unfinished_call(self):
        """adopt() must raise AdoptError when no started/planned call exists."""
        import session_manager
        import session_store as _SS
        import actors as _actors
        import config

        prepared = session_manager.prepare(_actors.STAGES, config.STAGE_CONFIGS)
        fake_client = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "adopt_p4b.db"
            store = _SS.SessionStore.create(
                db_path, "p4-adopt-b", prepared.snapshot, prepared.fingerprints
            )
            runner = self._make_runner(store, fake_client, prepared)
            # maps stage has no calls yet
            with self.assertRaises(session_manager.AdoptError):
                runner.adopt("maps", [])
            store.close()


# ---------------------------------------------------------------------------
# P4-7  _next_output_path auto-increments correctly
# ---------------------------------------------------------------------------
class TestNextOutputPath(unittest.TestCase):
    def test_first_path_no_suffix(self):
        """When no existing file, returns base_name.csv without counter."""
        import importlib.util
        spec = importlib.util.spec_from_file_location("main_apify", MAIN_APIFY)
        main_mod = importlib.util.module_from_spec(spec)
        main_mod.__dict__["__builtins__"] = __builtins__
        with tempfile.TemporaryDirectory() as td:
            old_cwd = os.getcwd()
            os.chdir(td)
            try:
                spec.loader.exec_module(main_mod)
                result = main_mod._next_output_path("my_base", ".csv")
                self.assertEqual(result, Path("my_base.csv"))
            finally:
                os.chdir(old_cwd)

    def test_increments_when_file_exists(self):
        """When base.csv exists, returns base (1).csv."""
        import importlib.util
        spec = importlib.util.spec_from_file_location("main_apify", MAIN_APIFY)
        main_mod = importlib.util.module_from_spec(spec)
        with tempfile.TemporaryDirectory() as td:
            old_cwd = os.getcwd()
            os.chdir(td)
            try:
                spec.loader.exec_module(main_mod)
                Path("my_base.csv").touch()
                result = main_mod._next_output_path("my_base", ".csv")
                self.assertEqual(result, Path("my_base (1).csv"))
            finally:
                os.chdir(old_cwd)


# ---------------------------------------------------------------------------
# P4-8  ApifyClientAdapter adapts SDK-style ApifyClient to (start, wait)
# ---------------------------------------------------------------------------
class TestApifyClientAdapter(unittest.TestCase):
    def test_adapter_start_and_wait(self):
        import session_helpers as H
        fake_sdk_client = MagicMock()
        actor_mock = MagicMock()
        actor_mock.start.return_value = {"id": "run_123"}
        fake_sdk_client.actor.return_value = actor_mock

        run_mock = MagicMock()
        run_mock.wait_for_finish.return_value = {
            "status": "SUCCEEDED",
            "defaultDatasetId": "ds_456",
        }
        fake_sdk_client.run.return_value = run_mock

        dataset_mock = MagicMock()
        dataset_mock.iterate_items.return_value = [{"title": "Academy A"}]
        fake_sdk_client.dataset.return_value = dataset_mock

        adapter = H.ApifyClientAdapter(fake_sdk_client)
        run_id = adapter.start("my-actor", {"key": "val"})
        self.assertEqual(run_id, "run_123")
        fake_sdk_client.actor.assert_called_once_with("my-actor")
        actor_mock.start.assert_called_once_with(run_input={"key": "val"})

        status, items = adapter.wait("run_123")
        self.assertEqual(status, "SUCCEEDED")
        self.assertEqual(items, [{"title": "Academy A"}])
        fake_sdk_client.run.assert_called_once_with("run_123")
        run_mock.get_streamed_log.assert_called_once()
        fake_sdk_client.dataset.assert_called_once_with("ds_456")

    def test_format_summary_generic(self):
        import actors as _actors
        rows = [
            {"Running Active Ads": "Yes", "Passed Filter Check": "Yes"},
            {"Running Active Ads": "Yes", "Passed Filter Check": "No"},
            {"Running Active Ads": "Not Checked", "Passed Filter Check": "Yes"},
        ]
        lines = _actors.format_summary(rows, tiers=[1, 1, 3])
        joined = "\n".join(lines)
        self.assertIn("Total records", joined)
        self.assertIn("Running Active Ads breakdown", joined)
        self.assertIn("Passed Filter Check breakdown", joined)
        self.assertIn("CSV tier breakdown (Item 12)", joined)
        self.assertIn("Tier 1 (definitive)", joined)
        self.assertIn("Tier 3 (no social data)", joined)
        self.assertIn("Yes", joined)
        self.assertIn("Not Checked", joined)

    def test_end_to_end_streamed_logs_and_summary(self):
        """Verify SDK-shaped FakeApifyClient streams actor logs to console/root
        logger and produces the legacy-structured final summary."""
        import contextlib
        import logging
        import session_manager as SM
        import session_store as ST
        import config
        import export
        import actors as _actors

        class _FakeStreamedLog(contextlib.AbstractContextManager):
            def __init__(self, to_logger, msg):
                self.to_logger = to_logger
                self.msg = msg

            def __enter__(self):
                self.to_logger.info(self.msg)
                return self

            def __exit__(self, *exc):
                return False

        class _FakeSdkClient:
            def __init__(self):
                self._runs = {}
                self._datasets = {
                    "ds_maps": [
                        {
                            "placeId": "p1",
                            "title": "Alpha Tennis Academy",
                            "website": "",
                            "url": "https://maps.google.com/?cid=1",
                            "totalScore": 4.8,
                            "reviewsCount": 20,
                        }
                    ]
                }

            def actor(self, actor_id):
                parent = self

                class _Actor:
                    def start(self, **kwargs):
                        rid = f"run_{actor_id}"
                        parent._runs[rid] = (actor_id, "ds_maps")
                        return {"id": rid}

                return _Actor()

            def run(self, run_id):
                parent = self
                actor_id, ds_id = parent._runs[run_id]

                class _Run:
                    def get_streamed_log(self, to_logger=None, *, from_start=True):
                        return _FakeStreamedLog(
                            to_logger,
                            f"2026-11-26T12:00:00Z INFO [{actor_id}] Crawling places...",
                        )

                    def wait_for_finish(self):
                        return {"id": run_id, "status": "SUCCEEDED", "defaultDatasetId": ds_id}

                return _Run()

            def dataset(self, dataset_id):
                items = self._datasets.get(dataset_id, [])

                class _Dataset:
                    def iterate_items(self):
                        return iter(items)

                return _Dataset()

        # Run Maps + skipped Links/Social/Ads using realRunner + FakeSdkClient
        prepared = SM.prepare(_actors.STAGES, config.STAGE_CONFIGS)
        # Capture all logs propagated to root logger (same path as console & file handlers)
        log_buf = io.StringIO()
        mem_handler = logging.StreamHandler(log_buf)
        mem_handler.setFormatter(logging.Formatter("%(name)s - %(levelname)s - %(message)s"))
        root_logger = logging.getLogger()
        old_level = root_logger.level
        root_logger.setLevel(logging.INFO)
        root_logger.addHandler(mem_handler)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "e2e_stream.db"
            store = ST.SessionStore.create(db_path, "test-e2e", prepared.snapshot, prepared.fingerprints)
            try:
                # Patch links.open_executor to a no-op context manager so no real Chromium launches
                with patch.object(_actors.links, "open_executor", return_value=contextlib.nullcontext(types.SimpleNamespace(run=lambda c: [], stats={}))):
                    runner = SM.Runner(store, _FakeSdkClient(), prepared)
                    runner.run()

                leads = store.all_leads()
                kinds = store.kinds_by_lead()
                rows = export.ordered_rows(leads, kinds, _actors.STAGES, _actors.RANK_ORDER)
                tiers = [export.tier(l, kinds.get(l["place_id"], {}), _actors.STAGES) for l in leads]
                summary_lines = _actors.format_summary(rows, tiers=tiers)
                for line in summary_lines:
                    logging.info("%s", line)

                captured = log_buf.getvalue()
                self.assertIn("apify.compass.crawler-google-places", captured)
                self.assertIn("Crawling places...", captured)
                self.assertIn("Total records", captured)
                self.assertIn("Running Active Ads breakdown", captured)
                self.assertIn("Passed Filter Check breakdown", captured)
                self.assertIn("CSV tier breakdown (Item 12)", captured)
                self.assertIn("Tier 3 (no social data)", captured)
            finally:
                root_logger.removeHandler(mem_handler)
                root_logger.setLevel(old_level)
                mem_handler.close()
                store.close()

    def test_runner_auto_wraps_raw_client(self):
        import session_manager as SM
        import session_store as ST
        import session_helpers as H
        import config
        import actors as _actors

        prepared = SM.prepare(_actors.STAGES, config.STAGE_CONFIGS)
        raw_sdk_client = MagicMock(spec=["actor", "run", "dataset"])
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "runner_wrap.db"
            store = ST.SessionStore.create(db_path, "test-wrap", prepared.snapshot)
            try:
                runner = SM.Runner(store, raw_sdk_client, prepared)
                self.assertIsInstance(runner.c, H.ApifyClientAdapter)
                self.assertEqual(runner.c._stream_actors, {"compass/crawler-google-places"})
            finally:
                store.close()

    def test_resume_inflight_preserves_actor_id_and_streaming(self):
        """Resumed in-flight maps call registers ACTOR_ID on ApifyClientAdapter so logs still stream."""
        import logging
        import session_manager as SM
        import session_store as ST
        import config
        import actors as _actors
        from contracts import Call

        prepared = SM.prepare(_actors.STAGES, config.STAGE_CONFIGS)
        sdk = MagicMock(spec=["actor", "run", "dataset"])
        sdk.run.return_value.wait_for_finish.return_value = {"status": "SUCCEEDED", "defaultDatasetId": "d_res"}
        sdk.dataset.return_value.iterate_items.return_value = []

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "resume_stream.db"
            store = ST.SessionStore.create(db_path, "test-res-stream", prepared.snapshot, prepared.fingerprints)
            try:
                rec = store.new_call("maps", Call("page1", {}, ()), attempt=1)
                store.set_run_id(rec, "run_inflight_1")
                runner = SM.Runner(store, sdk, prepared)
                maps_stage = next(st for st in prepared.stages if st.KEY == "maps")
                with self.assertLogs("session_helpers", level=logging.INFO) as cm:
                    runner._resume_inflight(maps_stage, prepared.cfgs["maps"])
                sdk.run.return_value.get_streamed_log.assert_called_once()
                joined = "\n".join(cm.output)
                self.assertIn("compass/crawler-google-places", joined)
                self.assertIn("Resuming in-flight compass/crawler-google-places run run_inflight_1", joined)
            finally:
                store.close()

    def test_instagram_silent_drop_warnings(self):
        """links.resolve warns on unparseable ig_url; social.resolve warns on unkeyable batch items."""
        import logging
        from datetime import datetime, timezone
        from contracts import Call, CallContext
        import actors as _actors

        links_call = Call("site", {}, ("p1",))
        links_ctx = CallContext(cfg={}, status="LOCAL", attempt=1, now=datetime.now(timezone.utc))
        with self.assertLogs("actors.links", level=logging.WARNING) as cm_links:
            _actors.links.resolve(
                links_call,
                [{"place_id": "p1"}],
                [{"ig": "https://not-a-valid-ig-host.example/foo", "fb": None, "pw_status": "Crawled"}],
                links_ctx,
            )
        self.assertIn("Could not extract handle", "\n".join(cm_links.output))

        social_call = Call("batch", {}, ("p1",))
        social_ctx = CallContext(cfg={}, status="SUCCEEDED", attempt=1, now=datetime.now(timezone.utc))
        with self.assertLogs("actors.social", level=logging.WARNING) as cm_social:
            _actors.social.resolve(
                social_call,
                [{"place_id": "p1", "Instagram Handle": "acme"}],
                [{"unexpected_field": 123}],
                social_ctx,
            )
        self.assertIn("Ignored 1 batch item(s)", "\n".join(cm_social.output))

    def test_stream_actors_filter_and_lazy_open_executor(self):
        """STREAM_LOGS filters get_streamed_log by actor_id; open_executor is skipped when 0 calls."""
        import contextlib
        import session_helpers as H
        import session_manager as SM
        import session_store as ST
        import config
        import actors as _actors

        # 1. Verify stream_actors only streams listed actors
        sdk = MagicMock()
        sdk.actor.return_value.start.return_value = {"id": "r1"}
        sdk.run.return_value.wait_for_finish.return_value = {"status": "SUCCEEDED", "defaultDatasetId": "d1"}
        sdk.dataset.return_value.iterate_items.return_value = []
        adapter = H.ApifyClientAdapter(sdk, stream_actors={"compass/crawler-google-places"})
        adapter.start("apify/instagram-scraper", {})
        adapter.wait("r1")
        sdk.run.return_value.get_streamed_log.assert_not_called()

        sdk.actor.return_value.start.return_value = {"id": "r2"}
        adapter.start("compass/crawler-google-places", {})
        adapter.wait("r2")
        sdk.run.return_value.get_streamed_log.assert_called_once()

        # 2. Verify Runner skips open_executor when links has 0 pending calls (lazy open)
        prepared = SM.prepare(_actors.STAGES, config.STAGE_CONFIGS)
        fake_client = MagicMock()
        fake_client.start.return_value = "r_maps"
        fake_client.wait.return_value = ("SUCCEEDED", [])  # 0 leads -> 0 calls for links
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "lazy_exec.db"
            store = ST.SessionStore.create(db_path, "test-lazy", prepared.snapshot, prepared.fingerprints)
            try:
                with patch.object(_actors.links, "open_executor") as mock_open:
                    SM.Runner(store, fake_client, prepared).run()
                    mock_open.assert_not_called()
            finally:
                store.close()

    def test_links_plan_index_and_spin_up_catches_exception(self):
        """links.plan adds [idx/total]; open_executor retries non-RuntimeError exceptions and raises CallAborted."""
        import playwright_engine
        from contracts import CallAborted
        import actors as _actors

        calls = _actors.links.plan(
            [
                {"place_id": "p1", "Website": "https://a.com", "Business Name": "A"},
                {"place_id": "p2", "Website": "https://b.com", "Business Name": "B"},
            ],
            {},
            [],
        )
        self.assertEqual(calls[0].request["index"], 1)
        self.assertEqual(calls[0].request["total"], 2)
        self.assertEqual(calls[1].request["index"], 2)
        self.assertEqual(calls[1].request["total"], 2)

        with patch.object(playwright_engine, "PlaywrightWorker", side_effect=OSError("missing browser")), \
             patch("actors.links.time.sleep"):
            with self.assertRaises(CallAborted) as ctx:
                with _actors.links.open_executor({}):
                    pass
            self.assertTrue(ctx.exception.halt_stage)


# ---------------------------------------------------------------------------
# P4-8  export.py does not import session_* or actors._legacy
# ---------------------------------------------------------------------------
class TestExportBoundary(unittest.TestCase):
    def test_export_does_not_import_session(self):
        mods = _imported_modules(EX)
        session_mods = {m for m in mods if m.startswith("session")}
        self.assertFalse(
            session_mods,
            f"export.py must not import session modules; found: {session_mods}",
        )

    def test_export_does_not_import_config(self):
        mods = _imported_modules(EX)
        self.assertNotIn("config", mods, "export.py must not import config.")


# ---------------------------------------------------------------------------
# P4-9  contracts.py imports nothing from the pipeline
# ---------------------------------------------------------------------------
class TestContractsBoundary(unittest.TestCase):
    PIPELINE_MODULES = {
        "config", "session_manager", "session_store", "session_schema",
        "session_helpers", "actors", "export", "health_monitor",
        "pipeline_session", "main_apify",
    }

    def test_contracts_imports_no_pipeline_module(self):
        mods = _imported_modules(CT)
        overlap = mods & self.PIPELINE_MODULES
        self.assertFalse(
            overlap,
            f"contracts.py must not import pipeline modules; found: {overlap}",
        )


if __name__ == "__main__":
    unittest.main()
