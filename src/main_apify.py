"""main_apify.py -- Wiring script for the lead-generation pipeline.

Responsibilities (and ONLY these):
  1. Windows console setup (_disable_windows_quick_edit) and DNS flush (flush_dns_cache).
  2. Parse CLI arguments.
  3. Set up logging (console + execution log file under logs/).
  4. Validate the environment (APIFY_API_TOKEN from .env).
  5. Build the Apify client and health monitor from config values.
  6. Call session_manager.prepare() to join stages to config blocks.
  7. Create or resume a SessionStore in sessions/active/.
  8. Build and run a Runner via session_manager.
  9. Write the output CSV via export.ordered_rows().
 10. Archive the session file to sessions/archive/ upon completion.
 11. Log a final summary.

No classification logic, no stage-key literals used for routing, no
gating decisions, no Playwright loop -- those all live in their stage
modules and session_manager.py.

Concurrency note: SessionStore uses one SQLite transaction per call
(session_store.py::apply_call wraps everything in `with self.conn:`).
This makes parallel Runner invocations safe to store without additional
locking -- the existing atomic-transaction boundary is the full
concurrency contract.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

try:
    from dotenv import load_dotenv
except ImportError:
    sys.exit(
        "❌ Missing dependency: python-dotenv\n"
        "   Install it with: pip install python-dotenv --break-system-packages\n"
        "   (or: pip install python-dotenv, if you're not on a system-managed Python)"
    )

try:
    from apify_client import ApifyClient
except ImportError:
    sys.exit(
        "❌ Missing dependency: apify-client\n"
        "   Install it with: pip install apify-client --break-system-packages"
    )

try:
    import config
except Exception as e:
    sys.exit(f"❌ Configuration error in config.py:\n {e}")

import actors
import export
import health_monitor
import session_manager as SM
import session_store as ST

logger = logging.getLogger(__name__)


class CircuitBreakerTriggered(RuntimeError):
    """Raised when PipelineHealthMonitor trips on resource or network limits."""


def _check_health(monitor: health_monitor.PipelineHealthMonitor, stage: str) -> None:
    reason = monitor.check_health()
    if reason:
        raise CircuitBreakerTriggered(f"{stage}: {reason}")

OUTPUT_EXT = ".csv"
SESSIONS_ROOT = Path("sessions")
SESSIONS_ACTIVE_DIR = SESSIONS_ROOT / "active"
SESSIONS_ARCHIVE_DIR = SESSIONS_ROOT / "archive"
LOGS_DIR = Path("logs")


# ---------------------------------------------------------------------------
# Platform and DNS Helpers
# ---------------------------------------------------------------------------

def _disable_windows_quick_edit() -> None:
    """FX-13 / Windows: prevent accidental mouse clicks in the console from
    pausing process stdout and blocking workers."""
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            h_stdin = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
            mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(h_stdin, ctypes.byref(mode)):
                # ENABLE_QUICK_EDIT_MODE = 0x0040, ENABLE_EXTENDED_FLAGS = 0x0080
                new_mode = (mode.value & ~0x0040) | 0x0080
                kernel32.SetConsoleMode(h_stdin, new_mode)
        except Exception:
            pass


def flush_dns_cache() -> None:
    """Flush OS DNS cache before run to avoid stale resolution (Windows only)."""
    try:
        if sys.platform == "win32":
            subprocess.run(["ipconfig", "/flushdns"], check=True, capture_output=True)
            logger.info("✅ DNS cache flushed.")
        else:
            logger.info("⏩ DNS flush skipped — non-Windows platform.")
    except Exception as e:
        logger.warning(f"⚠️ DNS flush failed (non-critical): {e}")


def _require_env(key: str) -> str:
    """Hard-fail with a named-variable error if a required env value is missing."""
    value = os.environ.get(key)
    if not value or not value.strip():
        sys.exit(
            f"❌ Missing required environment variable: {key}\n"
            f"   Set it in a .env file next to this script (copy .env.example "
            f"to .env and fill it in), or in your shell environment directly."
        )
    return value.strip()


def _configure_execution_log(session_id: str) -> tuple[str, logging.Handler]:
    """Add a per-invocation UTF-8 file log under logs/ matching legacy format."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    run_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_filename = f"pipeline_{session_id}_{run_ts}.log"
    log_path = LOGS_DIR / log_filename
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    logging.getLogger().addHandler(handler)
    return str(log_filename), handler


def _next_output_path(base_name: str, ext: str = OUTPUT_EXT) -> Path:
    """Return output base name, then increament e.g., london_sports_academies.csv, london_sports_academies (1).csv, etc."""
    candidate = Path(f"{base_name}{ext}")
    if not candidate.exists():
        return candidate
    counter = 1
    while True:
        candidate = Path(f"{base_name} ({counter}){ext}")
        if not candidate.exists():
            return candidate
        counter += 1


def _adopt_flag(value: str) -> tuple[str, str]:
    """Parse '--adopt STAGE=DATASET_ID' into (stage_key, dataset_id)."""
    if "=" not in value:
        raise argparse.ArgumentTypeError(
            f"--adopt value must be STAGE=DATASET_ID, got: {value!r}"
        )
    stage_key, dataset_id = value.split("=", 1)
    return stage_key.strip(), dataset_id.strip()


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="main_apify.py",
        description="Lead-generation pipeline — wiring script.",
    )
    p.add_argument(
        "--session",
        metavar="SESSION_ID",
        default=None,
        help="Custom session ID for a new run (timestamp YYYYMMDD_HHMMSS if omitted).",
    )
    p.add_argument(
        "--resume",
        metavar="DB_PATH",
        default=None,
        help="Path to an existing session .db file to resume (e.g. sessions/active/session_20260724_182033.db).",
    )
    p.add_argument(
        "--adopt",
        metavar="STAGE=DATASET_ID",
        type=_adopt_flag,
        action="append",
        dest="adopt_items",
        default=[],
        help=(
            "Inject an external Apify dataset into a stage's oldest "
            "unfinished call. May be repeated for multiple stages. "
            "Example: --adopt maps=DATASET_ABC123"
        ),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Prepare and validate config, then exit without running anything.",
    )
    p.add_argument(
        "--output",
        metavar="PATH",
        default=None,
        help="Explicit output CSV path (overrides auto-increment naming).",
    )
    p.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="Set log level to DEBUG.",
    )
    return p


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    _disable_windows_quick_edit()
    flush_dns_cache()

    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    # --- Environment ---
    load_dotenv(override=True)
    api_token = _require_env("APIFY_API_TOKEN")

    # --- Prepare: join stages + configs, validate, build fingerprints ---
    try:
        prepared = SM.prepare(actors.STAGES, config.STAGE_CONFIGS)
    except config.ConfigError as e:
        sys.exit(f"❌ Config preparation failed:\n {e}")

    logger.info(
        "[STARTUP] Stages: %s",
        ", ".join(st.KEY for st in prepared.stages),
    )

    if args.dry_run:
        logger.info("[DRY RUN] Config valid. Exiting without running.")
        return 0

    # --- Apify client ---
    client = ApifyClient(api_token)

    # --- Health monitor ---
    monitor = health_monitor.PipelineHealthMonitor(**config.HEALTH_MONITOR_KWARGS)

    def on_call(ok: bool) -> None:
        monitor.record_network_result(ok)

    def after_checkpoint() -> None:
        _check_health(monitor, "after checkpoint")

    # --- Session directories & DB path ---
    SESSIONS_ACTIVE_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

    if args.resume:
        db_path = Path(args.resume)
        if not db_path.exists():
            sys.exit(f"❌ Session DB not found: {db_path}")
        store = ST.SessionStore(db_path)
        session_id = store.get_meta("session_id") or db_path.stem.replace("session_", "")
        mode = "resume"
        logger.info("[SESSION] Resuming session %r from %s", session_id, db_path)
    else:
        session_id = args.session or datetime.now().strftime("%Y%m%d_%H%M%S")
        db_path = SESSIONS_ACTIVE_DIR / f"session_{session_id}.db"
        store = ST.SessionStore.create(
            db_path,
            session_id,
            prepared.snapshot,
            prepared.fingerprints,
        )
        mode = "new"
        logger.info("[SESSION] New session %r → %s", session_id, db_path)

    # File log configuration
    log_filename, log_handler = _configure_execution_log(session_id)

    started_at = datetime.now(timezone.utc).isoformat()
    log_id = store.log_execution(started_at, log_filename, mode)

    # --- Build and run the Runner ---
    try:
        _check_health(monitor, "startup")

        runner = SM.Runner(
            store=store,
            client=client,
            prepared=prepared,
            now=datetime.now(timezone.utc),
            on_call=on_call,
            after_checkpoint=after_checkpoint,
        )

        for stage_key, dataset_id in args.adopt_items:
            logger.info("[ADOPT] Injecting dataset %r into stage %r", dataset_id, stage_key)
            items = list(client.dataset(dataset_id).iterate_items())
            runner.adopt(stage_key, items)

        runner.run()

    except CircuitBreakerTriggered as e:
        logger.error("🛑 Pipeline halted by health circuit breaker: %s", e)
        store.finish_execution(log_id, datetime.now(timezone.utc).isoformat(), f"circuit_breaker: {e}")
        store.close()
        return 1
    except SM.SessionConfigMismatchError as e:
        logger.error("[DRIFT] %s", e)
        store.finish_execution(log_id, datetime.now(timezone.utc).isoformat(), "drift")
        store.close()
        sys.exit(f"❌ Session config mismatch: {e}")
    except KeyboardInterrupt:
        logger.warning("[INTERRUPTED] Keyboard interrupt. Session state saved.")
        store.finish_execution(log_id, datetime.now(timezone.utc).isoformat(), "interrupted")
        store.close()
        return 1
    except Exception as e:
        logger.exception("[ERROR] Unexpected failure: %s", e)
        store.finish_execution(log_id, datetime.now(timezone.utc).isoformat(), f"error: {e}")
        store.close()
        raise
    finally:
        monitor.close()

    # --- Write CSV ---
    csv_columns = export.columns(actors.STAGES, actors.CSV_COLUMNS)
    all_leads = store.all_leads()
    kinds_by_lead = store.kinds_by_lead()

    rows = export.ordered_rows(
        all_leads,
        kinds_by_lead,
        actors.STAGES,
        actors.RANK_ORDER,
    )

    if args.output:
        output_path = Path(args.output)
    else:
        output_path = _next_output_path(config.OUTPUT_BASE_NAME)

    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=csv_columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    store.set_meta("output_csv_filename", str(output_path))

    # --- Final summary and session archiving ---
    tiers = [
        export.tier(lead, kinds_by_lead.get(lead["place_id"], {}), actors.STAGES)
        for lead in all_leads
    ]
    logger.info(
        "\n🎉 Pipeline complete. Report saved: %s (Session=%r)",
        output_path,
        session_id,
    )
    for summary_line in actors.format_summary(rows, tiers=tiers):
        logger.info("%s", summary_line)

    for stage_key, stats in runner.stage_stats.items():
        logger.info("[STEP SUMMARY] stage=%s  stats=%s", stage_key, json.dumps(stats))

    if runner.finalizable():
        store.set_meta("status", "completed")
        store.set_meta("completed_at", datetime.now(timezone.utc).isoformat())
        store.finish_execution(log_id, datetime.now(timezone.utc).isoformat(), "completed")
        archive_path = store.archive(SESSIONS_ARCHIVE_DIR)
        logger.info("[DONE] Session finalizable — all stages complete. Archived to %s", archive_path)
    else:
        store.finish_execution(log_id, datetime.now(timezone.utc).isoformat(), "incomplete")
        store.close()
        logger.warning(
            "\n⚠️ [SESSION NOT ARCHIVED] Session is not fully finalizable "
            "(source stage may not have completed or some leads remain pending). "
            "Session file remains active at: %s\n"
            "   Resume to retry remaining places using:\n"
            "   python main_apify.py --resume %s",
            db_path,
            db_path,
        )

    logging.getLogger().removeHandler(log_handler)
    log_handler.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
