"""End-to-end eval pipeline: workspace -> executor -> evidence -> judge -> score -> report."""

from __future__ import annotations

import difflib
import shutil
import signal
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evalfw import checks as checksmod
from evalfw import leakscan
from evalfw import sandbox as sbmod
from evalfw import workspace as wsmod
from evalfw.harness import get_harness
from evalfw.harness.base import (
    OUTPUT_ANSWER,
    OUTPUT_WORKSPACE,
    SANDBOX_BWRAP,
    SANDBOX_NOT_NEEDED,
    STARTUP_ERROR,
    Harness,
    HarnessError,
    ModelSpec,
    SessionConfig,
    ToolCall,
    TurnResult,
)
from evalfw.judge import JudgeContext, JudgeOutcome, run_judge
from evalfw.judge.schema import frozen_criteria
from evalfw.judge.synthesis import run_synthesis
from evalfw.report import render_markdown, render_trials_markdown
from evalfw.report_html import render_html
from evalfw.rubric import score_rubric
from evalfw.scoring import DEFAULT_PASS_THRESHOLD, compute_score
from evalfw.task import Task, visibility_warning
from evalfw.trials import aggregate, criteria_matrix, trial_row
from evalfw.util import log, short_summary, slugify, task_title, utc_now_iso, write_json, write_text

JUDGE_HARNESS = "cursor"

EXECUTOR_PREAMBLE = """\
You are working autonomously and non-interactively: nobody can answer questions during this run.
Make reasonable assumptions where needed (state them in your final message) and carry the task
through to completion. Your working directory is `{cwd}`.

"""

# Executor metrics the judge may see (never the model, provider or harness).
JUDGE_SAFE_METRICS = ("pc_api_calls", "pc_api_status", "pc_api_writes", "write_attempts", "read_only_rejections",
                      "tool_errors", "terminal_reason", "leak_signals")

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_NO_SCORE = 3
EXIT_INTERRUPTED = 130


class ConfigError(Exception):
    pass


class Terminated(KeyboardInterrupt):
    """SIGTERM or SIGHUP, raised in the main thread so the run unwinds as it does for Ctrl-C.

    A KeyboardInterrupt subclass on purpose: every place that turns Ctrl-C into a
    partial report (removing the clone, writing report.json, the aggregate of a
    multi-trial run) handles a kill too. SIGKILL cannot be caught.
    """

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"terminated by {signal.Signals(signum).name}")


TERMINATE_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def install_signal_handlers() -> None:
    """Turn SIGTERM/SIGHUP into ``Terminated``. Call from the main thread, before ``run_eval``."""

    def handler(signum: int, frame: object) -> None:
        # Once: a second SIGTERM kills at once (if the report writing hangs); a later SIGHUP, which
        # comes when the terminal or session that started the run goes away, is ignored.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        raise Terminated(signum)

    for signum in TERMINATE_SIGNALS:
        signal.signal(signum, handler)


def _interrupt_reason(e: BaseException) -> str:
    return str(e) if isinstance(e, Terminated) else "interrupted by user"


@dataclass
class EvalConfig:
    prompt_path: Path
    expected_path: Path | None
    harness: str
    model: ModelSpec
    judge_model: ModelSpec
    workspace: Path
    out_root: Path
    user_weight: float
    pass_threshold: float | None  # None: rubric's pass_threshold, else the default
    timeout_s: float
    judge_timeout_s: float
    carry_uncommitted: bool = True
    history_depth: int | None = wsmod.DEFAULT_HISTORY_DEPTH  # commits fetched into the clone; None: all
    keep_workspace: bool = False
    setting_sources: list[str] | None = None
    preamble: bool = True
    validate_models: bool = True
    task: Task | None = None
    pc_host: str | None = None  # niva-agent: the Prism Central under test (PC_HOST)
    output_kind: str = OUTPUT_WORKSPACE  # set from the harness
    isolation: str = sbmod.DEFAULT_ISOLATION  # bwrap | none (see evalfw.sandbox)
    sandbox_rw: list[Path] = field(default_factory=list)  # extra paths bound read-write
    sandbox_ro: list[Path] = field(default_factory=list)  # extra paths bound read-only
    trials: int = 1  # independent attempts at the task; >1 aggregates them (see evalfw.trials)
    sandbox_env: list[str] = field(default_factory=list)  # extra environment variables passed through

    @property
    def threshold(self) -> float:
        if self.pass_threshold is not None:
            return self.pass_threshold
        if self.task is not None and self.task.rubric.pass_threshold is not None:
            return self.task.rubric.pass_threshold
        return DEFAULT_PASS_THRESHOLD

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness": self.harness,
            "model": self.model.label(),
            "judge_harness": JUDGE_HARNESS,
            "judge_model": self.judge_model.label(),
            "prompt_path": str(self.prompt_path),
            "expected_path": str(self.expected_path) if self.expected_path else None,
            "task_dir": str(self.task.dir) if self.task else None,
            "rubric_hash": self.task.rubric.hash if self.task else None,
            "scoring_mode": "rubric" if self.task else "free",
            "workspace": str(self.workspace),
            "user_weight": None if self.task else self.user_weight,
            "pass_threshold": self.threshold,
            "timeout_s": self.timeout_s,
            "judge_timeout_s": self.judge_timeout_s,
            "carry_uncommitted": self.carry_uncommitted,
            "history_depth": self.history_depth or "full",
            "keep_workspace": self.keep_workspace,
            "setting_sources": self.setting_sources,
            "executor_preamble": self.preamble,
            "output_kind": self.output_kind,
            "isolation": self.isolation,
            "trials": self.trials,
            **({"pc_host": self.pc_host} if self.pc_host else {}),
        }


@dataclass
class _State:
    cfg: EvalConfig
    run_id: str
    run_dir: Path
    title: str
    expected_text: str | None
    runs_root: Path  # --out: every run's outputs, hidden from the executor
    trial: int | None = None  # 1-based index in a multi-trial run
    fixed_criteria: dict[str, list[dict[str, Any]]] | None = None  # free mode: criteria frozen by an earlier trial
    status: str = "running"
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    ws: wsmod.Workspace | None = None
    wt_root: Path = field(default_factory=wsmod.worktree_root)
    wt_dest: Path | None = None
    bwrap: str | None = None  # bwrap executable when the executor runs sandboxed
    sandbox: sbmod.Sandbox | None = None
    isolation: dict[str, Any] = field(default_factory=lambda: {"mode": "none"})
    leak_scan: dict[str, Any] | None = None
    exec_turn: TurnResult | None = None
    asked_at: str | None = None
    answered_at: str | None = None
    changes: wsmod.Changes | None = None
    judge: JudgeOutcome | None = None
    side_effects: dict[str, Any] | None = None
    checks: list[checksmod.CheckResult] = field(default_factory=list)
    check_side_effects: list[str] = field(default_factory=list)
    score: dict[str, Any] | None = None
    report: dict[str, Any] | None = None
    report_path: Path | None = None
    started: float = field(default_factory=time.monotonic)
    created_at: str = field(default_factory=utc_now_iso)


@dataclass
class _Setup:
    """What every trial of a run shares: validated inputs and harnesses."""

    prompt: str
    expected: str | None
    warnings: list[str]
    harness: Harness
    judge_harness: Harness
    bwrap: str | None
    title: str


# ---------------------------------------------------------------------------


def _read_inputs(cfg: EvalConfig) -> tuple[str, str | None, list[str]]:
    warnings: list[str] = []
    if not cfg.prompt_path.is_file():
        raise ConfigError(f"prompt file not found: {cfg.prompt_path}")
    prompt = cfg.prompt_path.read_text(encoding="utf-8")
    if not prompt.strip():
        raise ConfigError(f"prompt file is empty: {cfg.prompt_path}")
    expected = None
    if cfg.expected_path is not None:
        if not cfg.expected_path.is_file():
            raise ConfigError(f"expected-outcomes file not found: {cfg.expected_path}")
        expected = cfg.expected_path.read_text(encoding="utf-8")
        if not expected.strip():
            warnings.append("expected-outcomes file is empty; the judge derives all expectations")
            expected = None
    return prompt, expected, warnings


def _check_model(harness: Harness, model: ModelSpec, role: str) -> None:
    try:
        models = harness.list_models()
    except Exception as e:  # noqa: BLE001 - validation is best effort
        log(f"could not list {harness.name} models to validate {model.id!r}: {e}")
        return
    if not models:
        return
    ids = [m["id"] for m in models]
    if model.id in ids:
        return
    close = difflib.get_close_matches(model.id, ids, n=5, cutoff=0.4)
    hint = f" Did you mean: {', '.join(close)}?" if close else ""
    raise ConfigError(
        f"{role} model {model.id!r} is not available on harness {harness.name!r}.{hint} "
        f"Run `evalfw models --harness {harness.name}` to list models."
    )


def _setup(cfg: EvalConfig) -> _Setup:
    """Validate inputs, harnesses, models and isolation before any run directory exists."""
    if cfg.trials < 1:
        raise ConfigError("--trials must be at least 1")
    prompt, expected, warnings = _read_inputs(cfg)
    repo_root = wsmod.resolve_repo(cfg.workspace)[0]  # fail fast before any API call or run dir
    if cfg.task is not None and cfg.task.pin is not None:
        wsmod.resolve_pin(cfg.workspace, cfg.task.pin)  # the base commit must be in the repo
    if cfg.task is not None:
        hint = visibility_warning(cfg.task, repo_root)
        if hint:
            warnings.append(hint)
            log(hint, tag="warning", force=True)
    harness = get_harness(cfg.harness)
    judge_harness = get_harness(JUDGE_HARNESS)
    harness.bind_workspace(cfg.workspace)
    cfg.output_kind = harness.output_kind
    if harness.output_kind == OUTPUT_ANSWER:
        cfg.preamble = False  # the question goes in exactly as a user would type it
    if cfg.task is not None:
        want = "answer" if harness.output_kind == OUTPUT_ANSWER else "code"
        if cfg.task.rubric.kind != want:
            raise ConfigError(
                f"rubric kind is {cfg.task.rubric.kind!r} but harness {harness.name!r} produces "
                + ("an answer, not a code change: set \"kind\": \"answer\" in rubric.json"
                   if want == "answer" else "a code change: this task is for a conversational agent (e.g. niva-agent)")
            )
    harness.preflight()
    judge_harness.preflight()
    if cfg.validate_models:
        _check_model(harness, cfg.model, "executor")
        _check_model(judge_harness, cfg.judge_model, "judge")
    bwrap = None
    if cfg.isolation == "bwrap":
        if harness.sandbox_support == SANDBOX_BWRAP:
            bwrap = sbmod.check_available()
            sbmod.check_env_names([*cfg.sandbox_env, *sbmod.env_from_env()])
        elif harness.sandbox_support != SANDBOX_NOT_NEEDED:
            raise ConfigError(f"harness {harness.name!r} cannot run in a sandbox; pass --isolation none")
    elif cfg.isolation == "none" and harness.sandbox_support == SANDBOX_BWRAP:
        msg = "--isolation none: the executor can read run outputs and task directories (rubric, hidden tests)"
        warnings.append(msg)
        log(msg, tag="warning", force=True)

    fallback = cfg.prompt_path.stem
    if cfg.task is not None:
        fallback = cfg.task.rubric.title if cfg.task.rubric.title != "untitled task" else cfg.task.name
    return _Setup(prompt=prompt, expected=expected, warnings=warnings, harness=harness, judge_harness=judge_harness,
                  bwrap=bwrap, title=task_title(prompt, fallback))


def run_eval(cfg: EvalConfig) -> tuple[int, Path | None]:
    try:
        setup = _setup(cfg)
    except (ConfigError, HarnessError, wsmod.WorkspaceError, sbmod.SandboxError, ValueError) as e:
        log(str(e), tag="error", force=True)
        return EXIT_CONFIG, None

    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + slugify(setup.title)
    runs_root = cfg.out_root.expanduser().resolve()
    run_dir = runs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    if cfg.trials > 1:
        return _run_trials(cfg, setup, run_id, run_dir, runs_root)

    st = _run_trial(cfg, setup, run_id=run_id, run_dir=run_dir, runs_root=runs_root)
    if st.status == "interrupted":
        return EXIT_INTERRUPTED, st.report_path
    return (EXIT_OK if st.score else EXIT_NO_SCORE), st.report_path


def _run_trial(
    cfg: EvalConfig,
    setup: _Setup,
    *,
    run_id: str,
    run_dir: Path,
    runs_root: Path,
    trial: int | None = None,
    fixed_criteria: dict[str, list[dict[str, Any]]] | None = None,
) -> _State:
    """One complete attempt: fresh clone, executor, checks, judge, score, report.json/report.md in run_dir."""
    run_dir.mkdir(parents=True, exist_ok=True)
    st = _State(cfg=cfg, run_id=run_id, run_dir=run_dir, title=setup.title, expected_text=setup.expected,
                runs_root=runs_root, trial=trial, fixed_criteria=fixed_criteria, warnings=list(setup.warnings),
                bwrap=setup.bwrap)
    if cfg.isolation == "bwrap" and setup.bwrap is None:
        st.isolation = {"mode": "not_needed", "reason": f"{setup.harness.name} has no shell or file tools"}
    write_text(run_dir / "inputs" / "prompt.md", setup.prompt)
    write_json(run_dir / "run.json", {"run_id": run_id, "created_at": st.created_at, "config": cfg.to_dict(),
                                      **({"trial": _trial_info(st)} if trial else {})})
    log(f"{'trial ' + str(trial) + '/' + str(cfg.trials) if trial else 'run ' + run_id} -> {run_dir}")

    try:
        _pipeline(st, setup.harness, setup.judge_harness, setup.prompt)
    except KeyboardInterrupt as e:
        st.status, st.error = "interrupted", _interrupt_reason(e)
        log(f"{st.error}; writing partial report", tag="error", force=True)
    except Exception as e:  # noqa: BLE001 - always leave a report behind
        st.status, st.error = "error", f"{type(e).__name__}: {e}"
        log(st.error, tag="error", force=True)
    finally:
        if st.ws is not None and cfg.keep_workspace:
            shutil.rmtree(st.ws.path.parent / SANDBOX_SCRATCH, ignore_errors=True)
            log(f"workspace kept at {st.ws.path} (remove with: rm -rf {st.ws.path.parent})")
        else:
            if st.ws is not None:
                wsmod.cleanup(st.ws)
            if st.wt_dest is not None:
                wsmod.remove_worktree_parent(st.wt_dest, st.wt_root)
        st.report_path = _write_report(st)
    return st


def _trial_info(st: _State) -> dict[str, Any]:
    return {"index": st.trial, "of": st.cfg.trials, "parent_run_id": st.run_id.rsplit("/", 1)[0],
            "criteria_frozen": st.fixed_criteria is not None}


def _run_trials(cfg: EvalConfig, setup: _Setup, run_id: str, run_dir: Path, runs_root: Path) -> tuple[int, Path]:
    """k independent trials in <run_dir>/trial-N/, then an aggregate report and a cross-trial synthesis."""
    started, created_at = time.monotonic(), utc_now_iso()
    write_text(run_dir / "inputs" / "prompt.md", setup.prompt)
    write_json(run_dir / "run.json", {"run_id": run_id, "created_at": created_at, "config": cfg.to_dict()})
    log(f"run {run_id}: {cfg.trials} trials -> {run_dir}")

    width = len(str(cfg.trials))
    states: list[_State] = []
    fixed: dict[str, list[dict[str, Any]]] | None = None
    frozen_from: int | None = None
    interrupted = False
    interrupt_reason: str | None = None
    try:
        for i in range(1, cfg.trials + 1):
            name = f"trial-{i:0{width}d}"
            st = _run_trial(cfg, setup, run_id=f"{run_id}/{name}", run_dir=run_dir / name, runs_root=runs_root,
                            trial=i, fixed_criteria=fixed)
            states.append(st)
            if st.status == "interrupted":
                interrupted, interrupt_reason = True, st.error
                break
            score = st.score or {}
            log(f"trial {i}/{cfg.trials}: {st.status}"
                + (f", score {score['final']:.1f} ({score['verdict']})" if score else ""), force=True)
            if cfg.task is None and fixed is None and st.judge is not None and st.judge.verdict is not None:
                # Free mode: grade every later trial against this trial's criteria, so the trials are comparable.
                fixed, frozen_from = frozen_criteria(st.judge.verdict), i
                write_json(run_dir / "criteria.json", {"frozen_from_trial": i, **fixed})
                n = len(fixed["user_criteria"]) + len(fixed["judge_criteria"])
                log(f"criteria frozen from trial {i} ({n} criteria); later trials are graded against them")
    except KeyboardInterrupt as e:
        interrupted, interrupt_reason = True, _interrupt_reason(e)
        log(f"{interrupt_reason}; writing the aggregate report", tag="error", force=True)

    reports = [st.report for st in states if st.report is not None]
    rows = [trial_row(st.trial, st.report, str(st.report_path)) for st in states if st.report is not None]
    agg = aggregate(rows, trials_requested=cfg.trials, pass_threshold=cfg.threshold)
    rubric = cfg.task.rubric.to_dict() if cfg.task else None
    matrix = criteria_matrix(reports, rubric=rubric, fixed_criteria=fixed)

    warnings = list(setup.warnings)
    for row in rows:
        warnings += [f"trial {row['trial']}: {w}" for w in row["warnings"] if w not in setup.warnings]
    heads = {r["source_head"] for r in rows if r["source_head"]}
    if len(heads) > 1:
        warnings.append(f"the source repository's HEAD changed during the run ({', '.join(h[:12] for h in heads)}): "
                        "the trials did not all start from the same code")
    if frozen_from and frozen_from > 1:
        warnings.append(f"trials before trial {frozen_from} have no verdict; criteria were frozen from trial {frozen_from}")

    synthesis, synthesis_judge = None, None
    judged = sum(1 for r in reports if r.get("verdict"))
    if interrupted:
        pass
    elif judged >= 2:
        log(f"synthesis: {JUDGE_HARNESS} / {cfg.judge_model.label()} reviews {len(reports)} trials")
        try:
            outcome = run_synthesis(
                setup.judge_harness, cfg.judge_model, run_dir=run_dir, task_prompt=setup.prompt, reports=reports,
                criteria=matrix, aggregate=agg, answer_mode=cfg.output_kind == OUTPUT_ANSWER,
                timeout_s=cfg.judge_timeout_s, setting_sources=cfg.setting_sources,
            )
            synthesis, synthesis_judge = outcome.verdict, outcome.summary()
            if not outcome.ok:
                warnings.append(f"cross-trial synthesis failed: {outcome.error}")
        except KeyboardInterrupt as e:
            interrupted, interrupt_reason = True, _interrupt_reason(e)
            log(f"{interrupt_reason} during the synthesis; writing the aggregate report", tag="error", force=True)
    else:
        warnings.append(f"no cross-trial synthesis: only {judged} trial(s) were judged")

    if interrupted:
        status = "interrupted"
    elif rows and all(r["status"] == "completed" for r in rows):
        status = "completed"
    else:
        status = "partial" if agg["trials_scored"] else "no_score"

    first = reports[0] if reports else {}
    artifacts = {
        "run directory": str(run_dir),
        "task prompt": str(run_dir / "inputs" / "prompt.md"),
        "frozen criteria": str(run_dir / "criteria.json"),
        "synthesis prompt": str(run_dir / "synthesis" / "prompt.md"),
        "synthesis raw output": str(run_dir / "synthesis" / "raw_output.md"),
        **{f"trial {r['trial']} report": r["report"] for r in rows},
    }
    report = {
        "schema_version": 2,
        "kind": "trials",
        "run_id": run_id,
        "created_at": created_at,
        "finished_at": utc_now_iso(),
        "wall_time_s": round(time.monotonic() - started, 1),
        "status": status,
        "error": interrupt_reason if interrupted else None,
        "warnings": warnings,
        "task": first.get("task") or {"title": setup.title, "prompt_path": str(cfg.prompt_path)},
        "question": setup.prompt if cfg.output_kind == OUTPUT_ANSWER else None,
        "rubric": rubric,
        "config": cfg.to_dict(),
        "aggregate": agg,
        "trials": rows,
        "criteria": matrix,
        "criteria_frozen_from_trial": frozen_from,
        "synthesis": synthesis,
        "synthesis_judge": synthesis_judge,
        "isolation": first.get("isolation") or {},
        "workspace": first.get("workspace") or {},
        "artifacts": {"report (json)": str(run_dir / "report.json"),
                      **{k: v for k, v in artifacts.items() if Path(v).exists()}},
    }
    write_json(run_dir / "report.json", report)
    md_path = run_dir / "report.md"
    write_text(md_path, render_trials_markdown(report))
    if interrupted:
        return EXIT_INTERRUPTED, md_path
    return (EXIT_OK if agg["trials_scored"] else EXIT_NO_SCORE), md_path


def _pipeline(st: _State, harness: Harness, judge_harness: Harness, prompt: str) -> None:
    cfg = st.cfg

    # 1. Workspace: a fresh clone (HEAD's history only) away from the run directory, so the
    #    executor finds neither run outputs (rubric, verify/, earlier runs) next to it nor other
    #    branches of the source repo in git.
    st.wt_dest = wsmod.new_worktree_dest(cfg.workspace, st.wt_root)
    st.ws = wsmod.prepare(cfg.workspace, st.wt_dest, carry_uncommitted=cfg.carry_uncommitted,
                          history_depth=cfg.history_depth, pin=cfg.task.pin if cfg.task else None)
    carried = []
    if st.ws.carried_tracked_changes:
        carried.append("tracked changes")
    if st.ws.carried_untracked_files:
        carried.append(f"{st.ws.carried_untracked_files} untracked files")
    depth = f"{cfg.history_depth} commits of history" if cfg.history_depth else "full history"
    origin = ""
    if st.ws.pinned:
        origin = f"; task base {st.ws.source_head[:12]}" + (" + setup patches" if st.ws.setup_patches else "")
    log(f"workspace cloned to {st.ws.path} ({depth}; baseline {st.ws.baseline[:12]}{origin}"
        f"{'; carried ' + ', '.join(carried) if carried else ''})")
    if st.bwrap is not None:
        st.sandbox = _make_sandbox(st)
        st.isolation = st.sandbox.to_dict()
        log(f"sandbox: bwrap ({len(st.sandbox.rw)} read-write, {len(st.sandbox.ro)} read-only paths; $HOME and run "
            "outputs hidden, environment filtered)")
        for skipped in st.sandbox.skipped:
            msg = f"sandbox: not binding {skipped}"
            st.warnings.append(msg)
            log(msg, tag="warning", force=True)

    # 2. Executor (never sees the expected outcomes; they are written to disk only afterwards)
    exec_dir = st.run_dir / "executor"
    full_prompt = (EXECUTOR_PREAMBLE.format(cwd=st.ws.agent_cwd) if cfg.preamble else "") + prompt
    write_text(exec_dir / "sent_prompt.md", full_prompt)
    log(f"executor: {cfg.harness} / {cfg.model.label()} (timeout {cfg.timeout_s:.0f}s)")

    def on_tool(call: ToolCall) -> None:
        log(short_summary(call.summary, st.ws.path), tag="executor")

    st.asked_at = utc_now_iso()
    try:
        with harness.open_session(
            SessionConfig(
                role="executor",
                cwd=st.ws.agent_cwd,
                model=cfg.model,
                transcript_path=exec_dir / "transcript.jsonl",
                setting_sources=cfg.setting_sources,
                on_tool_call=on_tool,
                sandbox=st.sandbox,
            )
        ) as session:
            st.exec_turn = session.send(full_prompt, cfg.timeout_s)
            write_json(exec_dir / "conversation.json", session.export_conversation())
    except HarnessError as e:
        st.exec_turn = TurnResult(status=STARTUP_ERROR, error=str(e))
    st.answered_at = utc_now_iso()
    write_json(exec_dir / "result.json", {**st.exec_turn.to_dict(), "started_at": st.asked_at, "finished_at": st.answered_at})
    write_text(exec_dir / "final_message.md", st.exec_turn.final_text)
    log(f"executor {st.exec_turn.status} in {st.exec_turn.duration_s:.0f}s" + (f": {st.exec_turn.error}" if st.exec_turn.error else ""))

    # 3. Evidence
    st.changes = wsmod.capture_changes(st.ws, st.run_dir / "evidence")
    if st.changes.warning:
        st.warnings.append(st.changes.warning)
    commands = [c.to_dict() for c in st.exec_turn.tool_calls if c.kind == "command"]
    write_json(st.run_dir / "evidence" / "commands.json", commands)
    log(f"changes: {st.changes.files_changed} files, +{st.changes.insertions}/-{st.changes.deletions}")
    if st.expected_text is not None:
        write_text(st.run_dir / "inputs" / "expected.md", st.expected_text)
    _scan_for_leaks(st, harness, full_prompt)

    if st.exec_turn.status == STARTUP_ERROR:
        st.status, st.error = "executor_failed_to_start", st.exec_turn.error
        return
    if not st.exec_turn.ok:
        st.warnings.append(f"executor ended with status '{st.exec_turn.status}'; judged on the partial result")

    # 3b. Deterministic checks (rubric mode). Hidden files appear only now.
    if cfg.task is not None:
        _run_checks(st)

    # 4. Judge
    log(f"judge: {JUDGE_HARNESS} / {cfg.judge_model.label()} (timeout {cfg.judge_timeout_s:.0f}s)")
    ctx = JudgeContext(
        task_prompt=prompt,
        expected_outcomes=st.expected_text,
        workspace=str(st.ws.agent_cwd),
        worktree_root=str(st.ws.path),
        baseline_commit=st.ws.baseline,
        result_commit=st.ws.result_commit,
        executor_harness=cfg.harness,
        executor_model=cfg.model.label(),
        executor_status=st.exec_turn.status,
        executor_error=st.exec_turn.error,
        executor_final_message=st.exec_turn.final_text,
        executor_commands=commands,
        name_status=st.changes.name_status,
        diffstat=st.changes.stat,
        text_patch=st.changes.text_patch,
        patch_path=str(st.changes.patch_path),
        transcript_path=str(exec_dir / "transcript.jsonl"),
        rubric=cfg.task.rubric if cfg.task else None,
        check_results=[c.to_dict() for c in st.checks],
        output_kind=cfg.output_kind,
        asked_at=st.asked_at or "",
        answered_at=st.answered_at or "",
        pc_host=cfg.pc_host,
        pc_command=f"{sys.executable} -m evalfw.pc",
        tool_calls=[c.to_dict() for c in st.exec_turn.tool_calls],
        metrics={k: st.exec_turn.meta[k] for k in JUDGE_SAFE_METRICS if k in st.exec_turn.meta},
        api_calls_path=str(exec_dir / "api_calls.json") if (exec_dir / "api_calls.json").is_file() else "",
        trials=cfg.trials,
        fixed_criteria=st.fixed_criteria if cfg.task is None else None,
    )
    st.judge = run_judge(judge_harness, cfg.judge_model, ctx, st.run_dir / "judge", cfg.judge_timeout_s, cfg.setting_sources)
    st.side_effects = wsmod.check_untouched(st.ws, st.run_dir / "evidence")
    if st.side_effects.get("modified"):
        st.warnings.append(
            f"judge modified the workspace ({len(st.side_effects.get('files', []))} files); see judge side effects"
        )
    if not st.judge.ok or st.judge.verdict is None:
        st.status, st.error = "judge_failed", st.judge.error
        return

    # 5. Score (computed by evalfw, never by the judge)
    if cfg.task is not None:
        st.score = score_rubric(cfg.task.rubric, _leaf_statuses(st), pass_threshold=cfg.threshold)
        if st.score["final"] is None:
            st.score = None
            st.status, st.error = "no_score", "every rubric leaf was unverifiable"
            return
    else:
        st.score = compute_score(st.judge.verdict, user_weight=cfg.user_weight, pass_threshold=cfg.threshold)
        if st.score["final"] is None:
            st.score = None
            st.status, st.error = "no_score", "every criterion was unverifiable"
            return
    st.status = "completed"


SANDBOX_SCRATCH = "sandbox"


def _scan_for_leaks(st: _State, harness: Harness, sent_prompt: str) -> None:
    """Did the executor look for, or see, hidden material? Recorded and warned about; never scored."""
    if harness.sandbox_support == SANDBOX_NOT_NEEDED:
        st.leak_scan = {"status": "skipped", "reason": f"{harness.name} has no shell or file tools"}
        return
    cfg, ws, exec_dir = st.cfg, st.ws, st.run_dir / "executor"
    hidden = [("run outputs", st.runs_root), ("source repository", ws.source_root)]
    if cfg.task is not None:
        hidden.append(("task directory", cfg.task.dir))
    if cfg.expected_path is not None:
        hidden.append(("expected outcomes", cfg.expected_path))
    try:
        st.leak_scan = leakscan.run_scan(
            transcript=exec_dir / "transcript.jsonl",
            conversation=exec_dir / "conversation.json",
            commands=[c.command for c in st.exec_turn.tool_calls if c.kind == "command" and c.command],
            prompt=sent_prompt,
            hidden=hidden,
            wt_root=st.wt_root,
            own_dir=ws.path.parent,
            home=Path.home(),
            rubric=cfg.task.rubric.to_dict() if cfg.task else None,
            expected=st.expected_text,
            verify_dir=cfg.task.verify_dir if cfg.task else None,
            task_dir=cfg.task.dir if cfg.task else None,
            repo=ws.path,
            rev=ws.baseline,
        )
    except Exception as e:  # noqa: BLE001 - the scan must never sink a run
        st.leak_scan = {"status": "error", "error": f"{type(e).__name__}: {e}"}
        st.warnings.append(f"leak scan failed: {e}")
        return
    write_json(st.run_dir / "evidence" / "leak_scan.json", st.leak_scan)
    findings = st.leak_scan["findings"]
    if findings:
        kinds = ", ".join(sorted({f["kind"] for f in findings}))
        msg = (f"leak scan: {len(findings)} sign(s) that the executor looked for or saw hidden material ({kinds}); "
               "see the Leak scan section")
        st.warnings.append(msg)
        log(msg, tag="warning", force=True)
        for f in findings:
            log(f"  {f['kind']}: {f['detail']} [{f['where']}]", tag="warning", force=True)
    else:
        log("leak scan: clean")


def _make_sandbox(st: _State) -> sbmod.Sandbox:
    """The executor's view: its clone, tools and caches; never run outputs, the task or the source repo."""
    cfg, ws = st.cfg, st.ws
    home = Path.home()
    hide = [st.runs_root, st.wt_root, ws.source_root]
    if cfg.task is not None:
        hide.append(cfg.task.dir)
    if cfg.expected_path is not None:
        hide.append(cfg.expected_path)
    rw = [ws.path, *(Path(p).expanduser() for p in sbmod.DEFAULT_RW),
          *sbmod.paths_from_env(sbmod.RW_ENV), *cfg.sandbox_rw]
    ro = [*(Path(p).expanduser() for p in sbmod.DEFAULT_RO), *sbmod.path_tool_roots(home),
          *sbmod.paths_from_env(sbmod.RO_ENV), *cfg.sandbox_ro]
    return sbmod.Sandbox.build(scratch=ws.path.parent / SANDBOX_SCRATCH, rw=rw, ro=ro, hide=hide, home=home,
                               bwrap=st.bwrap or "bwrap", env=[*sbmod.env_from_env(), *cfg.sandbox_env])


def _run_checks(st: _State) -> None:
    task, ws = st.cfg.task, st.ws
    write_json(st.run_dir / "inputs" / "rubric.json", task.rubric.to_dict())
    verify_dir = None
    if task.verify_dir is not None:
        verify_dir = st.run_dir / "verify"
        shutil.copytree(task.verify_dir, verify_dir)
    nodes = task.rubric.check_leaves()
    if not nodes:
        return
    log(f"checks: running {len(nodes)} deterministic check(s)")
    env = checksmod.check_env(verify_dir=verify_dir, workspace=ws.agent_cwd, worktree=ws.path, baseline=ws.baseline,
                              run_dir=st.run_dir, extra=task.environment.check_env() if task.environment else None)

    def on_result(r: checksmod.CheckResult) -> None:
        log(f"{r.id}: {r.status} ({r.detail})", tag="check")

    st.checks = checksmod.run_checks(
        nodes, cwd=ws.agent_cwd, env=env, name_status=st.changes.name_status, subdir=ws.source_subdir,
        log_dir=st.run_dir / "checks", on_result=on_result,
    )
    write_json(st.run_dir / "checks" / "results.json", [c.to_dict() for c in st.checks])
    # Checks may leave files behind; the judge must see the executor's result, not the checks' debris.
    st.check_side_effects = wsmod.restore_result(ws)
    if st.check_side_effects:
        restored = "restored" if ws.result_commit else "NOT restored (no result commit)"
        st.warnings.append(
            f"verification checks changed {len(st.check_side_effects)} file(s) in the workspace ({restored}): "
            + ", ".join(st.check_side_effects[:10])
        )


def _leaf_statuses(st: _State) -> dict[str, str]:
    statuses = {c.id: c.status for c in st.checks}
    for gid, grade in st.judge.verdict["grades"].items():
        statuses.setdefault(gid, grade["status"])
    return statuses


def _write_report(st: _State) -> Path:
    cfg, turn, ch = st.cfg, st.exec_turn, st.changes
    tool_kinds = Counter(c.kind for c in turn.tool_calls) if turn else Counter()
    judge_summary = st.judge.summary() if st.judge else {}
    judge_summary["side_effects"] = st.side_effects
    artifacts = {
        "run directory": str(st.run_dir),
        "report (json)": str(st.run_dir / "report.json"),
        "task prompt": str(st.run_dir / "inputs" / "prompt.md"),
        "executor transcript": str(st.run_dir / "executor" / "transcript.jsonl"),
        "executor conversation": str(st.run_dir / "executor" / "conversation.json"),
        "executor agent config": str(st.run_dir / "executor" / "agent-config.yaml"),
        "PC API calls": str(st.run_dir / "executor" / "api_calls.json"),
        "LLM requests/responses": str(st.run_dir / "executor" / "llm-boundary.jsonl"),
        "changes patch": str(st.run_dir / "evidence" / "changes.patch"),
        "leak scan": str(st.run_dir / "evidence" / "leak_scan.json"),
        "judge prompt": str(st.run_dir / "judge" / "prompt.md"),
        "judge transcript": str(st.run_dir / "judge" / "transcript.jsonl"),
        "judge raw output": str(st.run_dir / "judge" / "raw_output.md"),
    }
    if st.expected_text is not None:
        artifacts["expected outcomes"] = str(st.run_dir / "inputs" / "expected.md")
    if cfg.task is not None:
        artifacts["rubric (as graded)"] = str(st.run_dir / "inputs" / "rubric.json")
        artifacts["check logs"] = str(st.run_dir / "checks")
    if st.ws is not None and not st.ws.removed:
        artifacts["workspace (kept)"] = str(st.ws.path)
    artifacts = {k: v for k, v in artifacts.items() if Path(v).exists()}

    report = {
        "schema_version": 2,
        "run_id": st.run_id,
        **({"trial": _trial_info(st)} if st.trial else {}),
        "created_at": st.created_at,
        "finished_at": utc_now_iso(),
        "wall_time_s": round(time.monotonic() - st.started, 1),
        "status": st.status,
        "error": st.error,
        "warnings": st.warnings,
        "task": {
            "title": st.title,
            "prompt_path": str(cfg.prompt_path),
            "expected_path": str(cfg.expected_path) if cfg.expected_path else None,
            "expected_provided": st.expected_text is not None,
            **({"dir": cfg.task.to_dict()} if cfg.task else {}),
        },
        "question": (st.run_dir / "inputs" / "prompt.md").read_text(encoding="utf-8") if cfg.output_kind == OUTPUT_ANSWER else None,
        "rubric": cfg.task.rubric.to_dict() if cfg.task else None,
        "checks": [c.to_dict() for c in st.checks],
        "check_side_effects": st.check_side_effects,
        "config": cfg.to_dict(),
        "score": st.score,
        "executor": {
            "status": turn.status if turn else "not_run",
            "error": turn.error if turn else None,
            "duration_s": round(turn.duration_s, 1) if turn else 0,
            "started_at": st.asked_at,
            "finished_at": st.answered_at,
            "usage": turn.usage if turn else {},
            "tool_call_count": len(turn.tool_calls) if turn else 0,
            "tool_calls_by_kind": dict(tool_kinds),
            "commands": [c.to_dict() for c in turn.tool_calls if c.kind == "command"] if turn else [],
            "tool_calls": [c.to_dict() for c in turn.tool_calls] if turn and cfg.output_kind == OUTPUT_ANSWER else [],
            "final_message": turn.final_text if turn else "",
            "meta": turn.meta if turn else {},
        },
        "changes": ch.to_dict() if ch else {},
        "workspace": st.ws.to_dict() if st.ws else {},
        "isolation": st.isolation,
        "leak_scan": st.leak_scan,
        "judge": judge_summary,
        "verdict": st.judge.verdict if st.judge else None,
        "artifacts": artifacts,
    }
    st.report = report
    write_json(st.run_dir / "report.json", report)
    md_path = st.run_dir / "report.md"
    write_text(md_path, render_markdown(report))
    try:
        write_text(st.run_dir / "report.html", render_html(report))
    except Exception as e:  # noqa: BLE001 - report.md and report.json are already written
        log(f"could not write report.html: {type(e).__name__}: {e}", tag="error", force=True)
    return md_path
