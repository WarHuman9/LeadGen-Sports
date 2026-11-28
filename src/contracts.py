"""contracts.py -- shared vocabulary only: types, two exceptions, startup validation.
Imports nothing from the project. No shape enum: how a stage groups leads into calls is
its own plan()."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Mapping, Optional

Lead = dict[str, Any]


class Kind(str, Enum):
    DEFINITIVE = "definitive"   # a clean answer (incl. a clean "No" / "Other (...)")
    AMBIGUOUS = "ambiguous"     # found the thing, could not get a clean answer
    SKIPPED = "skipped"         # stage did not apply to this lead
    ERROR = "error"


@dataclass(frozen=True)
class Call:
    scope: str                  # stable label ("batch", a lead id, "maps")
    request: Mapping[str, Any]  # Apify run_input, or args for a local executor
    covers: tuple[str, ...]     # lead ids this call answers; () = source call


@dataclass(frozen=True)
class CallContext:
    cfg: Mapping[str, Any]      # this stage's config block (treat as read-only)
    status: Optional[str]       # Apify run status ("LOCAL" for local executors)
    attempt: int
    now: datetime               # injected, tz-aware UTC, fixed for the whole run

    def __init__(
        self,
        cfg: Mapping[str, Any],
        status: Optional[str],
        attempt: int,
        now: datetime,
    ) -> None:
        object.__setattr__(self, "cfg", cfg)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "attempt", attempt)
        object.__setattr__(self, "now", now)


@dataclass(frozen=True)
class Outcome:
    fields: Mapping[str, Any]   # keys MUST be a subset of the stage's FIELDS
    kind: Kind
    proceed: bool = True


@dataclass(frozen=True)
class Resolution:
    outcomes: Mapping[str, Outcome]   # covered leads NOT listed stay pending (= resumable)
    spawn: tuple[Lead, ...] = ()      # new leads; appended union-only, keyed by place_id
    retry: bool = False               # ask the runner to re-plan (capped by MAX_ATTEMPTS)


@dataclass
class Executor:
    """What a local stage's open_executor() yields. `stats` is mutated live by the executor;
    the runner keeps the reference and logs it in a `finally`, so it survives a crash."""
    run: Callable[[Call], list]
    stats: dict[str, Any]


class CallAborted(Exception):
    """A call produced nothing settle-able (no browser, failed-empty Maps run). Recorded as
    `aborted` (raw kept as evidence if it was already committed), never counts as history; its
    leads stay pending. halt_stage=True stops planning further calls for this stage this run."""
    def __init__(self, reason: str, halt_stage: bool = False):
        super().__init__(reason)
        self.reason, self.halt_stage = reason, halt_stage


class StageSpecError(Exception):
    """Startup validation failure for a stage module or the registry."""


class StageConfigError(Exception):
    """Semantic config problem reported by a stage's validate_cfg()."""


# A stage is a MODULE exposing (duck-typed, validated at startup):
#   KEY, FIELDS, NEEDS, MAX_ATTEMPTS
#   skip(lead, cfg) -> Optional[Outcome]            None = process; Outcome = settle without a call
#   plan(pending, cfg, history) -> list[Call]
#   resolve(call, leads, items, ctx) -> Resolution  (PURE; may raise CallAborted)
# exactly one execution mode:  ACTOR_ID: str   |   open_executor(cfg) -> context manager yielding Executor
# optional: DRIFT_GATED, DEFAULTS, validate_cfg(block), describe(block), grade(lead, kind),
#           rank(lead), on_pending(lead) -> dict
_REQUIRED = ("KEY", "FIELDS", "NEEDS", "MAX_ATTEMPTS", "skip", "plan", "resolve")


def validate_stage_module(m: Any) -> None:
    name = getattr(m, "__name__", repr(m))
    missing = [n for n in _REQUIRED if not hasattr(m, n)]
    if missing:
        raise StageSpecError(f"{name}: missing {missing}")
    if hasattr(m, "ACTOR_ID") == hasattr(m, "open_executor"):
        raise StageSpecError(f"{name}: define exactly one of ACTOR_ID or open_executor")


def validate_registry(stages: list[Any]) -> None:
    seen: set[str] = set()
    keys: set[str] = set()
    for m in stages:
        validate_stage_module(m)
        if m.KEY in keys:
            raise StageSpecError(f"duplicate stage key {m.KEY!r}")
        keys.add(m.KEY)
        if m.NEEDS - seen:
            raise StageSpecError(f"{m.KEY!r} needs {sorted(m.NEEDS - seen)} from earlier stages")
        if seen & set(m.FIELDS):
            raise StageSpecError(f"{m.KEY!r} redeclares {sorted(seen & set(m.FIELDS))}")
        seen |= set(m.FIELDS)
