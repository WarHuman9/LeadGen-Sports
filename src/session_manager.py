"""session_manager.py -- One generic flow orchestrating pipeline stages.
Knows no SQL (owned by session_store.py) and no actor semantics (owned by actors/).
Enforces the 8 runner invariants and config-drift gating.
"""
from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional

import config
import session_helpers as H

logger = logging.getLogger(__name__)
from contracts import (
    Call,
    CallAborted,
    CallContext,
    StageConfigError,
    validate_registry,
)


class SessionConfigMismatchError(Exception):
    """Raised when config.py run_input has drifted for a stage with saved progress."""


class AdoptError(Exception):
    """Raised when adopt() cannot find an unfinished call for the specified stage."""


@dataclass(frozen=True)
class Prepared:
    stages: list[Any]
    cfgs: Mapping[str, Mapping[str, Any]]
    fingerprints: Mapping[str, str]
    snapshot: Mapping[str, Any]


def prepare(
    stages: list[Any],
    stage_configs: Optional[Mapping[str, Any]] = None,
    pipeline: Optional[Mapping[str, Any]] = None,
) -> Prepared:
    """Startup join of registered stages and config blocks with semantic checks."""
    stage_configs = config.STAGE_CONFIGS if stage_configs is None else stage_configs
    pipeline = (
        {"health": config.HEALTH_MONITOR_KWARGS, "output_base_name": config.OUTPUT_BASE_NAME}
        if pipeline is None
        else pipeline
    )
    validate_registry(stages)

    cfgs: dict[str, Any] = {}
    fps: dict[str, str] = {}
    snap: dict[str, Any] = {}

    for st in stages:
        if st.KEY not in stage_configs:
            raise config.ConfigError(f"stage {st.KEY!r} is registered but config.STAGE_CONFIGS has no block for it.")
        block = stage_configs[st.KEY]

        if hasattr(st, "ACTOR_ID") and "run_timeout_minutes" not in block:
            raise config.ConfigError(f"stage {st.KEY!r} calls an Apify actor: set run_timeout_minutes in its block.")

        if hasattr(st, "validate_cfg"):
            try:
                st.validate_cfg(block)
            except StageConfigError as e:
                raise config.ConfigError(f"stage {st.KEY!r}: {e}") from e

        cfgs[st.KEY] = block

        if getattr(st, "DRIFT_GATED", False):
            fps[st.KEY] = H.hash_run_input(block.get("run_input", {}))

        snap[st.KEY] = {
            "run_input_sha256": (
                H.hash_run_input(block.get("run_input", {})) if "run_input" in block else None
            ),
            "run_timeout_minutes": block.get("run_timeout_minutes"),
            **({"describe": st.describe(block)} if hasattr(st, "describe") else {}),
        }

    return Prepared(stages, cfgs, fps, {"stages": snap, "pipeline": dict(pipeline)})


class Runner:
    """One generic runner driving stage execution across local executors and Apify actors."""

    s: Any
    c: Any
    p: Prepared
    now: datetime
    on_call: Callable[[bool], None]
    after_checkpoint: Callable[[], None]
    hooks: dict[str, Any]
    stage_stats: dict[str, dict[str, Any]]
    _halt: bool

    def __init__(
        self,
        store: Any,
        client: Any,
        prepared: Prepared,
        now: Optional[datetime] = None,
        on_call: Optional[Callable[[bool], None]] = None,
        after_checkpoint: Optional[Callable[[], None]] = None,
        hooks: Optional[dict[str, Any]] = None,
    ):
        self.s = store
        if client is not None and not hasattr(client, "start"):
            stream_actors = {
                st.ACTOR_ID
                for st in prepared.stages
                if getattr(st, "STREAM_LOGS", False) and hasattr(st, "ACTOR_ID")
            }
            self.c = H.ApifyClientAdapter(client, stream_actors=stream_actors)
        else:
            self.c = client
        self.p = prepared
        self.now = now if now is not None else datetime.now(timezone.utc)
        if self.now.tzinfo is None:
            self.now = self.now.replace(tzinfo=timezone.utc)

        self.on_call = on_call or (lambda ok: None)
        self.after_checkpoint = after_checkpoint or (lambda: None)
        self.hooks = hooks or {}
        self.stage_stats: dict[str, dict[str, Any]] = {}
        self._halt = False
        self._check_drift()

    def _check_drift(self) -> None:
        """Drift gate: verify run_input hashes of DRIFT_GATED stages with saved progress."""
        saved = self.s.get_meta("fingerprints")
        if saved is None:
            self.s.set_meta("fingerprints", dict(self.p.fingerprints))
            self.s.set_meta("snapshot", dict(self.p.snapshot))
            return

        for st in self.p.stages:
            if (
                st.KEY in self.p.fingerprints
                and self.s.has_progress(st.KEY)
                and saved.get(st.KEY) != self.p.fingerprints[st.KEY]
            ):
                raise SessionConfigMismatchError(
                    f"config run_input for stage {st.KEY!r} changed since this session's work on it began. "
                    "Revert config.py or start a fresh session."
                )

    def run(self) -> None:
        """Execute all registered stages in order."""
        keys = [m.KEY for m in self.p.stages]
        for idx, st in enumerate(self.p.stages):
            cfg = self.p.cfgs[st.KEY]
            self._halt = False
            ex = None
            started_logged = False
            stage_tag = st.KEY.upper()
            try:
                with contextlib.ExitStack() as stack:
                    try:
                        inflight = self.s.calls_for(st.KEY, ("started", "data_received", "planned"))
                        if inflight:
                            logger.info("[%s]: %s", stage_tag, f"resuming {len(inflight)} in-flight call(s)")
                            started_logged = True
                            self._resume_inflight(st, cfg)

                        for attempt in range(1, st.MAX_ATTEMPTS + 1):
                            pending = self.s.pending_for(st.KEY, keys[:idx])
                            if attempt == 1 and not started_logged and (pending or (idx == 0 and not self.s.calls_for(st.KEY, ("completed",)))):
                                logger.info("[%s]: %s", stage_tag, f"starts (pending={len(pending)})" if pending else "starts")
                                started_logged = True

                            ready = []
                            for lead in pending:
                                skipped = st.skip(lead, cfg)
                                if skipped is None:
                                    ready.append(lead)
                                else:
                                    self.s.settle(st.KEY, st.FIELDS, lead["place_id"], skipped)  # Invariant 6

                            calls = st.plan(ready, cfg, self.s.calls_for(st.KEY, ("completed",)))
                            if not calls:
                                break

                            # Open local executor lazily only when there are calls to execute
                            if ex is None and hasattr(st, "open_executor"):
                                try:
                                    ex = stack.enter_context(st.open_executor(cfg))
                                except CallAborted as e:
                                    if e.halt_stage:
                                        break
                                    raise

                            retry = False
                            for call in calls:
                                retry |= self._run_call(st, cfg, call, attempt, ex)
                                if self._halt:
                                    break
                            if self._halt or not retry:
                                break
                    finally:
                        if ex is not None:
                            self.stage_stats[st.KEY] = dict(ex.stats)  # Survives a crash
            finally:
                if started_logged:
                    logger.info("[%s]: finish", stage_tag)

    def pending_anywhere(self) -> bool:
        return self.s.pending_anywhere([m.KEY for m in self.p.stages])

    def has_completed_source_call(self) -> bool:
        """True if the initial source stage has at least one completed call (B-2/D-29)."""
        if not self.p.stages:
            return False
        source_key = self.p.stages[0].KEY
        return bool(self.s.calls_for(source_key, ("completed",)))

    def finalizable(self) -> bool:
        """Finalizable only if source stage completed and no leads are pending anywhere (B-2/D-29)."""
        return self.has_completed_source_call() and not self.pending_anywhere()

    def _run_call(self, st: Any, cfg: Mapping[str, Any], call: Call, attempt: int, ex: Any) -> bool:
        rec = self.s.new_call(st.KEY, call, attempt)
        try:
            if ex is not None:
                items = ex.run(call)
                self.s.save_raw(rec, "LOCAL", items)
            else:
                assert self.c is not None, f"Stage {st.KEY!r} requires an Apify client"
                timeout = cfg.get("run_timeout_minutes")
                run_id = self.c.start(
                    st.ACTOR_ID,
                    dict(call.request),
                    timedelta(minutes=timeout) if timeout else None,
                )
                self.s.set_run_id(rec, run_id)  # Invariant 1
                status, items = self.c.wait(run_id)
                self.s.save_raw(rec, status, items)  # Invariant 2
            return self._apply(st, cfg, rec)
        except CallAborted as e:
            return self._aborted(rec, e)

    def _apply(self, st: Any, cfg: Mapping[str, Any], rec: dict[str, Any]) -> bool:
        if self.hooks.get("before_apply"):
            self.hooks["before_apply"](rec)
        call = rec["call"]
        ctx = CallContext(
            cfg=cfg,
            status=rec["run_status"],
            attempt=rec["attempt"],
            now=self.now,
        )
        covered_leads = (
            self.s.get_leads(call.covers)
            if hasattr(self.s, "get_leads")
            else [self.s.leads[pid] for pid in call.covers if pid in self.s.leads]
        )
        res = st.resolve(call, covered_leads, rec["raw"], ctx)  # Invariant 3
        self.s.apply_call(rec, st.KEY, st.FIELDS, res.outcomes, res.spawn)  # Invariants 4 & 5
        self.on_call(not res.retry)
        self.after_checkpoint()
        return res.retry

    def _aborted(self, rec: dict[str, Any], e: CallAborted) -> bool:
        self.s.mark(rec, "aborted", e.reason)  # Invariant 7
        self.on_call(False)
        if e.halt_stage:
            self._halt = True
        return False

    def _resume_inflight(self, st: Any, cfg: Mapping[str, Any]) -> None:
        for rec in self.s.calls_for(st.KEY, ("started", "data_received", "planned")):
            if rec["status"] == "started":  # Invariant 8: wait, never re-start
                assert self.c is not None, f"Stage {st.KEY!r} requires an Apify client to resume"
                if hasattr(self.c, "register_run") and hasattr(st, "ACTOR_ID"):
                    self.c.register_run(rec["run_id"], st.ACTOR_ID)
                status, items = self.c.wait(rec["run_id"])
                self.s.save_raw(rec, status, items)
            if rec["status"] == "data_received":
                try:
                    self._apply(st, cfg, rec)
                except CallAborted as e:
                    self._aborted(rec, e)
            elif rec["status"] == "planned":
                self.s.mark(rec, "abandoned", "crash before an Apify run id was returned")

    def adopt(self, stage_key: str, items: Any, status: str = "SUCCEEDED") -> None:
        """Adopt an external dataset into the stage's oldest unfinished call."""
        st = next((m for m in self.p.stages if m.KEY == stage_key), None)
        if st is None:
            raise AdoptError(f"Stage {stage_key!r} is not registered.")
        recs = self.s.calls_for(stage_key, ("started", "planned"))
        if not recs:
            raise AdoptError(f"stage {stage_key!r} has no unfinished call to adopt a dataset into.")
        self.s.save_raw(recs[0], status, items)
        try:
            self._apply(st, self.p.cfgs[stage_key], recs[0])
        except CallAborted as e:
            self._aborted(recs[0], e)
