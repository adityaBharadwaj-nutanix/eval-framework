"""`evalfw task audit`: are a task's checks neither too lenient nor too strict? (after UTBoost)

A check that passes a wrong fix inflates scores; one that fails a correct fix written differently
punishes agents for not copying the reference. The audit tests the checks against generated
variants of the fix:

- **wrong** variants: plausible partial or incorrect fixes (handles one case of four, fixes the
  symptom in one caller). At least one check must reject each; a wrong variant that passes every
  check is a **gap**.
- **correct** variants: complete fixes written differently (other names, another structure). Every
  check must accept each; a check that fails one is **too strict**.

Generation calls an LLM (the drafting model): it first plans the variants, read-only, from the
prompt, the reference and the judge's notes (never the hidden tests or the rubric), then writes each
one in its own clone of the base, in the executor's sandbox when bwrap is available, so it cannot
read the task directory. The variants are saved in ``<task>/audit/variants/`` with
``variants.json``, so later audits (after editing the checks) rerun them without an LLM. Results go
to ``<task>/audit/report.md`` and, while it exists, the ``Audit`` section of ``REVIEW.md``.
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evalfw import sandbox as sbmod
from evalfw import workspace as wsmod
from evalfw.checks import CheckResult
from evalfw.task import REVIEW, Task
from evalfw.util import log, slugify, truncate, write_json, write_text

AUDIT_DIR = "audit"
VARIANTS_JSON = "variants.json"
DEFAULT_WRONG = 3
DEFAULT_CORRECT = 2
WORK_ROOT = Path("~/.evalfw/audit")


class AuditError(ValueError):
    pass


@dataclass
class Variant:
    name: str
    kind: str  # wrong | correct
    description: str
    patch: Path

    def to_dict(self, root: Path) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "description": self.description,
                "patch": str(self.patch.relative_to(root))}


@dataclass
class AuditResult:
    ok: bool
    findings: list[str]
    report: str
    summary: list[str] = field(default_factory=list)


# --- saved variants ---------------------------------------------------------------------------------------


def load_variants(task: Task) -> list[Variant]:
    root = task.dir / AUDIT_DIR
    f = root / VARIANTS_JSON
    if not f.is_file():
        return []
    try:
        raw = json.loads(f.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise AuditError(f"{f}: invalid JSON: {e}") from None
    out = []
    for v in raw.get("variants", []):
        patch = root / v["patch"]
        if v.get("kind") not in ("wrong", "correct") or not patch.is_file():
            raise AuditError(f"{f}: variant {v.get('name')!r} needs kind wrong|correct and an existing patch")
        out.append(Variant(v["name"], v["kind"], v.get("description", ""), patch))
    return out


def save_variants(task: Task, variants: list[Variant], model: str) -> None:
    root = task.dir / AUDIT_DIR
    write_json(root / VARIANTS_JSON, {"generated_by": model, "generated_at": time.strftime("%Y-%m-%d %H:%M"),
                                      "variants": [v.to_dict(root) for v in variants]})


# --- generation ---------------------------------------------------------------------------------------------


def _plan_request(prompt: str, reference: str, notes: str | None, n_wrong: int, n_correct: int) -> str:
    blocks = [f"<task_prompt>\n{prompt.strip()}\n</task_prompt>",
              f"<reference_fix>\n{truncate(reference, 60_000)}\n</reference_fix>"]
    if notes:
        blocks.append(f"<judge_notes>\n{notes.strip()}\n</judge_notes>")
    return f"""\
You are auditing the hidden tests of a task used to evaluate AI coding agents. Agents get the task
prompt below and change the repository; hidden tests then decide whether the change is correct. To
check that the tests are neither too lenient nor too strict, plan variants of the fix:

- {n_wrong} WRONG variants: plausible fixes a developer could submit that do not meet the prompt. Prefer
  partial fixes (one case of several, one caller of several, the symptom but not the cause) and
  common mistakes over broken code. Each must still be valid code that runs.
- {n_correct} CORRECT variants: complete, correct fixes written differently from the reference: other
  internal names, another structure or another place for the logic. They must keep any interface the
  prompt requires (names it states, public APIs, flags), and every behavioural effect of the reference,
  including small incidental ones that are easy to miss (a removed conversion or call, a changed
  default, an error now logged instead of swallowed). Read the reference line by line and list those
  effects in each correct variant's description. Only the organisation and naming of the code may
  differ.

You are in a read-only copy of the repository before the fix. Look around if it helps; do NOT modify
anything.

{chr(10).join(blocks)}

Respond with a single JSON object in a ```json fenced block, and nothing after it:

```
{{"wrong": [{{"name": "<short-kebab-name>", "description": "<exactly what this variant does and leaves out>",
            "why_wrong": "<which requirement it misses>"}}],
  "correct": [{{"name": "<short-kebab-name>", "description": "<how this fix works>",
              "how_it_differs": "<what is different from the reference>"}}]}}
```
"""


def _write_request(kind: str, item: dict[str, Any], prompt: str, reference: str) -> str:
    if kind == "wrong":
        return f"""\
The working copy contains a correct fix for the task below (it is already applied). For an audit of the
task's hidden tests, turn it into this plausible but WRONG variant, the kind of partial fix a developer
might submit:

{item.get('description', '')}
(Why it is wrong: {item.get('why_wrong', '')})

Change only the code needed for that. The code must still be valid and run. Do not add, edit or delete
tests. Do not look outside this working copy. When you are done, reply with one sentence saying what you
changed.

<task_prompt>
{prompt.strip()}
</task_prompt>
"""
    return f"""\
For an audit of a task's hidden tests, implement the task below in this working copy, correctly and
completely, but written differently from the reference fix shown after it:

{item.get('description', '')}
(How it differs from the reference: {item.get('how_it_differs', '')})

Keep any interface the task prompt requires, and every behavioural effect of the reference, including
small incidental ones (a removed conversion or call, a changed default): only the organisation and naming
of the code may differ. Do not add, edit or delete tests. Do not look outside this working copy. When you
are done, reply with one sentence saying what you changed.

<task_prompt>
{prompt.strip()}
</task_prompt>

<reference_fix>
{truncate(reference, 60_000)}
</reference_fix>
"""


def _sandbox(task: Task, ws: wsmod.Workspace, bwrap: str) -> sbmod.Sandbox:
    """The executor's view, so a variant writer cannot read the hidden tests or the rubric."""
    home = Path.home()
    env = task.environment
    hide = [task.dir, ws.source_root, Path("~/.evalfw").expanduser()]
    rw = [ws.path, *(Path(p).expanduser() for p in sbmod.DEFAULT_RW), *sbmod.paths_from_env(sbmod.RW_ENV),
          *(env.sandbox_rw if env else [])]
    ro = [*(Path(p).expanduser() for p in sbmod.DEFAULT_RO), *sbmod.path_tool_roots(home),
          *sbmod.paths_from_env(sbmod.RO_ENV), *(env.sandbox_ro if env else [])]
    return sbmod.Sandbox.build(scratch=ws.path.parent / "sandbox", rw=rw, ro=ro, hide=hide, home=home, bwrap=bwrap,
                               env=[*sbmod.env_from_env(), *(env.sandbox_env if env else [])])


def generate_variants(task: Task, repo: Path, harness: Any, model: Any, *, n_wrong: int = DEFAULT_WRONG,
                      n_correct: int = DEFAULT_CORRECT, timeout_s: float = 900, work: Path) -> list[Variant]:
    from evalfw.harness.base import SessionConfig
    from evalfw.task_tools import ask_json

    prompt = task.prompt_path.read_text(encoding="utf-8")
    reference = task.reference_patch.read_text(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    notes = task.expected_path.read_text(encoding="utf-8") if task.expected_path else None

    # 1. plan (read-only)
    ws = wsmod.prepare(repo, work / "plan-ws", pin=task.pin, history_depth=1)
    try:
        cfg = SessionConfig(role="audit-planner", cwd=ws.agent_cwd, model=model,
                            transcript_path=work / "plan-transcript.jsonl", read_only=True)

        def accept(obj: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
            out = {}
            for kind in ("wrong", "correct"):
                items = obj.get(kind)
                if not isinstance(items, list) or not all(isinstance(i, dict) and i.get("name") and i.get("description")
                                                          for i in items):
                    raise ValueError(f"'{kind}' must be a list of objects with 'name' and 'description'")
                out[kind] = items
            return out

        log(f"audit: planning {n_wrong} wrong and {n_correct} correct variants with {model.label()}", tag="audit")
        with harness.open_session(cfg) as session:
            plan, err = ask_json(session, _plan_request(prompt, reference, notes, n_wrong, n_correct), timeout_s,
                                 accept, what="variant plan")
    finally:
        wsmod.cleanup(ws)
    if plan is None:
        raise AuditError(f"the planning agent did not produce a plan: {err}")

    # 2. write each variant in its own clone (sandboxed when bwrap is available)
    bwrap = None
    try:
        bwrap = sbmod.check_available()
    except sbmod.SandboxError as e:
        log(f"audit: no sandbox for the variant writers ({e}); they could read the task directory", tag="warning",
            force=True)
    staging = work / "variants"  # replaces the task's saved variants only once generation succeeded
    variants: list[Variant] = []
    used: set[str] = set()
    for kind in ("wrong", "correct"):
        for item in plan[kind][: n_wrong if kind == "wrong" else n_correct]:
            name = slugify(str(item["name"])) or kind
            while name in used:
                name += "-2"
            used.add(name)
            wt_root = wsmod.worktree_root()
            dest = wsmod.new_worktree_dest(repo, wt_root)
            vws = wsmod.prepare(repo, dest, pin=task.pin, history_depth=1)
            try:
                if kind == "wrong":
                    wsmod.apply_patch(vws.agent_cwd, task.reference_patch)  # type: ignore[arg-type]
                cfg = SessionConfig(role="audit-variant", cwd=vws.agent_cwd, model=model,
                                    transcript_path=work / f"{kind}-{name}.jsonl",
                                    sandbox=_sandbox(task, vws, bwrap) if bwrap else None)
                log(f"audit: writing {kind} variant {name!r}", tag="audit")
                with harness.open_session(cfg) as session:
                    turn = session.send(_write_request(kind, item, prompt, reference), timeout_s)
                changes = wsmod.capture_changes(vws, work / f"{kind}-{name}")
                if changes.empty or not turn.ok:
                    log(f"audit: variant {name!r} produced no change ({turn.status}); skipped", tag="warning", force=True)
                    continue
                staging.mkdir(parents=True, exist_ok=True)
                patch = staging / f"{kind}-{name}.patch"
                shutil.copy2(changes.patch_path, patch)
                desc = str(item["description"]) + (f" Why it is wrong: {item['why_wrong']}" if item.get("why_wrong")
                                                   else f" How it differs: {item.get('how_it_differs', '')}")
                variants.append(Variant(name, kind, desc.strip(), patch))
            finally:
                wsmod.cleanup(vws)
                wsmod.remove_worktree_parent(dest, wt_root)
    if not variants:
        raise AuditError("no variant could be generated")
    root = task.dir / AUDIT_DIR / "variants"
    shutil.rmtree(root, ignore_errors=True)
    shutil.copytree(staging, root)
    variants = [Variant(v.name, v.kind, v.description, root / v.patch.name) for v in variants]
    save_variants(task, variants, model.label())
    return variants


# --- running the checks on the variants -------------------------------------------------------------------


def run_variants(task: Task, repo: Path, variants: list[Variant], work: Path) -> dict[str, dict[str, CheckResult]]:
    """{variant name: {leaf id: result}}, plus the reference as "reference"."""
    from evalfw.task_tools import _run_all

    verify = None
    if task.verify_dir is not None:
        verify = work / "verify"
        if not verify.exists():
            shutil.copytree(task.verify_dir, verify)
    results: dict[str, dict[str, CheckResult]] = {}
    todo = [("reference", task.reference_patch)] + [(v.name, v.patch) for v in variants]
    for name, patch in todo:
        ws = wsmod.prepare(repo, work / f"ws-{name}", pin=task.pin, history_depth=1)
        try:
            try:
                wsmod.apply_patch(ws.agent_cwd, patch)  # type: ignore[arg-type]
            except wsmod.WorkspaceError as e:
                log(f"audit: {name}: {e}", tag="warning", force=True)
                results[name] = {}
                continue
            changes = wsmod.capture_changes(ws, work / f"evidence-{name}")
            log(f"audit: running the checks on {name}", tag="audit")
            results[name] = _run_all(task, ws, changes.name_status, work / f"logs-{name}", verify)
        finally:
            wsmod.cleanup(ws)
    return results


def _mark(r: CheckResult | None) -> str:
    if r is None:
        return "n/a"
    return {"met": "pass", "not_met": "**fail**", "unverifiable": "unverifiable"}.get(r.status, r.status)


def judge_results(task: Task, variants: list[Variant],
                  results: dict[str, dict[str, CheckResult]]) -> tuple[list[str], str]:
    """(findings, markdown report)."""
    leaves = [n.id for n in task.rubric.check_leaves()]
    findings: list[str] = []
    rows = []
    for name, kind, desc in [("reference", "reference", "the task's reference.patch")] + \
            [(v.name, v.kind, v.description) for v in variants]:
        res = results.get(name, {})
        if not res:
            verdict = "**patch did not apply**"
            findings.append(f"{name}: the variant's patch does not apply")
        else:
            failed = [i for i in leaves if res[i].status == "not_met"]
            unver = [i for i in leaves if res[i].status == "unverifiable"]
            if kind == "wrong":
                verdict = f"rejected by {', '.join(failed)}" if failed else "**GAP: passes every check**"
                if not failed:
                    findings.append(f"gap: wrong variant {name!r} passes every check ({truncate(desc, 160)})")
            elif kind == "reference":
                verdict = "accepted" if not failed else f"**{', '.join(failed)} fail(s) the reference**"
                findings += [f"broken: {i} fails the reference" for i in failed]
            else:
                verdict = "accepted" if not failed else f"**{', '.join(failed)} fail(s) it: too strict, or not correct**"
                for i in failed:
                    findings.append(f"too strict?: {i} fails the correct variant {name!r}. Either the check depends "
                                    f"on how the reference is written, or the variant is not correct: see why below")
            if unver:
                verdict += f" ({', '.join(unver)} unverifiable)"
                findings.append(f"{name}: {', '.join(unver)} could not run (environment problem)")
        rows.append(f"| {name} | {kind} | " + " | ".join(_mark(res.get(i)) for i in leaves) + f" | {verdict} |")
    L = ["Every wrong variant must fail at least one check; the reference and every correct variant must pass all "
         "of them.", "",
         "| Variant | Kind | " + " | ".join(leaves) + " | Verdict |",
         "|---|---|" + "---|" * len(leaves) + "---|", *rows, ""]
    failures = [(name, i, results[name][i]) for name in results for i in leaves
                 if results[name].get(i) is not None and results[name][i].status == "not_met"
                 and name not in [v.name for v in variants if v.kind == "wrong"]]
    if failures:
        L += ["Why checks failed the reference or a correct variant (read these before changing a check: the "
              "variant may be the one at fault):", ""]
        for name, i, r in failures:
            tail = "\n".join(line for line in r.output_excerpt.splitlines() if line.strip())[-600:]
            L += [f"- `{name}` / {i}: {r.detail} (log `{r.log_path}`)", "", "  ```",
                  *[f"  {line}" for line in tail.splitlines()[-8:]], "  ```", ""]
    L += ["Variants:", ""]
    L += [f"- `{v.name}` ({v.kind}): {truncate(v.description, 400)} (`{v.patch.relative_to(task.dir)}`)" for v in variants]
    L.append("")
    L += (["**Findings:**", "", *[f"- {f}" for f in findings]] if findings else ["**No findings.**"]) + [""]
    return findings, "\n".join(L)


def audit_task(task: Task, repo: Path, *, harness: Any = None, model: Any = None, regenerate: bool = False,
               n_wrong: int = DEFAULT_WRONG, n_correct: int = DEFAULT_CORRECT, timeout_s: float = 900) -> AuditResult:
    from evalfw.mine import replace_section

    if task.rubric.kind == "answer":
        raise AuditError("audits apply to code tasks, not answer rubrics")
    if task.reference_patch is None:
        raise AuditError("the task has no reference.patch to build variants from")
    if not task.rubric.check_leaves():
        raise AuditError("the rubric has no checks to audit")
    work = WORK_ROOT.expanduser() / f"{time.strftime('%Y%m%d-%H%M%S')}-{slugify(task.name)}"
    work.mkdir(parents=True)
    variants = [] if regenerate else load_variants(task)
    if variants:
        log(f"audit: rerunning {len(variants)} saved variant(s) from {task.dir / AUDIT_DIR}", tag="audit")
    else:
        if harness is None:
            raise AuditError("no saved variants, and generating them needs an LLM")
        variants = generate_variants(task, repo, harness, model, n_wrong=n_wrong, n_correct=n_correct,
                                     timeout_s=timeout_s, work=work)
    results = run_variants(task, repo, variants, work)
    findings, body = judge_results(task, variants, results)
    report = f"# Check audit: {task.name}\n\n{time.strftime('%Y-%m-%d %H:%M')}; logs: `{work}`\n\n{body}"
    write_text(task.dir / AUDIT_DIR / "report.md", report)
    review = task.dir / REVIEW
    if review.is_file():
        write_text(review, replace_section(review.read_text(encoding="utf-8"), "Audit (`evalfw task audit`)", body))
    wrong = [v for v in variants if v.kind == "wrong"]
    correct = [v for v in variants if v.kind == "correct"]
    summary = [f"Audit      {len(wrong)} wrong and {len(correct)} correct variant(s): "
               + ("no findings" if not findings else f"{len(findings)} finding(s), see {task.dir / AUDIT_DIR / 'report.md'}")]
    summary += [f"           {f}" for f in findings[:10]]
    return AuditResult(ok=not findings, findings=findings, report=report, summary=summary)


__all__ = ["audit_task", "load_variants", "generate_variants", "run_variants", "judge_results", "AuditError"]
