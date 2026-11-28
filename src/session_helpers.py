"""
session_helpers.py -- generic, actor-agnostic session persistence and
resumable-call mechanics (implementation_plan_5.md, Parts A & B).

=============================================================================
SCOPE
=============================================================================
Owns generic, stateless or callable-parameterized mechanics:
- UTC ISO-8601 timestamps (now_utc_iso)
- Deterministic JSON SHA-256 hashing (hash_json_sha256, hash_run_input,
  stable_content_hash_id)
- Apify run/dataset metadata extraction and status normalization
  (run_status, extract_run_id, extract_dataset_id)
- Resumable start() + persist + wait_for_finish() wrapper (start_and_track)
- Identity-based union-only reconciliation (index_by_identity, reconcile)

Zero actor-specific or config-specific knowledge: functions here accept
actor-supplied identity extractors or callbacks as parameters and never
inspect domain fields like `placeId`, Instagram handles, or Ad IDs.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Optional, TypedDict

logger = logging.getLogger(__name__)


class ReconcileResult(TypedDict):
    """Structured diff returned by generic union-only reconcile()."""

    new_keys: list[str]
    missing_keys: list[str]
    common_keys: list[str]


def now_utc_iso() -> str:
    """UTC ISO-8601 timestamp -- consistent with the rest of this project's
    timezone-aware datetime handling (see apify_scrapper_v1.py's own
    current_time = datetime.now(timezone.utc))."""
    return datetime.now(timezone.utc).isoformat()


def hash_json_sha256(value: Any) -> str:
    """Return full SHA-256 hex digest of deterministically serialized JSON."""
    encoded = json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def hash_run_input(run_input: Mapping[str, Any]) -> str:
    """Deterministic hash of a config/run_input mapping for drift gating."""
    return hash_json_sha256(run_input)


def polygon_content_hash(geo: Mapping[str, Any]) -> str:
    """Deterministic content hash of a GeoJSON polygon/multipolygon mapping."""
    return hash_json_sha256(geo)


def stable_content_hash_id(item: Any, prefix: str = "no_id_") -> str:
    """Derive a fetch-order-independent identity key from an item's content.

    Used when an external actor omits its primary ID field: a purely positional
    or name-based fallback is unsafe across repeated dataset fetches because
    iterate_items() order is not guaranteed stable while datasets settle.
    """
    digest = hash_json_sha256(item)[:16]
    return f"{prefix}{digest}"


def run_status(run_obj: Any) -> Optional[str]:
    """FX-11.1: Extract and normalize status string from an Apify run object or dict,
    handling str, Enum (.value), or missing attributes uniformly."""
    if not run_obj:
        return None
    raw = run_obj.get("status") if isinstance(run_obj, dict) else getattr(run_obj, "status", None)
    if raw is None:
        return None
    val = getattr(raw, "value", raw)
    return str(val).upper()


def extract_run_id(run_obj: Any) -> Optional[str]:
    """Extract Apify run ID from attribute-style SDK objects or dict mocks."""
    run_id = getattr(run_obj, "id", None)
    if run_id:
        return run_id
    if isinstance(run_obj, dict):
        return run_obj.get("id")
    return None


def extract_dataset_id(run_obj: Any) -> Optional[str]:
    """Extract default dataset ID using proven attribute access with dict fallback."""
    dataset_id = getattr(run_obj, "default_dataset_id", None)
    if dataset_id:
        return dataset_id
    if isinstance(run_obj, dict):
        return run_obj.get("defaultDatasetId") or run_obj.get("default_dataset_id")
    return None


def start_and_track(
    client: Any,
    actor_id: str,
    run_input: Optional[dict[str, Any]],
    existing_run_id: Optional[str],
    persist_run_id: Callable[[str], None],
    stream_logs: bool = False,
    run_timeout: Optional[timedelta] = None,
) -> Any:
    """A5: start() + persist + wait_for_finish(), resumable -- the one
    shared helper backing all three call sites (Maps Step 1, Instagram
    Step 3, Ads Step 4). If existing_run_id is given (a crash happened
    after Apify confirmed the run started but before the ID reached disk
    -- the exact narrow window this pattern exists to close), this skips
    straight to waiting on that run instead of starting a duplicate;
    run_input/actor_id become unused on that path but are still required
    parameters for a uniform call signature across all three sites.

    Deliberately NOT wrapped in this module's own try/except -- a genuine
    Apify-side failure here (auth, network, quota) should propagate to the
    caller as a real exception, same as apify_scrapper_v1.py's existing
    per-call try/except blocks already handle today. This helper only
    owns the resumable-persistence mechanics, not failure handling policy.
    """
    if existing_run_id:
        run_id = existing_run_id
        logger.info(
            f"[SESSION] Resuming in-flight {actor_id} run {run_id} instead of "
            f"starting a new one."
        )
    else:
        start_kwargs: dict[str, Any] = {"run_input": run_input}
        if run_timeout is not None:
            start_kwargs["run_timeout"] = run_timeout
        run = client.actor(actor_id).start(**start_kwargs)
        run_id = extract_run_id(run)
        if not run_id:
            raise RuntimeError(
                f"[SESSION] Could not extract a run ID from {actor_id}.start()'s "
                f"return value: {run!r}"
            )
        persist_run_id(run_id)
        logger.info(f"[SESSION] Started {actor_id} run {run_id}, persisted before waiting.")

    run_client = client.run(run_id)
    with contextlib.ExitStack() as stack:
        if stream_logs:
            try:
                actor_logger = logging.getLogger("apify." + actor_id.replace("/", "."))
                stack.enter_context(run_client.get_streamed_log(to_logger=actor_logger, from_start=True))
            except Exception as e:
                logger.warning(
                    f"[SESSION] Log streaming for {actor_id} failed to start ({e}) -- continuing without it."
                )
        return run_client.wait_for_finish()


class ApifyClientAdapter:
    """Adapts standard apify_client.ApifyClient to the (start, wait) interface
    consumed by session_manager.Runner.
    """

    def __init__(
        self,
        client: Any,
        stream_logs: bool = True,
        stream_actors: Optional[set[str]] = None,
    ):
        self.c = client
        self.stream_logs = stream_logs
        self._stream_actors = stream_actors
        self._run_actors: dict[str, str] = {}
        self._resumed_runs: set[str] = set()

    def register_run(self, run_id: str, actor_id: Optional[str]) -> None:
        """Record metadata for an in-flight run before resuming wait()."""
        rid = str(run_id)
        self._resumed_runs.add(rid)
        if actor_id:
            self._run_actors.setdefault(rid, actor_id)

    def start(
        self,
        actor_id: str,
        request: dict[str, Any],
        timeout: Optional[timedelta] = None,
    ) -> str:
        start_kwargs: dict[str, Any] = {"run_input": request}
        if timeout is not None:
            start_kwargs["run_timeout"] = timeout
        run = self.c.actor(actor_id).start(**start_kwargs)
        run_id = extract_run_id(run)
        if not run_id:
            raise RuntimeError(
                f"[SESSION] Could not extract a run ID from {actor_id}.start()'s "
                f"return value: {run!r}"
            )
        rid = str(run_id)
        self._run_actors[rid] = actor_id
        logger.info(f"[SESSION] Started {actor_id} run {rid}, persisted before waiting.")
        return rid

    def wait(self, run_id: str) -> tuple[str, list[dict[str, Any]]]:
        run_client = self.c.run(run_id)
        known_actor = self._run_actors.get(run_id)
        if run_id in self._resumed_runs or known_actor is None:
            actor_label = known_actor or "unknown"
            logger.info(
                f"[SESSION] Resuming in-flight {actor_label} run {run_id} instead of starting a new one."
            )
            self._resumed_runs.discard(run_id)
        actor_id = known_actor or "run"
        should_stream = self.stream_logs and (
            self._stream_actors is None or actor_id in self._stream_actors
        )
        with contextlib.ExitStack() as stack:
            if should_stream:
                try:
                    actor_logger = logging.getLogger("apify." + actor_id.replace("/", "."))
                    stack.enter_context(
                        run_client.get_streamed_log(to_logger=actor_logger, from_start=True)
                    )
                except Exception as e:
                    logger.warning(
                        f"[SESSION] Log streaming for {actor_id} ({run_id}) failed to start ({e}) -- continuing without it."
                    )
            run = run_client.wait_for_finish()
        status = run_status(run) or "FAILED"
        dataset_id = extract_dataset_id(run)
        items: list[dict[str, Any]] = []
        if dataset_id:
            try:
                items = list(self.c.dataset(dataset_id).iterate_items())
            except Exception as e:
                logger.warning(f"[SESSION] Failed to iterate items from dataset {dataset_id}: {e}")
        logger.info(
            f"[SESSION] Run {run_id} ({actor_id}) finished — status={status}, items={len(items)}."
        )
        return status, items


def index_by_identity(
    items: Iterable[dict[str, Any]],
    extract_identity: Callable[[dict[str, Any]], Optional[str]],
) -> dict[str, dict[str, Any]]:
    """Index raw actor response items by an actor-supplied identity extractor.

    Items for which `extract_identity` returns None or an empty string are
    skipped rather than keyed under a bogus value.
    """
    indexed: dict[str, dict[str, Any]] = {}
    for item in items:
        key = extract_identity(item)
        if key:
            indexed[key] = item
    return indexed


def reconcile(
    existing_items: Mapping[str, Any],
    fetched_items: Mapping[str, Any],
    on_new: Optional[Callable[[str, Any], None]] = None,
    on_missing: Optional[Callable[[str], None]] = None,
) -> ReconcileResult:
    """Generic symmetric, union-only reconciliation (implementation_plan_5 Part B).

    - Keys present in `fetched_items` but absent from `existing_items` -> new
      (`on_new(key, fetched_items[key])` is invoked when provided).
    - Keys present in `existing_items` but absent from `fetched_items` -> kept
      locally, never discarded (`on_missing(key)` is invoked when provided).
    - Keys present in both -> unchanged.
    """
    new_keys = [k for k in fetched_items if k not in existing_items]
    missing_keys = [k for k in existing_items if k not in fetched_items]
    common_keys = [k for k in existing_items if k in fetched_items]

    if on_new is not None:
        for key in new_keys:
            on_new(key, fetched_items[key])

    if on_missing is not None:
        for key in missing_keys:
            on_missing(key)

    return ReconcileResult(
        new_keys=new_keys,
        missing_keys=missing_keys,
        common_keys=common_keys,
    )
