"""actors/ -- ordered registry. LIST ORDER IS PIPELINE ORDER. Adding a stage (L3) or swapping a
stage module (L1/L2) edits this package (+ its config block) only. Imports no config."""
from collections import Counter
from typing import Any, Mapping, Optional, Sequence

from . import ads, links, maps, social

STAGES = [maps, links, social, ads]
RANK_ORDER = ("ads", "social", "maps")      # sort precedence AFTER tier: ads=Yes, followers desc, name

CSV_COLUMNS = [
    "Business Name",
    "Website",
    "Maps Place URL",
    "Total Score",
    "Reviews Count",
    "Instagram URL",
    "Facebook URL",
    "Instagram Followers",
    "Last Post Date",
    "Passed Filter Check",
    "Running Active Ads",
    "Ad ID (Manual Verify)",
    "Playwright Status",
    "Fallback Status",
]

# Final summary logging lives here alongside STAGES, RANK_ORDER, and CSV_COLUMNS rather than in
# export.py (which stays strictly generic/pure over any stage set) or main_apify.py (wiring only):
# any L1/L2/L3 scope change already edits actors/__init__.py to swap stages or update CSV_COLUMNS,
# so keeping SUMMARY_FIELDS and its formatter here keeps all end-goal presentation policy in one
# place without hardcoding individual label literals.
SUMMARY_FIELDS = ("Running Active Ads", "Passed Filter Check")


def format_summary(
    rows: Sequence[Mapping[str, Any]],
    fields: Sequence[str] = SUMMARY_FIELDS,
    tiers: Optional[Sequence[int]] = None,
) -> list[str]:
    """Build generic per-field label breakdown lines from exported rows (no hardcoded labels)."""
    lines: list[str] = [f"   {'Total records':<34}: {len(rows)}"]
    for field in fields:
        counts = Counter(str(r.get(field) or "") for r in rows)
        if not counts:
            continue
        lines.append(f"   --- {field} breakdown ---")
        for label, count in counts.most_common():
            display = label if label else "(blank)"
            lines.append(f"   {display:<35}: {count}")
    if tiers is not None:
        tier_counts = Counter(tiers)
        lines.append("   --- CSV tier breakdown (Item 12) ---")
        lines.append(f"   {'Tier 1 (definitive)':<35}: {tier_counts.get(1, 0)}")
        lines.append(f"   {'Tier 2 (ambiguous/undefined)':<35}: {tier_counts.get(2, 0)}")
        lines.append(f"   {'Tier 3 (no social data)':<35}: {tier_counts.get(3, 0)}")
    return lines
