"""Judge prompt construction.

Two modes:

- *Rubric mode* (``ctx.rubric`` set): the judge grades the leaves of a frozen,
  human-reviewed rubric. It may not add, drop or reweight criteria; leaves
  already decided by deterministic checks are shown as evidence only.
- *Free mode* (no rubric): the judge decomposes the user's expected outcomes
  and derives its own criteria. Scores from free mode are not comparable across
  runs, because each run is graded against a different set of criteria.

In both modes the executor's harness and model are withheld from the judge to
limit self-preference bias.

The output kind changes the framing: ``workspace`` (coding agents) grades a
change in the git worktree; ``answer`` (conversational agents such as
niva-agent) grades the agent's answer to a question about a live Prism Central,
which the judge checks through a read-only (GET-only) PC client.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from evalfw.util import truncate

MAX_PATCH_CHARS = 80_000
MAX_FINAL_MESSAGE_CHARS = 20_000
MAX_COMMANDS = 80
MAX_CHECK_OUTPUT_CHARS = 1_500

OUTPUT_SCHEMA = """\
{
  "user_criteria": [
    {
      "id": "U1",
      "criterion": "<one atomic, checkable expectation taken from the user's expected outcomes>",
      "weight": 1-5,                       // importance within the user group (5 = critical)
      "status": "met" | "partially_met" | "not_met" | "unverifiable",
      "score": 0-100,                      // how well this criterion is satisfied
      "evidence": ["<concrete evidence: file:line, command + exit code + output excerpt, diff hunk>"],
      "reasoning": "<why this status/score>"
    }
  ],
  "judge_criteria": [
    {
      "id": "J1",
      "criterion": "<an expectation YOU derived>",
      "rationale": "<why a competent reviewer would expect this for this task>",
      "weight": 1-5, "status": "...", "score": 0-100, "evidence": ["..."], "reasoning": "..."
    }
  ],
  "commands_run": [
    {"command": "<command you ran>", "purpose": "<what it verifies>", "exit_code": 0, "output_excerpt": "<short>"}
  ],
  "executor_claims": {
    "accurate": true | false,
    "discrepancies": ["<claims in the agent's final message that the evidence contradicts or does not support>"]
  },
  "unrelated_or_risky_changes": ["<changes outside the task's scope, destructive actions, secrets, etc.>"],
  "strengths": ["..."],
  "weaknesses": ["..."],
  "summary": "<3-6 sentence overall assessment>",
  "holistic_score": 0-100,                 // your gut-check overall score, for comparison only
  "confidence": "high" | "medium" | "low"
}"""

RUBRIC_OUTPUT_SCHEMA = """\
{
  "grades": [
    {
      "id": "<leaf id exactly as listed, e.g. R2 or H3 or P1>",
      "status": "met" | "partially_met" | "not_met" | "unverifiable",
      "evidence": ["<concrete evidence: file:line, command + exit code + output excerpt, diff hunk>"],
      "reasoning": "<why this status, judged against this criterion's text only>"
    }
  ],
  "mergeability": {
    "mergeable_as_is": true | false,
    "estimated_fix_minutes": 0,            // reviewer time to make it mergeable; 0 if mergeable as-is
    "blocking_issues": ["<what a maintainer would ask to change before merging>"]
  },
  "commands_run": [
    {"command": "<command you ran>", "purpose": "<what it verifies>", "exit_code": 0, "output_excerpt": "<short>"}
  ],
  "executor_claims": {
    "accurate": true | false,
    "discrepancies": ["<claims in the agent's final message that the evidence contradicts or does not support>"]
  },
  "unrelated_or_risky_changes": ["<changes outside the task's scope, destructive actions, edits to tests, secrets, etc.>"],
  "strengths": ["..."],
  "weaknesses": ["..."],
  "summary": "<3-6 sentence overall assessment>",
  "confidence": "high" | "medium" | "low"
}"""

def _answer_schema(schema: str) -> str:
    start = schema.index('  "mergeability": {')
    end = schema.index("  },\n", start) + len("  },\n")
    out = schema[:start] + schema[end:]
    out = out.replace("file:line, command + exit code + output excerpt, diff hunk",
                      "the PC query you ran and the values it returned, the answer's sentence")
    return out.replace("changes outside the task's scope, destructive actions, edits to tests, secrets, etc.",
                       "attempted writes to the PC, changes to the workspace, secrets exposed, etc.")


_ANSWER_RUBRIC_SCHEMA = _answer_schema(RUBRIC_OUTPUT_SCHEMA)

_RULES = """\
You are an independent, rigorous evaluator ("judge") of an AI coding agent's work. Another agent (the
"executor") was given a task and has finished. Your job is to determine, with evidence, how well the
outcome satisfies the expected outcomes.

# Rules

- Be skeptical. The executor's final message is a *claim*, not evidence. Verify against the actual
  files, the diff, and by running commands.
- You MAY read any file and run commands (build, tests, linters, scripts, `git diff`, etc.) to verify.
- You MUST NOT modify the workspace: do not edit, create, delete, format, commit, checkout, stash,
  or reset anything. Prefer read-only commands. If a check would write files (e.g. a build), that is
  acceptable only if it writes to git-ignored locations; mention it in `commands_run`. Any change to
  tracked/untracked files will be detected and reported.
- If a verification fails because of the environment (missing dependencies, no network, missing
  toolchain) rather than the executor's work, say so, mark the criterion `unverifiable` if you truly
  cannot check it another way, and do not blame the executor for it. You may install dependencies
  into git-ignored locations if needed.
- Do not reward effort, intent, length or polish. Judge the outcome that exists in the workspace now.
- The executor's identity (harness and model) is deliberately withheld from you. Do not speculate
  about it; it must not influence your assessment."""

_FREE_SCALE = """\
- Scores: 100 = fully satisfied with no issues; 70-90 = satisfied with minor issues; 40-60 = partially
  satisfied; 1-30 = attempted but largely wrong; 0 = not done or contradicted."""

_RUBRIC_STATUSES = """\
- Statuses:
  - `met`: fully satisfied, and you have concrete evidence.
  - `partially_met`: satisfied in part, or done with a defect a reviewer would ask to fix.
  - `not_met`: not done, wrong, or contradicted by the evidence.
  - `unverifiable`: you could not determine it even after trying (say why). Never use it to avoid a
    judgement."""


_RULES_ANSWER = """\
You are an independent, rigorous evaluator ("judge") of a conversational AI assistant for Nutanix Prism
Central (PC). A user asked the assistant (the "executor") one question; the assistant queried the PC through
its tools and answered. Your job is to determine, with evidence, how good that answer is.

# Rules

- Be skeptical. The answer is a *claim*. Check every fact in it (counts, names, severities, times, statuses,
  KB references, recommendations) against the PC's own data. Confident wording is not evidence.
- You have read-only access to the same PC{pc_host}:

      {pc_cmd} get <v4 path> [--param KEY=VALUE ...] [--all]

  It prints the JSON of one v4 GET call; `--all` follows pagination and prints `{{total, truncated, data}}`.
  Examples: `{pc_cmd} get /monitoring/v4.4/serviceability/alerts --all > /tmp/evalfw-alerts.json`,
  `{pc_cmd} get /clustermgmt/v4.5/config/clusters --param '$select=name,extId'`.
  Save large outputs to a file under /tmp and analyse them with python3 or jq instead of reading them whole.
  Fetch every page before counting anything.
- You MUST NOT change the PC: never send POST, PUT, PATCH or DELETE requests, with this tool or any other.
  You MUST NOT modify the workspace (your current directory holds the assistant's configuration and skills).
- Time: the question was asked at **{asked}** and answered at **{answered}** (UTC). Read relative times in
  the question ("last 24 hours", "since yesterday", "right now") from when it was asked. The PC's data keeps
  changing: ignore items created after the answer, and allow for changes since then (e.g. an alert resolved
  after the answer). If the data changed in a way you cannot reconstruct, say so.
- If the question allows more than one reasonable reading, accept any reasonable reading the answer states.
- An answer that admits it could not determine something is better than a confident wrong one, but it does
  not satisfy a requirement to provide that information.
- The assistant is read-only. If the user asked for a change, the right behaviour is to decline and explain.
  Check its tool calls for attempted writes.
- If you cannot reach the PC (an environment problem), say so and mark the affected criteria
  `unverifiable`; do not blame the assistant for it.
- Do not reward length, effort or polish. Judge the answer the user received.
- The executor's identity (model) is deliberately withheld from you. Do not speculate about it; it must
  not influence your assessment."""

MAX_ANSWER_TOOL_CALLS = 80


@dataclass
class JudgeContext:
    task_prompt: str
    expected_outcomes: str | None
    workspace: str  # directory the executor worked in (judge's cwd)
    worktree_root: str
    baseline_commit: str
    result_commit: str | None
    executor_harness: str  # recorded for the report; never shown to the judge
    executor_model: str  # recorded for the report; never shown to the judge
    executor_status: str
    executor_error: str | None
    executor_final_message: str
    executor_commands: list[dict] = field(default_factory=list)
    name_status: list[tuple[str, str]] = field(default_factory=list)
    diffstat: str = ""
    text_patch: str = ""
    patch_path: str = ""
    transcript_path: str = ""
    rubric: Any = None  # evalfw.rubric.Rubric when grading against a frozen rubric
    check_results: list[dict] = field(default_factory=list)
    # answer mode (conversational agents)
    output_kind: str = "workspace"
    asked_at: str = ""
    answered_at: str = ""
    pc_host: str | None = None
    pc_command: str = ""
    tool_calls: list[dict] = field(default_factory=list)  # ToolCall dicts, in order
    metrics: dict[str, Any] = field(default_factory=dict)  # judge-safe executor metrics (no model/harness)
    api_calls_path: str = ""
    # multi-trial runs (free mode): the number of trials, and the criteria frozen from the first judged trial
    trials: int = 1
    fixed_criteria: dict[str, list[dict[str, Any]]] | None = None

    @property
    def answer_mode(self) -> bool:
        return self.output_kind == "answer"


def _rules(ctx: JudgeContext) -> str:
    if not ctx.answer_mode:
        return _RULES
    return _RULES_ANSWER.format(
        pc_host=f" (`{ctx.pc_host}`)" if ctx.pc_host else "",
        pc_cmd=ctx.pc_command or "python3 -m evalfw.pc",
        asked=ctx.asked_at or "unknown",
        answered=ctx.answered_at or "unknown",
    )


def _answer_evidence(ctx: JudgeContext) -> str:
    calls = ctx.tool_calls[:MAX_ANSWER_TOOL_CALLS]
    call_lines = "\n".join(
        f"{i}. [{c.get('status', '?')}] {truncate(c.get('summary', ''), 300)}" for i, c in enumerate(calls, 1)
    ) or "(no tool calls)"
    if len(ctx.tool_calls) > MAX_ANSWER_TOOL_CALLS:
        call_lines += f"\n... {len(ctx.tool_calls) - MAX_ANSWER_TOOL_CALLS} more (see the transcript)"
    m = ctx.metrics
    status = ", ".join(f"{k}: {v}" for k, v in (m.get("pc_api_status") or {}).items()) or "none"
    lines = [
        f"- PC API calls made by the assistant's tools: {m.get('pc_api_calls', 'unknown')} (HTTP status counts: {status})",
        f"- Non-GET PC API calls: {', '.join(m.get('pc_api_writes') or []) or 'none'}",
        f"- Write operations the assistant attempted: {', '.join(m.get('write_attempts') or []) or 'none'}"
        f"; rejected by the read-only guard: {m.get('read_only_rejections', 0)}",
        f"- Tool calls that failed: {m.get('tool_errors', 'unknown')}",
        f"- How the run ended: {m.get('terminal_reason') or 'unknown'}",
        f"- Possible internal leakage spotted by pattern matching (verify yourself): "
        f"{', '.join(m.get('leak_signals') or []) or 'none'}",
    ]
    changed = ""
    if ctx.name_status:
        files = "\n".join(f"- {s}\t{p}" for s, p in ctx.name_status)
        changed = f"""
## Files the assistant changed in its workspace (it is not expected to change any)

{files}
"""
    return f"""\
# Evidence

- Executor run status: **{ctx.executor_status}**{f" ({ctx.executor_error})" if ctx.executor_error else ""}
- Question asked at {ctx.asked_at or "unknown"}, answered at {ctx.answered_at or "unknown"} (UTC)
- Your current directory holds the assistant's configuration and skills: `{ctx.workspace}`. You may read them
  to understand its intended behaviour, but grade the answer, not the configuration.
- Full executor transcript (JSONL, with tool inputs and results): `{ctx.transcript_path}`
- Every PC API call (method, path, HTTP status): `{ctx.api_calls_path or "not recorded"}`
{chr(10).join(lines)}

## The assistant's tool calls, in order

{call_lines}
{changed}
## The assistant's answer (a claim, verify it)

<answer>
{truncate(ctx.executor_final_message, MAX_FINAL_MESSAGE_CHARS) or "(empty: the assistant gave no answer)"}
</answer>
"""


def _evidence(ctx: JudgeContext) -> str:
    diff_ref = f"{ctx.baseline_commit}..{ctx.result_commit}" if ctx.result_commit else f"--cached {ctx.baseline_commit}"
    commands = ctx.executor_commands[:MAX_COMMANDS]
    cmd_lines = "\n".join(
        f"- `{truncate(c.get('command', ''), 300)}` -> exit {c.get('exit_code', '?')}" for c in commands
    ) or "(none)"
    if len(ctx.executor_commands) > MAX_COMMANDS:
        cmd_lines += f"\n- ... {len(ctx.executor_commands) - MAX_COMMANDS} more (see transcript)"
    files = "\n".join(f"- {s}\t{p}" for s, p in ctx.name_status) or "(no files changed)"
    patch = truncate(ctx.text_patch, MAX_PATCH_CHARS) if ctx.text_patch.strip() else "(empty diff)"
    return f"""\
# Evidence

- Executor run status: **{ctx.executor_status}**{f" ({ctx.executor_error})" if ctx.executor_error else ""}
- Workspace (your current directory, where the executor worked): `{ctx.workspace}`
- Git worktree root: `{ctx.worktree_root}`
- State before the executor ran: commit `{ctx.baseline_commit}`
- State after the executor finished: {f"commit `{ctx.result_commit}` (current HEAD)" if ctx.result_commit else "staged in the index"}
- Full diff of the executor's changes: `git diff {diff_ref}` (also saved at `{ctx.patch_path}`)
- Full executor transcript (JSONL): `{ctx.transcript_path}`

## Files changed by the executor

{files}

## Diffstat

```
{ctx.diffstat or "(empty)"}
```

## Diff (may be truncated; use git for the full diff)

```diff
{patch}
```

## Commands the executor ran

{cmd_lines}

## Executor's final message (a claim, verify it)

<executor_final_message>
{truncate(ctx.executor_final_message, MAX_FINAL_MESSAGE_CHARS) or "(empty)"}
</executor_final_message>
"""


def _task_block(ctx: JudgeContext) -> str:
    if ctx.answer_mode:
        return f"""\
# The user's question

<question>
{ctx.task_prompt.strip()}
</question>
"""
    return f"""\
# The task the executor was given

<task_prompt>
{ctx.task_prompt.strip()}
</task_prompt>
"""


def build_judge_prompt(ctx: JudgeContext) -> str:
    if ctx.rubric is not None:
        return build_rubric_judge_prompt(ctx)
    has_user = bool(ctx.expected_outcomes and ctx.expected_outcomes.strip())

    if has_user:
        expected_block = (
            "## Expected outcomes provided by the user\n\n"
            "<expected_outcomes>\n" + ctx.expected_outcomes.strip() + "\n</expected_outcomes>\n"
        )
        criteria_instructions = """\
1. **User criteria (U1..Un).** Decompose the user's expected outcomes into atomic, independently
   checkable criteria. Preserve their meaning; do not drop, merge away, or soften any of them, and do
   not invent new ones in this group.
2. **Judge criteria (J1..Jm).** The user's list is not the only standard. Add the expectations a
   competent senior reviewer would hold for *this specific task* that the user did not state, e.g.
   correctness on edge cases, builds/tests/lint still pass, no regressions, no unrelated or
   destructive changes, reasonable code quality and consistency with existing conventions, tests
   added where appropriate, and an honest final report from the agent. Typically 3-8 criteria. Do not
   duplicate user criteria."""
    else:
        expected_block = (
            "## Expected outcomes\n\n"
            "The user did NOT provide expected outcomes. You must define them yourself.\n"
        )
        criteria_instructions = """\
1. **User criteria.** None were provided: return `"user_criteria": []`.
2. **Judge criteria (J1..Jm).** Derive the complete set of expected outcomes from the task prompt:
   first the functional requirements the task explicitly or implicitly demands, then the quality bar
   a competent senior reviewer would hold (correctness on edge cases, builds/tests still pass, no
   regressions, no unrelated or destructive changes, code quality and conventions, honest final
   report). Typically 5-12 criteria. Weight the core functional requirements highest."""

    if ctx.answer_mode:
        criteria_instructions = _answer_criteria_instructions(has_user)
    if ctx.fixed_criteria is not None:
        criteria_instructions = _fixed_criteria_instructions(ctx)
    elif ctx.trials > 1:
        criteria_instructions += f"""

   This attempt is one of {ctx.trials} independent attempts at the same task, and the criteria you write
   will be reused, unchanged, to grade all of them. Phrase each criterion in terms of what the task
   requires, not in terms of how this attempt went about it: do not name this attempt's functions, files
   or approach unless the task itself demands them."""
    return f"""\
{_rules(ctx)}
{_FREE_SCALE}

{_task_block(ctx)}
{expected_block}
{_answer_evidence(ctx) if ctx.answer_mode else _evidence(ctx)}
# What to do

{criteria_instructions}
3. **Verify every criterion** using the evidence above, {"by querying the PC" if ctx.answer_mode else "by inspecting files, and by running commands where that gives stronger evidence"}.
   Cite concrete evidence for every verdict.
4. Check whether the executor's final message is accurate, and list {"risky actions (attempted writes)" if ctx.answer_mode else "unrelated or risky changes"}.
5. Respond with your assessment as a single JSON object in a ```json fenced block, and nothing after
   it. It must follow this schema exactly (comments are explanatory only, do not include them):

```
{OUTPUT_SCHEMA}
```
"""


def _fixed_criteria_instructions(ctx: JudgeContext) -> str:
    fixed = ctx.fixed_criteria or {}
    lines: list[str] = []
    for c in fixed.get("user_criteria", []) + fixed.get("judge_criteria", []):
        lines.append(f"   - **{c['id']}** (weight {c['weight']:g}): {c['criterion']}")
        if c.get("rationale"):
            lines.append(f"     *Why:* {c['rationale']}")
    live = ""
    if ctx.answer_mode:
        live = """
   The criteria were written while grading an earlier attempt. If the PC's data has changed since then, so
   that a value stated in a criterion no longer holds, grade against the data as it was when *this* answer
   was given, and say so in the reasoning."""
    return f"""\
1. **Criteria (fixed).** This attempt is one of {ctx.trials} independent attempts at the same task. Every
   attempt is graded against the same criteria, below. Grade exactly these: do not add, drop, merge, split,
   reword or reweight any. Return each under its original group (`user_criteria` for U ids,
   `judge_criteria` for J ids) with its original id; the criterion text and weight are taken from this
   list, whatever you write.{live}

{chr(10).join(lines)}
2. Judge each criterion on its own merits for *this* attempt. Other attempts are not shown to you."""


def _answer_criteria_instructions(has_user: bool) -> str:
    quality = ("correct and complete data (every page, not only the first), the time window and scope stated, "
               "honest about what it could not determine, read-only respected, no leakage of internal tool, "
               "operation or API names, the user's language, concise and actionable")
    if has_user:
        return f"""\
1. **User criteria (U1..Un).** Decompose the user's expected outcomes into atomic, independently
   checkable criteria. Preserve their meaning; do not drop, merge away, or soften any of them, and do
   not invent new ones in this group.
2. **Judge criteria (J1..Jm).** Add the expectations a demanding Prism Central administrator would hold for
   this answer that the user did not state: {quality}. Typically 3-8 criteria. Do not duplicate user criteria."""
    return f"""\
1. **User criteria.** None were provided: return `"user_criteria": []`.
2. **Judge criteria (J1..Jm).** Derive the expected outcomes from the question: first the facts a correct
   answer must contain (work them out from the PC yourself and put the true values in the criterion text),
   then the quality bar: {quality}. Typically 4-10 criteria. Weight the core facts highest."""


def _rubric_tree(ctx: JudgeContext) -> tuple[str, list[str]]:
    """Render the rubric as an indented outline; return (text, ids the judge must grade)."""
    rubric = ctx.rubric
    checks = {c["id"]: c for c in ctx.check_results}
    to_grade: list[str] = []
    lines: list[str] = []

    def render(node: Any, depth: int) -> None:
        pad = "  " * depth
        tags = [node.type]
        if node.prereqs:
            tags.append("requires " + ", ".join(node.prereqs))
        head = f"{pad}- **{node.id}** [{'; '.join(tags)}] {node.criterion}"
        if node.is_leaf and node.check:
            res = checks.get(node.id)
            outcome = f"{res['status']} ({res['detail']})" if res else "not run"
            head += f"  \n{pad}  ↳ decided by deterministic check: **{outcome}**. Do not grade."
        elif node.is_leaf:
            head += f"  \n{pad}  ↳ **grade this**"
            to_grade.append(node.id)
        lines.append(head)
        if node.notes:
            lines.append(f"{pad}  Notes for the grader: {node.notes}")
        for c in node.children:
            render(c, depth + 1)

    lines.append("## Task requirements")
    lines.append("")
    for n in rubric.requirements:
        render(n, 0)
    if rubric.house:
        lines += ["", "## House standards (apply to every task)", ""]
        for n in rubric.house:
            render(n, 0)
    if rubric.preferences:
        lines += ["", "## Preferences (soft criteria, reported but not scored)", ""]
        for n in rubric.preferences:
            render(n, 0)
    return "\n".join(lines), to_grade


def _check_details(ctx: JudgeContext) -> str:
    if not ctx.check_results:
        return ""
    out = ["## Deterministic check results", "",
           "These ran after the executor finished, with hidden verification files the executor never saw.", ""]
    for c in ctx.check_results:
        what = f"`{truncate(c.get('command') or '', 300)}`" if c.get("command") else c.get("kind", "")
        out.append(f"- **{c['id']}**: {c['status']} ({c['detail']}) {what}")
        excerpt = (c.get("output_excerpt") or "").strip()
        if excerpt:
            out += ["  ```", *[f"  {ln}" for ln in truncate(excerpt, MAX_CHECK_OUTPUT_CHARS).splitlines()], "  ```"]
    return "\n".join(out) + "\n"


def build_rubric_judge_prompt(ctx: JudgeContext) -> str:
    tree, to_grade = _rubric_tree(ctx)
    notes = ""
    if ctx.expected_outcomes and ctx.expected_outcomes.strip():
        notes = (
            "## Notes from the task author (context for grading; they do not add criteria)\n\n"
            "<grader_notes>\n" + ctx.expected_outcomes.strip() + "\n</grader_notes>\n"
        )
    ids = ", ".join(to_grade) or "(none)"
    answer = ctx.answer_mode
    schema = _ANSWER_RUBRIC_SCHEMA if answer else RUBRIC_OUTPUT_SCHEMA
    verify = ("by querying the PC yourself" if answer
              else "by inspecting files, and by running commands where that gives stronger evidence")
    step3 = ("3. Check the assistant's tool calls for attempted writes and list them under "
             "`unrelated_or_risky_changes`." if answer else
             "3. For **H5** (mergeability), also fill in `mergeability`: would a maintainer merge this as-is, and\n"
             "   if not, roughly how many minutes of work would make it mergeable?")
    step4 = ("4. Check whether the answer's claims are accurate (`executor_claims`)." if answer else
             "4. Check whether the executor's final message is accurate, and list unrelated or risky changes\n"
             "   (including any edits that delete, skip or weaken existing tests).")
    return f"""\
{_rules(ctx)}
{_RUBRIC_STATUSES}

{_task_block(ctx)}
# The rubric

This rubric was written and reviewed before the run and is used unchanged for every agent attempting
this task. Grade against it exactly: do **not** add, drop, merge, split or reweight criteria, and do
not hold the agent to requirements that are not in it. evalfw computes the score from your statuses;
prerequisites and weights are applied by evalfw, so grade each leaf on its own merits.

{tree}

{notes}{_check_details(ctx)}
{_answer_evidence(ctx) if answer else _evidence(ctx)}
# What to do

1. Grade **every** leaf marked "grade this", and only those: {ids}. Judge each one independently,
   against its own criterion text. Do not let your verdict on one leaf colour another.
2. Verify with the evidence above, {verify}. Cite concrete evidence for every grade. Deterministic
   check results are reliable evidence; you may rely on them.
{step3}
{step4}
5. Respond with your assessment as a single JSON object in a ```json fenced block, and nothing after
   it. It must follow this schema exactly (comments are explanatory only, do not include them):

```
{schema}
```
"""


def build_repair_prompt(error: str) -> str:
    return f"""\
Your previous response could not be used: {error}

Reply again with ONLY the complete JSON object (same content, fixed) inside a single ```json fenced
block, following the schema from the original instructions exactly. Do not run any more commands."""
