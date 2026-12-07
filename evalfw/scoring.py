"""Deterministic scoring from the judge's per-criterion verdicts.

The judge scores each criterion (0-100) and weights it (1-5) within its group.
evalfw, not the judge, combines them:

    group_score = sum(weight * score) / sum(weight)
    final       = user_weight * user_group + (1 - user_weight) * judge_group

Criteria the judge marked ``unverifiable`` are left out of their group's
average (and listed in the result) instead of counting with whatever score the
judge attached. If the user gave no expected outcomes (or a group has no
verifiable criteria), the other group carries 100% of the score.

Rubric mode (frozen per-task rubrics) is scored by ``evalfw.rubric.score_rubric``.
"""

from __future__ import annotations

from typing import Any

DEFAULT_USER_WEIGHT = 0.7
DEFAULT_PASS_THRESHOLD = 70.0


def normalize_user_weight(value: float) -> float:
    """Accept 0-1 or a percentage (e.g. 70)."""
    if 1 < value <= 100:
        value = value / 100
    if not 0 <= value <= 1:
        raise ValueError("--user-weight must be between 0 and 1 (or 0-100 as a percentage)")
    return value


def group_score(criteria: list[dict[str, Any]]) -> float | None:
    counted = [c for c in criteria if c["status"] != "unverifiable"]
    total_w = sum(c["weight"] for c in counted)
    if not counted or total_w <= 0:
        return None
    return sum(c["weight"] * c["score"] for c in counted) / total_w


def compute_score(
    verdict: dict[str, Any],
    *,
    user_weight: float = DEFAULT_USER_WEIGHT,
    pass_threshold: float = DEFAULT_PASS_THRESHOLD,
) -> dict[str, Any]:
    u = group_score(verdict["user_criteria"])
    j = group_score(verdict["judge_criteria"])
    if u is not None and j is not None:
        wu, wj = user_weight, 1 - user_weight
    elif u is not None:
        wu, wj = 1.0, 0.0
    else:
        wu, wj = 0.0, 1.0
    final = (u or 0) * wu + (j or 0) * wj
    if u is None and j is None:
        wu = wj = 0.0
    all_criteria = verdict["user_criteria"] + verdict["judge_criteria"]
    counts = {s: 0 for s in ("met", "partially_met", "not_met", "unverifiable")}
    for c in all_criteria:
        counts[c["status"]] += 1
    no_score = u is None and j is None
    return {
        "mode": "free",
        "final": None if no_score else round(final, 1),
        "user_score": None if u is None else round(u, 1),
        "judge_score": None if j is None else round(j, 1),
        "weights_applied": {"user": round(wu, 3), "judge": round(wj, 3)},
        "pass_threshold": pass_threshold,
        "verdict": "NO_SCORE" if no_score else ("PASS" if final >= pass_threshold else "FAIL"),
        "status_counts": counts,
        "unverifiable": [c["id"] for c in all_criteria if c["status"] == "unverifiable"],
        "holistic_score": verdict.get("holistic_score"),
    }
