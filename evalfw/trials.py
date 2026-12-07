"""Aggregate the trials of one multi-trial run (``evalfw run --trials k``).

Each trial is a complete, independent run (fresh clone, executor, checks, judge,
score). This module combines their ``report.json`` dicts; it never re-scores.

- Score statistics over the scored trials: mean, sample SD, standard error, a
  95% confidence interval (Student's t), median, min, max.
- Pass statistics: c of n scored trials passed. ``pass@j`` (at least one of j
  attempts passes) and ``pass^j`` (all j attempts pass) are the unbiased
  estimates from n samples with c passes:

      pass@j = 1 - C(n-c, j) / C(n, j)        pass^j = C(c, j) / C(n, j)

  so ``pass^1 == pass@1 == c/n``, and ``pass^n`` is 1 only if every trial passed.
- The run's verdict is the majority of the trials' verdicts (PASS only if more
  than half of the scored trials passed); the mean alone would hide a gate that
  failed in some trials.
- Per-criterion stability: each criterion's status in every trial, its met
  rate and whether all trials agree. Free-mode trials share one criteria set
  (frozen from the first judged trial), so their criteria line up by id.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from typing import Any

# Two-sided 95% critical values of Student's t, by degrees of freedom.
_T95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228,
        11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145, 15: 2.131, 16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093,
        20: 2.086, 25: 2.060, 30: 2.042, 40: 2.021, 60: 2.000, 120: 1.980}


def t95(df: int) -> float:
    if df < 1:
        raise ValueError("df must be at least 1")
    # Untabulated df: use the next smaller tabulated df, whose critical value is larger (a slightly wider interval).
    return _T95[max(d for d in _T95 if d <= df)]


def score_stats(scores: list[float]) -> dict[str, Any]:
    n = len(scores)
    if n == 0:
        return {"n": 0, "mean": None, "sd": None, "se": None, "ci95": None, "median": None, "min": None, "max": None}
    mean = statistics.fmean(scores)
    if n == 1:
        sd = se = None
        ci = None
    else:
        sd = statistics.stdev(scores)
        se = sd / math.sqrt(n)
        half = t95(n - 1) * se
        ci = [round(max(0.0, mean - half), 1), round(min(100.0, mean + half), 1)]
    r = lambda v: None if v is None else round(v, 1)  # noqa: E731
    return {"n": n, "mean": r(mean), "sd": r(sd), "se": r(se), "ci95": ci, "median": r(statistics.median(scores)),
            "min": r(min(scores)), "max": r(max(scores))}


def pass_estimates(n: int, c: int) -> dict[str, dict[str, float]]:
    """Unbiased pass@j and pass^j for j = 1..n from n trials with c passes."""
    at, hat = {}, {}
    for j in range(1, n + 1):
        total = math.comb(n, j)
        at[str(j)] = round(1 - math.comb(n - c, j) / total, 4)
        hat[str(j)] = round(math.comb(c, j) / total, 4)
    return {"pass_at": at, "pass_hat": hat}


# ---------------------------------------------------------------------------


def _rubric_leaf_rows(rubric: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def walk(node: dict[str, Any], group: str) -> None:
        if node.get("children"):
            for c in node["children"]:
                walk(c, group)
            return
        rows.append({"id": node["id"], "group": group, "criterion": node["criterion"], "weight": node.get("weight"),
                     "graded_by": "check" if node.get("check") else "judge", "gate": bool(node.get("gate"))})

    for group in ("requirements", "house", "preferences"):
        for n in rubric.get(group) or []:
            walk(n, group)
    return rows


def _rubric_status(report: dict[str, Any], cid: str) -> tuple[str | None, float | None]:
    node = ((report.get("score") or {}).get("nodes") or {}).get(cid)
    if node:
        return node.get("status"), node.get("score")
    for c in report.get("checks") or []:
        if c["id"] == cid:
            return c["status"], None
    grade = ((report.get("verdict") or {}).get("grades") or {}).get(cid)
    return (grade["status"], None) if grade else (None, None)


def _free_rows(criteria: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return [{"id": c["id"], "group": "user" if g == "user_criteria" else "judge", "criterion": c["criterion"],
             "weight": c.get("weight"), "graded_by": "judge", "gate": False}
            for g in ("user_criteria", "judge_criteria") for c in criteria.get(g, [])]


def _free_status(report: dict[str, Any], cid: str) -> tuple[str | None, float | None]:
    v = report.get("verdict") or {}
    for c in (v.get("user_criteria") or []) + (v.get("judge_criteria") or []):
        if c["id"] == cid:
            return c["status"], c.get("score")
    return None, None


def criteria_matrix(
    reports: list[dict[str, Any]],
    *,
    rubric: dict[str, Any] | None,
    fixed_criteria: dict[str, list[dict[str, Any]]] | None,
) -> list[dict[str, Any]]:
    """One row per criterion: its status and score in every trial (None where the trial has no grade)."""
    if rubric is not None:
        rows, lookup = _rubric_leaf_rows(rubric), _rubric_status
    elif fixed_criteria is not None:
        rows, lookup = _free_rows(fixed_criteria), _free_status
    else:
        return []
    for row in rows:
        graded = [lookup(r, row["id"]) for r in reports]
        statuses = [s for s, _ in graded]
        scores = [sc for _, sc in graded if sc is not None]
        counts = Counter(s for s in statuses if s is not None)
        decided = [s for s in statuses if s not in (None, "unverifiable")]
        row.update({
            "statuses": statuses,
            "scores": [sc for _, sc in graded],
            "counts": dict(counts),
            "met_rate": round(counts.get("met", 0) / len(decided), 3) if decided else None,
            "mean_score": round(statistics.fmean(scores), 1) if scores else None,
            "stable": len(set(decided)) <= 1,
        })
    return rows


def _sum_usage(usages: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for u in usages:
        for k, v in (u or {}).items():
            if isinstance(v, (int, float)):
                out[k] = out.get(k, 0) + int(v)
    return out


def trial_row(index: int, report: dict[str, Any], report_path: str) -> dict[str, Any]:
    score, ex, ch = report.get("score") or {}, report.get("executor") or {}, report.get("changes") or {}
    leak = report.get("leak_scan") or {}
    return {
        "trial": index,
        "run_dir": str(report.get("artifacts", {}).get("run directory", "")),
        "report": report_path,
        "status": report["status"],
        "error": report.get("error"),
        "final": score.get("final"),
        "verdict": score.get("verdict"),
        "gates_failed": score.get("gates_failed") or [],
        "executor_status": ex.get("status"),
        "executor_duration_s": ex.get("duration_s"),
        "executor_usage": ex.get("usage") or {},
        "tool_call_count": ex.get("tool_call_count", 0),
        "files_changed": ch.get("files_changed", 0),
        "insertions": ch.get("insertions", 0),
        "deletions": ch.get("deletions", 0),
        "judge_ok": (report.get("judge") or {}).get("ok"),
        "judge_duration_s": (report.get("judge") or {}).get("duration_s"),
        "judge_usage": (report.get("judge") or {}).get("usage") or {},
        "judge_confidence": (report.get("verdict") or {}).get("confidence"),
        "leak_signals": len(leak.get("findings") or []),
        "source_head": (report.get("workspace") or {}).get("source_head"),
        "warnings": report.get("warnings") or [],
    }


def aggregate(rows: list[dict[str, Any]], *, trials_requested: int, pass_threshold: float) -> dict[str, Any]:
    scored = [r for r in rows if r["final"] is not None]
    n, c = len(scored), sum(1 for r in scored if r["verdict"] == "PASS")
    if n == 0:
        verdict = "NO_SCORE"
    else:
        verdict = "PASS" if c > n / 2 else "FAIL"
    durations = [r["executor_duration_s"] for r in rows if r["executor_duration_s"]]
    return {
        "trials_requested": trials_requested,
        "trials_run": len(rows),
        "trials_scored": n,
        "scores": [r["final"] for r in rows],
        "score": score_stats([r["final"] for r in scored]),
        "pass_threshold": pass_threshold,
        "passes": c,
        "pass_rate": round(c / n, 4) if n else None,
        **(pass_estimates(n, c) if n else {"pass_at": {}, "pass_hat": {}}),
        "verdict": verdict,
        "verdict_rule": "PASS if more than half of the scored trials passed",
        "statuses": dict(Counter(r["status"] for r in rows)),
        "executor_statuses": dict(Counter(r["executor_status"] for r in rows)),
        "executor_mean_duration_s": round(statistics.fmean(durations), 1) if durations else None,
        "executor_usage_total": _sum_usage([r["executor_usage"] for r in rows]),
        "judge_usage_total": _sum_usage([r["judge_usage"] for r in rows]),
        "gates_failed": dict(Counter(g for r in rows for g in r["gates_failed"])),
    }
