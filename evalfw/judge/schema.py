"""Parse and validate the judge's JSON verdict."""

from __future__ import annotations

import json
import re
from typing import Any

STATUSES = ("met", "partially_met", "not_met", "unverifiable")
CONFIDENCE = ("high", "medium", "low")
DEFAULT_WEIGHT = 3


class JudgeOutputError(ValueError):
    pass


def extract_json(text: str) -> dict[str, Any]:
    """Return the last JSON object in ``text`` (fenced block preferred)."""
    if not text or not text.strip():
        raise JudgeOutputError("response was empty")
    blocks = re.findall(r"```(?:json)?\s*\n(.*?)\n\s*```", text, flags=re.DOTALL)
    candidates = [b for b in reversed(blocks) if b.strip().startswith("{")]
    first, last = text.find("{"), text.rfind("}")
    if first != -1 and last > first:
        candidates.append(text[first : last + 1])
    errors = []
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError as e:
            errors.append(str(e))
            continue
        if isinstance(obj, dict):
            return obj
    detail = f" ({errors[0]})" if errors else ""
    raise JudgeOutputError(f"no parseable JSON object found in the response{detail}")


def _num(value: Any, lo: float, hi: float, default: float) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, f))


def _str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, int, float)):
        return [str(value)]
    if isinstance(value, list):
        return [str(v) if not isinstance(v, (dict, list)) else json.dumps(v) for v in value]
    return [str(value)]


def _criteria(raw: Any, prefix: str, group: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise JudgeOutputError(f"{group} must be a list")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise JudgeOutputError(f"{group}[{i - 1}] must be an object")
        text = str(item.get("criterion") or "").strip()
        if not text:
            raise JudgeOutputError(f"{group}[{i - 1}] is missing 'criterion'")
        if "score" not in item:
            raise JudgeOutputError(f"{group}[{i - 1}] is missing 'score'")
        cid = str(item.get("id") or f"{prefix}{i}")
        if cid in seen:
            cid = f"{prefix}{i}"
        seen.add(cid)
        status = _norm_status(item.get("status"))
        crit = {
            "id": cid,
            "source": "user" if prefix == "U" else "judge",
            "criterion": text,
            "weight": _num(item.get("weight"), 1, 5, DEFAULT_WEIGHT),
            "status": status,
            "score": _num(item.get("score"), 0, 100, 0),
            "evidence": _str_list(item.get("evidence")),
            "reasoning": str(item.get("reasoning") or ""),
        }
        if prefix == "J":
            crit["rationale"] = str(item.get("rationale") or "")
        out.append(crit)
    return out


def frozen_criteria(verdict: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """The criteria of a free-mode verdict, without grades: reused to grade later trials of the same run."""

    def strip(c: dict[str, Any]) -> dict[str, Any]:
        keep = {k: c[k] for k in ("id", "source", "criterion", "weight") if k in c}
        if c.get("rationale"):
            keep["rationale"] = c["rationale"]
        return keep

    return {"user_criteria": [strip(c) for c in verdict["user_criteria"]],
            "judge_criteria": [strip(c) for c in verdict["judge_criteria"]]}


def _fixed_grades(obj: dict[str, Any], fixed: dict[str, list[dict[str, Any]]]) -> tuple[list, list, list[str]]:
    """Grades for a frozen criteria set. Ids, text and weights come from ``fixed``, never from the judge."""
    graded: dict[str, dict[str, Any]] = {}
    for group in ("user_criteria", "judge_criteria"):
        raw = obj.get(group) or []
        if not isinstance(raw, list):
            raise JudgeOutputError(f"{group} must be a list")
        for i, item in enumerate(raw):
            if not isinstance(item, dict):
                raise JudgeOutputError(f"{group}[{i}] must be an object")
            cid = str(item.get("id") or "").strip()
            if cid in graded:
                raise JudgeOutputError(f"criterion {cid} was graded more than once")
            graded[cid] = item
    known = {c["id"] for g in fixed.values() for c in g}
    missing = [cid for cid in (c["id"] for g in fixed.values() for c in g) if cid not in graded]
    if missing:
        raise JudgeOutputError(f"missing grades for criteria: {', '.join(missing)} (grade every listed criterion, keep its id)")
    out: dict[str, list[dict[str, Any]]] = {"user_criteria": [], "judge_criteria": []}
    for group, crits in fixed.items():
        for c in crits:
            item = graded[c["id"]]
            if "score" not in item:
                raise JudgeOutputError(f"grade for {c['id']} is missing 'score'")
            out[group].append({
                **c,
                "source": "user" if group == "user_criteria" else "judge",
                "status": _norm_status(item.get("status")),
                "score": _num(item.get("score"), 0, 100, 0),
                "evidence": _str_list(item.get("evidence")),
                "reasoning": str(item.get("reasoning") or ""),
            })
    ignored = [cid or "(no id)" for cid in graded if cid not in known]
    return out["user_criteria"], out["judge_criteria"], ignored


def validate_verdict(
    obj: dict[str, Any],
    *,
    expect_user_criteria: bool,
    fixed: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    if fixed is not None:
        user, judge, ignored = _fixed_grades(obj, fixed)
        holistic = obj.get("holistic_score")
        return {
            "user_criteria": user,
            "judge_criteria": judge,
            "criteria_frozen": True,
            "ignored_criteria": ignored,
            **_common(obj),
            "holistic_score": None if holistic is None else _num(holistic, 0, 100, 0),
        }
    user = _criteria(obj.get("user_criteria"), "U", "user_criteria")
    judge = _criteria(obj.get("judge_criteria"), "J", "judge_criteria")
    if expect_user_criteria and not user:
        raise JudgeOutputError("user_criteria is empty but the user provided expected outcomes")
    if not expect_user_criteria and user:
        # No user expectations were given; anything here is really judge-derived.
        for c in user:
            c["source"] = "judge"
            c["id"] = "J" + c["id"].lstrip("U")
        judge = user + judge
        user = []
    if not user and not judge:
        raise JudgeOutputError("no criteria were returned")

    holistic = obj.get("holistic_score")
    return {
        "user_criteria": user,
        "judge_criteria": judge,
        **_common(obj),
        "holistic_score": None if holistic is None else _num(holistic, 0, 100, 0),
    }


def _norm_status(value: Any) -> str:
    status = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    if status == "partial":
        status = "partially_met"
    return status if status in STATUSES else "unverifiable"


def _common(obj: dict[str, Any]) -> dict[str, Any]:
    """Fields shared by free-mode and rubric-mode verdicts."""
    claims = obj.get("executor_claims") if isinstance(obj.get("executor_claims"), dict) else {}
    commands = []
    for c in obj.get("commands_run") or []:
        if isinstance(c, dict):
            commands.append(
                {
                    "command": str(c.get("command", "")),
                    "purpose": str(c.get("purpose", "")),
                    "exit_code": c.get("exit_code"),
                    "output_excerpt": str(c.get("output_excerpt", "")),
                }
            )
        elif isinstance(c, str):
            commands.append({"command": c, "purpose": "", "exit_code": None, "output_excerpt": ""})
    confidence = str(obj.get("confidence") or "medium").lower()
    return {
        "commands_run": commands,
        "executor_claims": {
            "accurate": claims.get("accurate") if isinstance(claims.get("accurate"), bool) else None,
            "discrepancies": _str_list(claims.get("discrepancies")),
        },
        "unrelated_or_risky_changes": _str_list(obj.get("unrelated_or_risky_changes")),
        "strengths": _str_list(obj.get("strengths")),
        "weaknesses": _str_list(obj.get("weaknesses")),
        "summary": str(obj.get("summary") or ""),
        "confidence": confidence if confidence in CONFIDENCE else "medium",
    }


def validate_rubric_verdict(obj: dict[str, Any], *, required_ids: list[str]) -> dict[str, Any]:
    """Validate a rubric-mode verdict: one grade per required leaf id."""
    raw = obj.get("grades")
    if not isinstance(raw, list):
        raise JudgeOutputError("'grades' must be a list")
    required = set(required_ids)
    grades: dict[str, dict[str, Any]] = {}
    ignored: list[str] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise JudgeOutputError(f"grades[{i}] must be an object")
        gid = str(item.get("id") or "").strip()
        if gid not in required:
            ignored.append(gid or f"grades[{i}]")
            continue
        if gid in grades:
            raise JudgeOutputError(f"leaf {gid} was graded more than once")
        if not str(item.get("status") or "").strip():
            raise JudgeOutputError(f"grade for {gid} has no 'status'")
        grades[gid] = {
            "status": _norm_status(item.get("status")),
            "evidence": _str_list(item.get("evidence")),
            "reasoning": str(item.get("reasoning") or ""),
        }
    missing = [g for g in required_ids if g not in grades]
    if missing:
        raise JudgeOutputError(f"missing grades for leaves: {', '.join(missing)} (grade every leaf marked 'grade this')")
    merge = obj.get("mergeability") if isinstance(obj.get("mergeability"), dict) else {}
    mergeable = merge.get("mergeable_as_is")
    return {
        "mode": "rubric",
        "grades": grades,
        "ignored_grades": ignored,
        "mergeability": {
            "mergeable_as_is": mergeable if isinstance(mergeable, bool) else None,
            "estimated_fix_minutes": None if merge.get("estimated_fix_minutes") is None
            else _num(merge.get("estimated_fix_minutes"), 0, 100_000, 0),
            "blocking_issues": _str_list(merge.get("blocking_issues")),
        },
        **_common(obj),
    }


def parse_rubric_verdict(text: str, *, required_ids: list[str]) -> dict[str, Any]:
    return validate_rubric_verdict(extract_json(text), required_ids=required_ids)


def parse_verdict(
    text: str,
    *,
    expect_user_criteria: bool,
    fixed: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    return validate_verdict(extract_json(text), expect_user_criteria=expect_user_criteria, fixed=fixed)
