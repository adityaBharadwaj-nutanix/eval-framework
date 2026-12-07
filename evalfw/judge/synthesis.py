"""Cross-trial synthesis: one more judge pass that reads every trial of a multi-trial run.

Each trial was graded on its own, by a judge that saw only that attempt, and
evalfw computed the scores. The synthesis judge sees all the attempts side by
side and reports what a single trial cannot show: which failures recur, where
attempts diverge (and whether a divergence reflects the work or inconsistent
grading), and how reliable the agent is on this task. It never changes a score.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from evalfw.harness.base import Harness, ModelSpec, SessionConfig, ToolCall
from evalfw.judge.judge import JudgeOutcome, run_json_session
from evalfw.judge.schema import CONFIDENCE, JudgeOutputError, _str_list, extract_json
from evalfw.util import log, truncate, write_text

MAX_TRIAL_MESSAGE_CHARS = 3_000
MAX_TRIAL_ANSWER_CHARS = 6_000

SYNTHESIS_SCHEMA = """\
{
  "summary": "<4-8 sentences: how well, and how reliably, the agent does this task across the attempts>",
  "consistency": "high" | "medium" | "low",   // how alike the attempts' outcomes are
  "recurring_strengths": ["<a strength seen in most attempts>"],
  "recurring_failures": [
    {"issue": "<a failure seen in more than one attempt>", "trials": [1, 3], "criteria": ["<criterion ids>"]}
  ],
  "divergences": [
    {
      "criterion": "<criterion id whose status differs between attempts>",
      "explanation": "<what differs between the attempts' work, with evidence>",
      "grading_inconsistency": true | false   // true if the work is equivalent but was graded differently
    }
  ],
  "trial_notes": [{"trial": 1, "note": "<one line: what is distinctive about this attempt>"}],
  "best_trial": 1,
  "worst_trial": 2,
  "reliability_risks": ["<conditions under which the agent is likely to fail this task>"],
  "confidence": "high" | "medium" | "low"
}"""

_STATUS = {"met": "met", "partially_met": "partial", "not_met": "NOT met", "unverifiable": "unverif.", "blocked": "blocked",
           None: "-"}


def _matrix(criteria: list[dict[str, Any]], n: int) -> str:
    if not criteria:
        return "(no shared criteria)"
    head = "| Criterion | " + " | ".join(f"T{i}" for i in range(1, n + 1)) + " |"
    lines = [head, "|---|" + "---|" * n]
    for c in criteria:
        cells = " | ".join(_STATUS.get(s, str(s)) for s in c["statuses"])
        lines.append(f"| **{c['id']}** {truncate(c['criterion'], 120).replace('|', '/')} | {cells} |")
    return "\n".join(lines)


def _trial_block(i: int, report: dict[str, Any], answer_mode: bool) -> str:
    score, verdict, ex = report.get("score") or {}, report.get("verdict") or {}, report.get("executor") or {}
    arts, ch = report.get("artifacts") or {}, report.get("changes") or {}
    head = f"## Trial {i}: run status `{report['status']}`, executor status `{ex.get('status')}`"
    if score.get("final") is not None:
        head += f", score {score['final']:.1f} ({score['verdict']})"
    out = [head, ""]
    if report.get("error"):
        out += [f"Error: {report['error']}", ""]
    paths = [(k, arts[k]) for k in ("changes patch", "executor transcript") if k in arts]
    verdict_path = Path(arts.get("run directory", "")) / "judge" / "verdict.json"
    if arts.get("run directory") and verdict_path.is_file():
        paths.append(("grader's verdict", str(verdict_path)))
    out += [f"- {k}: `{v}`" for k, v in paths]
    if not answer_mode:
        out += [f"- Changes: {ch.get('files_changed', 0)} files, +{ch.get('insertions', 0)}/-{ch.get('deletions', 0)}"]
    if verdict:
        out += [f"- Grader's confidence: {verdict.get('confidence', 'n/a')}", ""]
        if verdict.get("summary"):
            out += ["Grader's summary:", "", verdict["summary"], ""]
        for title, key in (("Strengths", "strengths"), ("Weaknesses", "weaknesses"),
                           ("Unrelated or risky changes", "unrelated_or_risky_changes")):
            if verdict.get(key):
                out += [f"{title}:", *[f"- {truncate(s, 400)}" for s in verdict[key]], ""]
        disc = (verdict.get("executor_claims") or {}).get("discrepancies") or []
        if disc:
            out += ["Inaccurate claims in the agent's final message:", *[f"- {truncate(d, 300)}" for d in disc], ""]
    limit = MAX_TRIAL_ANSWER_CHARS if answer_mode else MAX_TRIAL_MESSAGE_CHARS
    label = "The agent's answer" if answer_mode else "The agent's final message"
    out += [f"{label}:", "", "<final_message>", truncate(ex.get("final_message", ""), limit) or "(empty)",
            "</final_message>", ""]
    return "\n".join(out)


def build_synthesis_prompt(
    *,
    task_prompt: str,
    reports: list[dict[str, Any]],
    criteria: list[dict[str, Any]],
    aggregate: dict[str, Any],
    answer_mode: bool,
) -> str:
    n = len(reports)
    s = aggregate["score"]
    stats = (f"mean {s['mean']}" + (f" ± {s['se']} (SE)" if s.get("se") is not None else "")
             + f", min {s['min']}, max {s['max']}") if s["n"] else "no trial was scored"
    what = "question" if answer_mode else "task"
    compare = ("compare the answers' facts with each other and, where they disagree, find out which is right"
               if answer_mode else
               "read the trials' `changes.patch` files to compare what the attempts actually did")
    trials = "\n".join(_trial_block(i, r, answer_mode) for i, r in enumerate(reports, 1))
    return f"""\
You are reviewing {n} independent attempts by the same AI agent at the same {what}. Each attempt was
graded on its own, by a grader that saw only that attempt, and the scores were computed from those
grades. You see all the attempts side by side. Your job is to report what no single grade can show:
how consistent the agent is, which failures recur, and why attempts differ.

# Rules

- Do NOT re-grade the attempts or propose scores; the scores are final. Grades are evidence, not truth:
  where attempts differ on a criterion, check the work itself and say whether the difference is real or
  the grading was inconsistent.
- You MAY read the files listed for each trial (its diff, transcript and grader's verdict) and run
  read-only commands. You MUST NOT modify anything.
- The agent's identity (harness and model) is withheld from you. Do not open `report.json`, `report.md`
  or `run.json` files: they name it. Do not speculate about it.

# The {what}

<task_prompt>
{task_prompt.strip()}
</task_prompt>

# Results so far

{aggregate['passes']} of {aggregate['trials_scored']} scored trials passed (threshold {aggregate['pass_threshold']:g});
scores: {stats}.

## Criteria status by trial

{_matrix(criteria, n)}

# The attempts

{trials}
# What to do

1. Find the strengths and failures that recur across attempts, citing trial numbers and criterion ids.
2. For every criterion whose status differs between attempts, {compare}, and explain the difference.
   Set `grading_inconsistency` to true when equivalent work was graded differently.
3. Note what is distinctive about each attempt, and name the best and worst attempt.
4. Respond with a single JSON object in a ```json fenced block, and nothing after it, following this
   schema exactly (comments are explanatory only, do not include them):

```
{SYNTHESIS_SCHEMA}
```
"""


def _int_list(value: Any) -> list[int]:
    out = []
    for v in value if isinstance(value, list) else [value]:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out


def validate_synthesis(obj: dict[str, Any], *, n_trials: int) -> dict[str, Any]:
    if not str(obj.get("summary") or "").strip():
        raise JudgeOutputError("'summary' is missing")

    def trial(v: Any) -> int | None:
        ids = _int_list(v)
        return ids[0] if ids and 1 <= ids[0] <= n_trials else None

    def level(v: Any) -> str:
        v = str(v or "").lower()
        return v if v in CONFIDENCE else "medium"

    failures = []
    for f in obj.get("recurring_failures") or []:
        if isinstance(f, dict) and f.get("issue"):
            failures.append({"issue": str(f["issue"]), "trials": [t for t in _int_list(f.get("trials")) if 1 <= t <= n_trials],
                             "criteria": _str_list(f.get("criteria"))})
        elif isinstance(f, str):
            failures.append({"issue": f, "trials": [], "criteria": []})
    divergences = []
    for d in obj.get("divergences") or []:
        if isinstance(d, dict) and d.get("criterion"):
            gi = d.get("grading_inconsistency")
            divergences.append({"criterion": str(d["criterion"]), "explanation": str(d.get("explanation") or ""),
                                "grading_inconsistency": gi if isinstance(gi, bool) else None})
    notes = []
    for t in obj.get("trial_notes") or []:
        if isinstance(t, dict) and trial(t.get("trial")) is not None:
            notes.append({"trial": trial(t.get("trial")), "note": str(t.get("note") or "")})
    return {
        "summary": str(obj["summary"]),
        "consistency": level(obj.get("consistency")),
        "recurring_strengths": _str_list(obj.get("recurring_strengths")),
        "recurring_failures": failures,
        "divergences": divergences,
        "trial_notes": sorted(notes, key=lambda t: t["trial"]),
        "best_trial": trial(obj.get("best_trial")),
        "worst_trial": trial(obj.get("worst_trial")),
        "reliability_risks": _str_list(obj.get("reliability_risks")),
        "confidence": level(obj.get("confidence")),
    }


def run_synthesis(
    harness: Harness,
    model: ModelSpec,
    *,
    run_dir: Path,
    task_prompt: str,
    reports: list[dict[str, Any]],
    criteria: list[dict[str, Any]],
    aggregate: dict[str, Any],
    answer_mode: bool,
    timeout_s: float,
    setting_sources: list[str] | None = None,
) -> JudgeOutcome:
    out_dir = run_dir / "synthesis"
    out_dir.mkdir(parents=True, exist_ok=True)
    prompt = build_synthesis_prompt(task_prompt=task_prompt, reports=reports, criteria=criteria,
                                    aggregate=aggregate, answer_mode=answer_mode)
    write_text(out_dir / "prompt.md", prompt)
    n = len(reports)

    def on_tool(call: ToolCall) -> None:
        if call.kind == "command":
            log(call.summary.replace(str(run_dir) + "/", ""), tag="synthesis")

    cfg = SessionConfig(role="judge", cwd=run_dir, model=model, transcript_path=out_dir / "transcript.jsonl",
                        read_only=True, setting_sources=setting_sources, on_tool_call=on_tool)
    # The parsed result lands in synthesis/verdict.json.
    return run_json_session(harness, cfg, prompt, lambda text: validate_synthesis(extract_json(text), n_trials=n),
                            out_dir, timeout_s, label="synthesis")
