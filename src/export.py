"""export.py -- PURE: columns, tier, ordering, pending labels.
No file I/O, no stage-key literals, no business values (those come from stage modules).
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence
from contracts import Kind


def columns(stages: Sequence[Any], column_order: Optional[Sequence[str]] = None) -> list[str]:
    """Return CSV columns for active stages, preserving column_order if provided."""
    stage_fields = {f for s in stages for f in s.FIELDS}
    if column_order:
        return [c for c in column_order if c in stage_fields]
    return [f for s in stages for f in s.FIELDS]


def _grade(stage: Any, lead: Mapping[str, Any], kind: str) -> int:
    if hasattr(stage, "grade"):
        return stage.grade(lead, Kind(kind))
    return 2 if Kind(kind) is Kind.AMBIGUOUS else 1


def tier(lead: Mapping[str, Any], kinds: Mapping[str, str], stages: Sequence[Any]) -> int:
    """Worst grade across the stages the lead has settled (1 best .. 3 no data)."""
    grades = [_grade(s, lead, kinds[s.KEY]) for s in stages if s.KEY in kinds]
    return max(grades or [1])


def row_for(lead: Mapping[str, Any], kinds: Mapping[str, str], stages: Sequence[Any]) -> dict[str, Any]:
    """Generate a CSV row dict for a lead.
    Unsettled stages get on_pending() overlay first, then DEFAULTS, then ''."""
    row = {}
    for s in stages:
        pending = s.KEY not in kinds
        overlay = s.on_pending(lead) if (pending and hasattr(s, "on_pending")) else {}
        defaults = getattr(s, "DEFAULTS", {})
        for f in s.FIELDS:
            if pending:
                v = overlay.get(f)
            else:
                v = lead.get(f)
            if v is None:
                v = defaults.get(f, "")
            if v is None:
                v = ""
            row[f] = v
    return row


def ordered_rows(
    leads: Sequence[Mapping[str, Any]],
    kinds_by_lead: Mapping[str, Mapping[str, str]],
    stages: Sequence[Any],
    rank_order: Sequence[str],
) -> list[dict[str, Any]]:
    """Sort leads by tier and per-stage rank precedence, and format each row."""
    by_key = {s.KEY: s for s in stages}

    def sort_key(lead: Mapping[str, Any]):
        kinds = kinds_by_lead.get(lead["place_id"], {})
        rank_keys = []
        for k in rank_order:
            st = by_key.get(k)
            if st and hasattr(st, "rank"):
                rank_keys.extend(st.rank(lead))
        return (tier(lead, kinds, stages), *rank_keys)

    sorted_leads = sorted(leads, key=sort_key)
    return [row_for(l, kinds_by_lead.get(l["place_id"], {}), stages) for l in sorted_leads]
