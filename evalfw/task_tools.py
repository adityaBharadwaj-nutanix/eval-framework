"""`evalfw task validate` and `evalfw task draft`.

validate: checks a task directory before it is used for comparisons.
  1. The rubric parses (schema, ids, prerequisites, house standards).
  2. Lint: leaves that could be deterministic but are judge-graded, missing reference, draft flag.
  3. If the rubric has checks: run them on the untouched workspace (baseline) and with
     ``reference.patch`` applied. A sound check passes on the reference, and on the baseline
     fails ("baseline": "fail", it proves the task, like SWE-bench's FAIL_TO_PASS) or passes
     ("baseline": "pass", it guards existing behaviour, like PASS_TO_PASS).
  No model is called. For judge anchors, run the replay harness (printed at the end).

draft: asks an LLM agent (read-only, in a throwaway clone of the workspace) to draft a
  rubric from the prompt, optional author notes and optional reference patch. The result is
  marked ``"draft": true`` and `evalfw run` refuses it until a human has reviewed it.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any, Callable

from evalfw import checks as checksmod
from evalfw import workspace as wsmod
from evalfw.harness.base import Harness, HarnessError, ModelSpec, SessionConfig
from evalfw.judge.schema import JudgeOutputError, extract_json
from evalfw.rubric import HOUSE_STANDARDS, NODE_TYPES, expected_baseline, parse_rubric
from evalfw.task import EXPECTED, PROMPT, REFERENCE, REVIEW, RUBRIC, TASK_JSON, Task, load_task
from evalfw.util import log, slugify, truncate, write_json, write_text

# ---------------------------------------------------------------------------
# validate


def lint(task: Task) -> list[str]:
    warnings: list[str] = []
    r = task.rubric
    if r.draft:
        warnings.append('rubric is marked "draft": true; review it and remove the flag before using it for runs')
    if (task.dir / REVIEW).is_file():
        warnings.append(f"{REVIEW} is still there: work through it, then delete it")
    if task.meta:
        base = task.meta["source"]["base"]
        if len(base) < 40:
            warnings.append(f"{TASK_JSON}: base {base} is abbreviated; use the full commit id so it stays unambiguous")
    if r.kind == "answer":
        if task.reference_patch is not None:
            warnings.append(f"{REFERENCE} is ignored for answer rubrics (the agent answers; it does not change code)")
    elif task.reference_patch is None:
        warnings.append(f"no {REFERENCE}: the rubric cannot be checked against a known-good solution")
    for leaf in r.leaves(include_preferences=False):
        if leaf.group == "requirements" and leaf.graded_by == "judge" and leaf.type in ("executes", "behaves"):
            warnings.append(f"{leaf.id} [{leaf.type}] is judge-graded; consider a deterministic check (a hidden test in verify/)")
        warnings += [f"{leaf.id}: {w}" for w in _verify_refs_missing(leaf.check or {}, task.verify_dir)]
        runner = (leaf.check or {}).get("runner")
        if runner == "environment" and not (task.environment and task.environment.test_runner):
            warnings.append(f"{leaf.id}: check uses the environment's test runner, but the task's environment profile "
                            "has none (task.json \"environment\")")
    if not r.check_leaves():
        warnings.append("no deterministic checks: every leaf depends on the judge")
    return warnings


def _verify_refs_missing(check: dict[str, Any], verify_dir: Path | None) -> list[str]:
    """Problems with the verify/ files a check refers to."""
    files = [*(check.get("copy") or {}), *([check["stdout_file"]] if "stdout_file" in check else []),
             *([check["runner"]] if check.get("runner") not in (None, "environment") else [])]
    commands = [check.get(k) for k in ("cmd", "run", "tests", "precondition")]
    uses_var = any("$EVALFW_VERIFY_DIR" in c or "${EVALFW_VERIFY_DIR}" in c
                   for v in commands if v for c in ([v] if isinstance(v, str) else v))
    if verify_dir is None:
        return ["check uses files from verify/ but the task has no verify/ directory"] if files or uses_var else []
    return [f"check refers to verify/{f}, which does not exist" for f in files if not (verify_dir / f).is_file()]


def _run_all(task: Task, ws: wsmod.Workspace, name_status: list, log_dir: Path, verify: Path | None) -> dict[str, Any]:
    env = checksmod.check_env(verify_dir=verify, workspace=ws.agent_cwd, worktree=ws.path, baseline=ws.baseline,
                              extra=task.environment.check_env() if task.environment else None)
    results = checksmod.run_checks(
        task.rubric.check_leaves(), cwd=ws.agent_cwd, env=env, name_status=name_status, subdir=ws.source_subdir,
        log_dir=log_dir,
    )
    return {r.id: r for r in results}


def validate(task: Task, workspace: Path | None, out_dir: Path, *, carry_uncommitted: bool = True) -> tuple[bool, str]:
    """Return (ok, markdown report)."""
    r = task.rubric
    ok = True
    L = [f"# Task validation: {task.name}", "", f"Rubric `{r.title}` (hash `{r.hash}`) parsed OK.", ""]
    if task.pin is not None:
        L += [f"Pinned to base `{task.pin.base[:12]}`" + (f", workdir `{task.pin.workdir}`" if task.pin.workdir else "")
              + (" + setup.patch" if task.setup_patch else "")
              + (f", environment `{task.environment.name}`" if task.environment else "") + f" ({TASK_JSON}).", ""]
    leaves = r.leaves(include_preferences=False)
    L += [
        f"- Requirement leaves: {sum(1 for n in leaves if n.group == 'requirements')}"
        f" ({sum(1 for n in leaves if n.group == 'requirements' and n.check)} by check)",
        f"- House standards: {len(r.house)} (share {r.house_share:.0%})",
        f"- Preferences: {len(r.preferences)}",
        f"- Gates: {', '.join(n.id for n in r.nodes() if n.gate) or 'none'}",
        "",
    ]
    warnings = lint(task)
    if warnings:
        L += ["## Warnings", "", *[f"- {w}" for w in warnings], ""]

    checks = r.check_leaves()
    if checks and r.kind == "answer":
        L += ["Checks were not dry-run: this is an answer rubric, and its checks grade the agent's answer "
              "($EVALFW_FINAL_MESSAGE), which only exists during a run.", ""]
    elif checks and workspace is None:
        L += ["Checks were not run (no workspace).", ""]
    elif checks:
        out_dir.mkdir(parents=True, exist_ok=True)
        verify = None
        if task.verify_dir is not None:
            verify = out_dir / "verify"
            shutil.copytree(task.verify_dir, verify)
        base_ws = wsmod.prepare(workspace, out_dir / "baseline-ws", carry_uncommitted=carry_uncommitted, pin=task.pin)
        try:
            log("validate: running checks on the untouched workspace")
            base = _run_all(task, base_ws, [], out_dir / "logs-baseline", verify)
        finally:
            wsmod.cleanup(base_ws)
        ref: dict[str, Any] = {}
        ref_error = None
        if task.reference_patch is not None:
            ref_ws = wsmod.prepare(workspace, out_dir / "reference-ws", carry_uncommitted=carry_uncommitted,
                                   pin=task.pin)
            try:
                wsmod.apply_patch(ref_ws.agent_cwd, task.reference_patch)
                changes = wsmod.capture_changes(ref_ws, out_dir / "reference-evidence")
                log("validate: running checks with the reference patch applied")
                ref = _run_all(task, ref_ws, changes.name_status, out_dir / "logs-reference", verify)
            except wsmod.WorkspaceError as e:
                ref_error = str(e)
            finally:
                wsmod.cleanup(ref_ws)
        L += ["## Checks", "", "| Leaf | Expected on baseline | Baseline | Reference | Verdict |", "|---|---|---|---|---|"]
        for node in checks:
            want = expected_baseline(node)
            b = base[node.id]
            b_ok = (b.status == "met") == (want == "pass") and b.status != "unverifiable"
            if ref_error:
                rtxt, r_ok = "patch failed", False
            elif ref:
                rres = ref[node.id]
                rtxt, r_ok = f"{rres.status} ({rres.detail})", rres.status == "met"
            else:
                rtxt, r_ok = "no reference", True
            problems = []
            if b.status == "unverifiable" or (ref and ref[node.id].status == "unverifiable"):
                problems.append("environment problem: command not found")
            elif not b_ok:
                problems.append("passes without any change, so it does not test the task" if want == "fail"
                                else "fails on the untouched workspace")
            if not r_ok and not ref_error:
                problems.append("fails on the reference solution (broken check, reference or environment)")
            verdict = "OK" if not problems and not ref_error else "**" + "; ".join(problems or ["reference patch did not apply"]) + "**"
            ok = ok and verdict == "OK"
            L.append(f"| {node.id} | {want} | {b.status} ({b.detail}) | {rtxt} | {verdict} |")
        L.append("")
        if ref_error:
            L += [f"> Reference patch did not apply: {ref_error}", ""]
        L += [f"Check logs: `{out_dir}`", ""]

    if r.kind == "answer":
        L += ["## Next", "", f"evalfw run --task {task.dir} --harness niva-agent -m default --pc-host <PC>", ""]
        return ok, "\n".join(L)
    L += [
        "## Next: calibrate the judge",
        "",
        "A sound rubric and judge should score the empty patch near 0 and the reference near 100:",
        "",
        "```",
        f"evalfw run --task {task.dir} --harness replay --model noop",
        *( [f"evalfw run --task {task.dir} --harness replay --model reference"] if task.reference_patch else [] ),
        "```",
        "",
    ]
    return ok, "\n".join(L)


# ---------------------------------------------------------------------------
# draft

_DRAFT_SCHEMA = """\
{
  "rubric": {
    "schema": "evalfw.rubric/1",
    "title": "<short task title>",
    "requirements": [
      {"id": "R1", "criterion": "<one atomic, checkable requirement>", "weight": 1-5,
       "type": "implemented" | "executes" | "behaves" | "quality" | "process" | "other",
       "prereqs": ["<ids this depends on>"],            // optional
       "gate": true,                                     // optional: must-have; failing it fails the run
       "check": <one check, see below>,                  // optional
       "notes": "<what the grader should look at>",       // optional
       "children": [ ... ]}                              // optional sub-requirements (then no check)
    ],
    "preferences": [{"id": "P1", "criterion": "<soft, nice-to-have>"}]
  },
  "prompt_issues": ["<anything a grader would check that the task prompt does not state, ambiguities, missing details>"],
  "verify_files_to_write": [{"leaf": "R2", "file": "verify/test_x.py", "what": "<what the hidden test should assert>"}],
  "questions_for_author": ["..."]
}

A check is one of these (each may add "baseline": "fail" | "pass" and "timeout_s"):
  {"run": "<command>" | ["<command>", ...],              // run commands and compare what they do
   "exit": 0 | <code> | "nonzero",                       //   default 0
   "stdin": "<text>",
   "stdout": "<exact output>" | "stdout_file": "<file in verify/ holding the exact output>",
   "stdout_contains": "<text>" | [...], "stdout_not_contains": ..., "stderr_contains": ..., "stderr_not_contains": ...,
   "precondition": "<command that must exit 0 first>"}
  {"tests": "<selector>" | [...] | "*",                  // tests pass with the project's framework
   "framework": "auto" | "pytest" | "unittest" | "maven" | "gradle" | "go",
   "args": "<extra arguments for the test command, e.g. -pl core,web for one Maven module>",
   "copy": {"<file in verify/>": "<where it goes in the workspace>"}}   // hidden tests placed into the repo
  {"unchanged": ["<glob>", ...]}                         // pre-existing matching files were not modified
  {"cmd": "<bash command, exit 0 = met>"}                // anything else
"run", "tests" and "cmd" also take "cwd": "<directory in the workspace to run in>"."""


def _draft_prompt(prompt: str, notes: str | None, reference: str | None, workspace: Path) -> str:
    house = "\n".join(f"- {h['id']}: {h['criterion']}" for h in HOUSE_STANDARDS)
    blocks = [f"<task_prompt>\n{prompt.strip()}\n</task_prompt>"]
    if notes:
        blocks.append(f"<author_notes>\n{notes.strip()}\n</author_notes>")
    if reference:
        blocks.append(f"<reference_solution_patch>\n{truncate(reference, 60_000)}\n</reference_solution_patch>")
    return f"""\
You are helping write a grading rubric for an AI coding-agent evaluation. The rubric will be reviewed
by a human, frozen, and then used unchanged to grade every agent that attempts the task, so that
scores are comparable. You are in a read-only copy of the repository the task runs in: `{workspace}`.
Look around (layout, build and test commands, conventions) so the rubric fits this repository. Do NOT
modify anything.

{chr(10).join(blocks)}

# How to write the rubric

- Leaves are atomic and pass/fail in spirit: two expert reviewers should independently agree whether
  each is met. Split compound requirements into separate leaves or into children of one parent.
- Every requirement must trace back to something the task prompt asks for. If the author notes or the
  reference solution imply a requirement the prompt does not state, do NOT add it as a requirement;
  list it under `prompt_issues` so the author can add it to the prompt or drop it.
- Weights (1-5) are relative to siblings. Core functionality gets the highest weight.
- Use `prereqs` when a requirement cannot be met without another (e.g. behaviour requires the file to
  exist). Constraint-style requirements ("does not add dependencies", "does not change the API") are
  satisfied vacuously by an empty change, so give them a prereq on the core deliverable. Use
  `gate: true` only for must-haves such as "the project still builds".
- Use `type`: implemented (code inspection), executes (it builds/runs), behaves (observable behaviour
  is correct), quality, process, other. Allowed types: {", ".join(NODE_TYPES)}.
- Prefer deterministic checks for `executes` and `behaves` leaves, run in the workspace directory after
  the agent finishes. Prefer the built-in kinds, which need no script: `run` for a command's exit code
  and output, `tests` for test cases (existing ones, or hidden tests in verify/ placed with `copy`),
  `unchanged` to protect files. Use `cmd` only when these cannot express the check. Where a hidden file
  is needed (a test, an expected-output file, a script), reference it (`copy`, `stdout_file`, or
  `"$EVALFW_VERIFY_DIR/<file>"` in a command) and describe it under `verify_files_to_write` (the author
  writes it).
  `baseline: "fail"` means the check must fail before the change (it proves the task);
  `baseline: "pass"` means it must already pass (it guards existing behaviour).
- Error-path checks ("invalid input exits non-zero with a message") pass vacuously when the program
  does not exist at all, because running a missing file also fails with a message. Give such a `run`
  check a `precondition` that a valid invocation works, e.g. `"precondition": "python3 prog.py 3"`.
- Do NOT include these house standards; evalfw adds them to every task automatically:
{house}
  Do not use ids H1..H5.
- Put soft, nice-to-have criteria under `preferences` (graded, not scored).
- Typically 3-10 requirement leaves.

# Output

Respond with a single JSON object in a ```json fenced block, and nothing after it, following this
schema (comments are explanatory only, do not include them):

```
{_DRAFT_SCHEMA}
```
"""


def ask_json(session: Any, text: str, timeout_s: float, accept: Callable[[dict[str, Any]], Any], *,
             what: str = "answer", attempts: int = 3) -> tuple[Any, str | None]:
    """Send ``text``; parse the JSON object in the reply and return ``(accept(obj), None)``.

    ``accept`` raises ValueError (e.g. RubricError) when the object cannot be used; the agent is
    then shown the error and asked again, up to ``attempts`` replies. Returns ``(None, error)`` if
    no reply was accepted."""
    turn = session.send(text, timeout_s)
    error = None
    for attempt in range(attempts):
        try:
            return accept(extract_json(turn.final_text)), None
        except (JudgeOutputError, ValueError) as e:
            error = str(e)
        if attempt == attempts - 1 or (not turn.ok and not turn.final_text):
            break
        log(f"draft {what} invalid ({truncate(error, 300)}); asking for a fix", tag="draft")
        turn = session.send(
            f"Your {what} could not be used:\n{error}\n\nReply again with ONLY the complete, fixed JSON object "
            "in a single ```json fenced block. Do not run any more commands.", min(300, timeout_s))
    if error is None and not turn.ok:
        error = turn.error or turn.status
    return None, error


def draft(
    harness: Harness,
    model: ModelSpec,
    *,
    prompt_path: Path,
    expected_path: Path | None,
    reference_path: Path | None,
    workspace: Path,
    out_dir: Path,
    timeout_s: float,
    carry_uncommitted: bool = True,
) -> tuple[Path, list[str]]:
    """Create a task directory with a draft rubric. Returns (task dir, notes lines)."""
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"{out_dir} already exists and is not empty")
    prompt = prompt_path.read_text(encoding="utf-8")
    notes = expected_path.read_text(encoding="utf-8") if expected_path else None
    reference = reference_path.read_text(encoding="utf-8") if reference_path else None

    work = out_dir.parent / f".{out_dir.name}-draft-{time.strftime('%Y%m%d-%H%M%S')}"
    ws = wsmod.prepare(workspace, work / "ws", carry_uncommitted=carry_uncommitted)
    try:
        text = _draft_prompt(prompt, notes, reference, ws.agent_cwd)
        cfg = SessionConfig(role="rubric-drafter", cwd=ws.agent_cwd, model=model,
                            transcript_path=work / "transcript.jsonl", read_only=True)

        def accept(obj: dict[str, Any]) -> tuple[dict[str, Any], Any]:
            rubric_raw = obj.get("rubric")
            rubric_raw = dict(rubric_raw) if isinstance(rubric_raw, dict) else rubric_raw
            if isinstance(rubric_raw, dict):
                rubric_raw["draft"] = True
            parse_rubric(rubric_raw)
            return obj, rubric_raw

        with harness.open_session(cfg) as session:
            result, error = ask_json(session, text, timeout_s, accept, what="rubric")
    except HarnessError as e:
        raise ValueError(f"could not start the drafting agent: {e}") from None
    finally:
        wsmod.cleanup(ws)
    if result is None:
        raise ValueError(f"the drafting agent did not produce a valid rubric: {error} (transcript: {work})")

    obj, rubric_raw = result
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(prompt_path, out_dir / PROMPT)
    if expected_path:
        shutil.copy2(expected_path, out_dir / EXPECTED)
    if reference_path:
        shutil.copy2(reference_path, out_dir / REFERENCE)
    write_json(out_dir / RUBRIC, rubric_raw)
    lines = ["# Draft rubric notes", "", f"Drafted by `{model.label()}`. Review `rubric.json`, then remove `\"draft\": true`.", ""]
    for key, title in (("prompt_issues", "Issues with the task prompt"), ("questions_for_author", "Questions for the author")):
        items = [str(i) for i in obj.get(key) or []]
        if items:
            lines += [f"## {title}", "", *[f"- {i}" for i in items], ""]
    vfiles = [v for v in obj.get("verify_files_to_write") or [] if isinstance(v, dict)]
    if vfiles:
        lines += ["## Hidden verification files to write", ""]
        lines += [f"- `{v.get('file', '?')}` for {v.get('leaf', '?')}: {v.get('what', '')}" for v in vfiles]
        lines += [""]
    write_text(out_dir / "DRAFT_NOTES.md", "\n".join(lines))
    shutil.rmtree(work, ignore_errors=True)
    return out_dir, lines


def default_validate_dir(task: Task) -> Path:
    return Path("~/.evalfw/validate").expanduser() / f"{time.strftime('%Y%m%d-%H%M%S')}-{slugify(task.name)}"


__all__ = ["validate", "draft", "lint", "default_validate_dir", "ask_json"]
