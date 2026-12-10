"""Command line interface.

    evalfw run --task <task-dir> --model <id> [options]              # frozen rubric (comparable scores)
    evalfw run --prompt task.md [--expected expected.md] --model <id> # free mode (judge derives criteria)
    evalfw run --task <task-dir> --model <id> --trials 5              # 5 independent trials, aggregated
    evalfw task validate <task-dir>
    evalfw task draft --prompt task.md [--expected notes.md] [--reference fix.patch] --out <task-dir>
    evalfw task from-change <commit | BASE..TIP | gerrit change> --out <task-dir> [--jira KEY] [--jira-file issue.md]
    evalfw task audit <task-dir> [--regenerate]
    evalfw models [--harness cursor|opencode|niva-agent|replay] [--workspace DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from evalfw.harness import available, get_harness
from evalfw.harness.base import HarnessError, ModelSpec
from evalfw.mine import DEFAULT_RUNS, DEFAULT_TEST_GLOBS
from evalfw.sandbox import DEFAULT_ISOLATION, ENV_ENV, ISOLATION_MODES, RO_ENV, RW_ENV
from evalfw.workspace import DEFAULT_HISTORY_DEPTH
from evalfw.scoring import DEFAULT_PASS_THRESHOLD, DEFAULT_USER_WEIGHT, normalize_user_weight

DEFAULT_JUDGE_MODEL = "claude-opus-5-5"
DEFAULT_OUT = "~/.evalfw/runs"
ENV_FILE = Path("~/.config/evalfw/env").expanduser()


def load_env_file(path: Path = ENV_FILE) -> None:
    """Load KEY=VALUE lines without overriding variables already set."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip().strip("'\"")
        os.environ.setdefault(key, value)


def _history_depth(value: str) -> int | None:
    if value.strip().lower() == "full":
        return None
    try:
        n = int(value)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError("expected a number of commits (at least 1) or 'full'")
    return n


def _positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError("expected a whole number, at least 1")
    return n


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="evalfw", description="Evaluate an agent harness/model on a task with an LLM judge.")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="run a task and judge the outcome")
    src = r.add_mutually_exclusive_group(required=True)
    src.add_argument("--task", "-t", type=Path, help="task directory with prompt.md + rubric.json (comparable, rubric-graded scores)")
    src.add_argument("--prompt", "-p", type=Path, help="markdown file describing the task (free mode: the judge derives criteria)")
    r.add_argument("--expected", "-e", type=Path, help="free mode only: markdown file with expected outcomes (the judge derives them if omitted)")
    r.add_argument("--harness", default="cursor", choices=available(), help="harness that executes the task (default: cursor)")
    r.add_argument("--model", "-m", required=True, help="model id for the executor (see `evalfw models`)")
    r.add_argument("--model-param", action="append", default=[], metavar="KEY=VALUE", help="executor model parameter, repeatable (cursor: e.g. effort=high; opencode: variant=<v>, agent=<name>; niva-agent: provider=<name>, config=<file>, allow_writes=true)")
    r.add_argument("--pc-host", default=None, metavar="HOST[:PORT]", help="niva-agent only: the Prism Central to evaluate against (default: $PC_HOST). Credentials come from PC_USERNAME/PC_PASSWORD or PC_API_KEY")
    r.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL, help=f"judge model id (default: {DEFAULT_JUDGE_MODEL})")
    r.add_argument("--judge-param", action="append", default=[], metavar="KEY=VALUE", help="judge model parameter, repeatable")
    r.add_argument("--workspace", "-w", type=Path, default=None, help="git repo (or subdirectory) to run in (default: current directory). "
                   "For a pinned task (task.json), any clone that has the task's base commit")
    r.add_argument("--clean", action="store_true", help="start from the last commit only; do not carry uncommitted/untracked changes "
                   "(pinned tasks always start clean at their base commit)")
    r.add_argument("--git-history", type=_history_depth, default=DEFAULT_HISTORY_DEPTH, metavar="N|full",
                   help="commits of HEAD's history in the executor's clone of the workspace (default: %(default)s); "
                        "other branches and stashes are never copied")
    r.add_argument("--user-weight", type=float, default=None, help=f"free mode only: share of the score from user expected outcomes, 0-1 (default: {DEFAULT_USER_WEIGHT})")
    r.add_argument("--pass-threshold", type=float, default=None, help=f"score needed for PASS (default: the rubric's pass_threshold, else {DEFAULT_PASS_THRESHOLD:g})")
    r.add_argument("--trials", "-k", type=_positive_int, default=1, metavar="K",
                   help="independent attempts at the task, each in a fresh clone and judged on its own (default: 1). "
                        "With K > 1 the report gives mean ± SE, pass rate, pass@k / pass^k and per-criterion "
                        "stability, plus a judge's review of all trials; in free mode every trial is graded "
                        "against the criteria the judge derived in the first")
    r.add_argument("--timeout", type=float, default=30, help="executor timeout in minutes (default: 30)")
    r.add_argument("--judge-timeout", type=float, default=20, help="judge timeout in minutes (default: 20)")
    r.add_argument("--out", type=Path, default=Path(DEFAULT_OUT), help=f"directory for run outputs (default: {DEFAULT_OUT})")
    r.add_argument("--keep-workspace", action="store_true", help="keep the workspace clone after the run for inspection")
    r.add_argument("--isolation", choices=ISOLATION_MODES, default=DEFAULT_ISOLATION,
                   help="filesystem sandbox for the executor (default: %(default)s): it sees its clone of the workspace, its own "
                        "install and the tools on PATH, but not $HOME, run outputs or task directories. "
                        "'none' lets the executor read the rubric and hidden tests")
    r.add_argument("--sandbox-rw", action="append", type=Path, default=[], metavar="PATH",
                   help=f"extra path the sandboxed executor may write, repeatable (also ${RW_ENV}, {os.pathsep}-separated)")
    r.add_argument("--sandbox-ro", action="append", type=Path, default=[], metavar="PATH",
                   help=f"extra path the sandboxed executor may read, repeatable (also ${RO_ENV})")
    r.add_argument("--sandbox-env", action="append", default=[], metavar="NAME",
                   help="environment variable the sandboxed executor keeps, repeatable; a name or a pattern with * "
                        f"(also ${ENV_ENV}, comma-separated). Everything else, including tokens and passwords, is "
                        "removed; credential-like names pass only when named exactly")
    r.add_argument("--setting-sources", default=None, help="cursor only: load ambient Cursor settings, comma-separated: project,user,team,mdm,plugins,all (default: none). OpenCode always loads its own config")
    r.add_argument("--no-preamble", action="store_true", help="send the task prompt verbatim (no 'non-interactive' preamble)")
    r.add_argument("--skip-model-check", action="store_true", help="do not validate model ids against the harness model list")
    r.add_argument("--quiet", "-q", action="store_true", help="only print the final summary")

    t = sub.add_parser("task", help="create and check task directories")
    tsub = t.add_subparsers(dest="task_command", required=True)
    tv = tsub.add_parser("validate", help="check a task's rubric, and run its checks on the baseline and the reference patch")
    tv.add_argument("task_dir", type=Path)
    tv.add_argument("--workspace", "-w", type=Path, default=None, help="git repo the task runs in (default: current directory); "
                    "for a pinned task, any clone that has its base commit")
    tv.add_argument("--no-checks", action="store_true", help="only validate the rubric; do not run checks")
    tv.add_argument("--clean", action="store_true", help="start from the last commit only; do not carry uncommitted/untracked changes")
    tv.add_argument("--out", type=Path, default=None, help="where to keep check logs (default: ~/.evalfw/validate/...)")
    td = tsub.add_parser("draft", help="draft a rubric with an LLM (marked draft until you review it)")
    td.add_argument("--prompt", "-p", required=True, type=Path, help="task prompt (markdown)")
    td.add_argument("--expected", "-e", type=Path, help="author notes / expected outcomes (markdown)")
    td.add_argument("--reference", "-r", type=Path, help="known-good solution patch, relative to the workspace directory")
    td.add_argument("--out", "-o", required=True, type=Path, help="task directory to create")
    td.add_argument("--workspace", "-w", type=Path, default=None, help="git repo the task runs in (default: current directory)")
    td.add_argument("--model", default=DEFAULT_JUDGE_MODEL, help=f"drafting model on cursor (default: {DEFAULT_JUDGE_MODEL})")
    td.add_argument("--model-param", action="append", default=[], metavar="KEY=VALUE")
    td.add_argument("--timeout", type=float, default=15, help="minutes (default: 15)")
    td.add_argument("--clean", action="store_true", help="start from the last commit only")

    fc = tsub.add_parser("from-change", help="draft a task from a merged change: base commit, reference, checks from "
                         "its tests, prompt and rubric (marked draft until you review it)")
    fc.add_argument("change", help="a commit (its first parent is the base), a range BASE..TIP, or a Gerrit change: "
                    "a URL, NUMBER[/PATCHSET] or gerrit:NUMBER (default patchset: the latest, i.e. the merged one)")
    fc.add_argument("--out", "-o", required=True, type=Path, help="task directory to create")
    fc.add_argument("--workspace", "-w", type=Path, default=None,
                    help="the repository that has the change (default: current directory); a subdirectory becomes the "
                         "agent's starting directory")
    fc.add_argument("--workdir", default=None, help="the agent's starting directory, relative to the repository root "
                    "(default: where --workspace points)")
    fc.add_argument("--jira", default=None, metavar="KEY", help="Jira key, recorded in task.json and searched for in the "
                    "base's history")
    fc.add_argument("--jira-file", type=Path, default=None, metavar="FILE",
                    help="the issue's text (summary, description, comments), for drafting the prompt")
    fc.add_argument("--test-glob", action="append", default=[], metavar="GLOB",
                    help="more paths that are tests, repeatable (added to: " + ", ".join(DEFAULT_TEST_GLOBS) + ")")
    fc.add_argument("--runs", type=_positive_int, default=DEFAULT_RUNS,
                    help="runs of each test file before and after the change; flaky ones are dropped (default: %(default)s)")
    fc.add_argument("--python", default=None, help="interpreter for Python tests (default: python3); recorded in the checks")
    fc.add_argument("--test-args", default=None, help="extra arguments for every test command, recorded in the checks")
    fc.add_argument("--test-timeout", type=float, default=None, metavar="SECONDS",
                    help="timeout per test file run (default: 600)")
    fc.add_argument("--setup-patch", type=Path, default=None, metavar="FILE",
                    help="patch applied on top of the base before the agent and the tests start (build settings); "
                         "saved as setup.patch")
    fc.add_argument("--model", default=DEFAULT_JUDGE_MODEL, help=f"drafting model on cursor (default: {DEFAULT_JUDGE_MODEL})")
    fc.add_argument("--model-param", action="append", default=[], metavar="KEY=VALUE")
    fc.add_argument("--timeout", type=float, default=15, help="minutes per drafting step (default: 15)")
    fc.add_argument("--no-llm", action="store_true", help="do not draft with an LLM: the prompt is the commit message, "
                    "marked for rewriting, and the rubric has only the check leaves")
    fc.add_argument("--no-validate", action="store_true", help="do not run `task validate` on the result")
    fc.add_argument("--environment", "-E", default=None, metavar="NAME",
                    help="the repository's environment profile (~/.config/evalfw/environments/NAME.json): its setup "
                         "patch and test runner are used, and the task records it")
    fc.add_argument("--granularity", choices=("auto", "case", "file"), default="auto",
                    help="check leaves per test (case) or per test file (file); auto: per test for Python and Go, per "
                         "file for Maven and Gradle, where each run is a build (default: %(default)s)")
    fc.add_argument("--audit", action="store_true", help="also run `task audit`: generated wrong and correct variants "
                    "of the fix against the checks")

    ta = tsub.add_parser("audit", help="test a task's checks against generated wrong and correct variants of the fix")
    ta.add_argument("task_dir", type=Path)
    ta.add_argument("--workspace", "-w", type=Path, default=None,
                    help="a clone that has the task's base commit (default: current directory)")
    ta.add_argument("--regenerate", action="store_true", help="generate new variants even if the task has saved ones")
    ta.add_argument("--wrong", type=_positive_int, default=3, help="wrong variants to generate (default: %(default)s)")
    ta.add_argument("--correct", type=_positive_int, default=2, help="correct variants to generate (default: %(default)s)")
    ta.add_argument("--model", default=DEFAULT_JUDGE_MODEL, help=f"model on cursor that writes the variants (default: {DEFAULT_JUDGE_MODEL})")
    ta.add_argument("--model-param", action="append", default=[], metavar="KEY=VALUE")
    ta.add_argument("--timeout", type=float, default=15, help="minutes per agent turn (default: 15)")

    m = sub.add_parser("models", help="list models available on a harness")
    m.add_argument("--harness", default="cursor", choices=available())
    m.add_argument("--workspace", "-w", type=Path, default=None, help="niva-agent: the agent checkout whose agent.yaml names the providers (default: current directory)")
    m.add_argument("--json", action="store_true", help="print JSON")
    return p


def _cmd_models(args: argparse.Namespace) -> int:
    harness = get_harness(args.harness)
    harness.bind_workspace((args.workspace or Path.cwd()).expanduser().resolve())
    try:
        if harness.name != "niva-agent":  # niva-agent can list models without a PC
            harness.preflight()
        models = harness.list_models()
    except HarnessError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(models, indent=2))
        return 0
    for mdl in models:
        params = "  ".join(f"{k}={'|'.join(v)}" for k, v in mdl["params"].items())
        print(f"{mdl['id']:<28} {mdl['display_name']:<24} {params}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    from evalfw.runner import EvalConfig, install_signal_handlers, run_eval
    from evalfw.util import set_quiet

    from evalfw.task import TaskError, load_task

    set_quiet(args.quiet)
    task = None
    try:
        if args.task is not None:
            if args.expected is not None:
                raise ValueError("--expected cannot be combined with --task; put author notes in <task>/expected.md")
            if args.user_weight is not None:
                raise ValueError("--user-weight applies to free mode only; with --task the rubric sets the weights")
            task = load_task(args.task)
            if task.rubric.draft:
                raise ValueError(
                    f"{task.dir / 'rubric.json'} is a draft. Review it (and `evalfw task validate {task.dir}`), "
                    'then remove "draft": true'
                )
        user_weight = normalize_user_weight(DEFAULT_USER_WEIGHT if args.user_weight is None else args.user_weight)
        model = ModelSpec.parse(args.model, args.model_param)
        judge_model = ModelSpec.parse(args.judge_model, args.judge_param)
        if args.harness == "replay" and model.id == "reference" and "patch" not in model.params:
            if task is None or task.reference_patch is None:
                raise ValueError("--harness replay --model reference needs a task with reference.patch (or --model-param patch=<path>)")
            model.params["patch"] = str(task.reference_patch)
        if args.pc_host is not None:
            if args.harness != "niva-agent":
                raise ValueError("--pc-host applies to --harness niva-agent only")
            host, _, port = args.pc_host.strip().partition(":")
            if not host or (port and not port.isdigit()):
                raise ValueError(f"--pc-host {args.pc_host!r} must look like HOST or HOST:PORT")
            os.environ["PC_HOST"] = host
            if port:
                os.environ["PC_PORT"] = port
    except (ValueError, TaskError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    sources = [s.strip() for s in args.setting_sources.split(",") if s.strip()] if args.setting_sources else None
    env = task.environment if task is not None else None  # the repository's environment profile

    cfg = EvalConfig(
        prompt_path=task.prompt_path if task else args.prompt.expanduser().resolve(),
        expected_path=(task.expected_path if task else (args.expected.expanduser().resolve() if args.expected else None)),
        harness=args.harness,
        model=model,
        judge_model=judge_model,
        workspace=(args.workspace or Path.cwd()).expanduser().resolve(),
        out_root=args.out,
        user_weight=user_weight,
        pass_threshold=args.pass_threshold,
        timeout_s=args.timeout * 60,
        judge_timeout_s=args.judge_timeout * 60,
        carry_uncommitted=not args.clean and not (task is not None and task.pin is not None),
        history_depth=args.git_history,
        keep_workspace=args.keep_workspace,
        setting_sources=sources,
        preamble=not args.no_preamble,
        validate_models=not args.skip_model_check,
        task=task,
        pc_host=os.environ.get("PC_HOST") if args.harness == "niva-agent" else None,
        isolation=args.isolation,
        sandbox_rw=[p.expanduser().resolve() for p in args.sandbox_rw] + (env.sandbox_rw if env else []),
        sandbox_ro=[p.expanduser().resolve() for p in args.sandbox_ro] + (env.sandbox_ro if env else []),
        trials=args.trials,
        sandbox_env=args.sandbox_env + (env.sandbox_env if env else []),
    )
    install_signal_handlers()  # a killed run (SIGTERM/SIGHUP) still writes its report, like Ctrl-C
    code, report_path = run_eval(cfg)
    if report_path is None:
        return code
    report = json.loads((report_path.parent / "report.json").read_text(encoding="utf-8"))
    if report.get("kind") == "trials":
        _print_trials_summary(report, report_path)
        return code
    score = report.get("score")
    if score and score.get("mode") == "rubric":
        parts = [f"requirements {score['requirements_score']:.1f}" if score["requirements_score"] is not None else None,
                 f"house {score['house_score']:.1f} (-{score['house_penalty']:.1f}%)" if score["house_score"] is not None else None,
                 ("gate failed: " + ", ".join(score["gates_failed"])) if score["gates_failed"] else None,
                 f"{len(score['unverifiable'])} unverifiable" if score["unverifiable"] else None]
        detail = " · ".join(p for p in parts if p)
        print(f"Score: {score['final']:.1f}/100 ({score['verdict']})  [{detail}]  rubric {score['rubric_hash']}")
    elif score:
        parts = [f"user {score['user_score']:.1f}" if score["user_score"] is not None else None,
                 f"judge {score['judge_score']:.1f}" if score["judge_score"] is not None else None]
        detail = " · ".join(p for p in parts if p)
        print(f"Score: {score['final']:.1f}/100 ({score['verdict']})  [{detail}]")
    else:
        print(f"No score: {report['status']}" + (f" ({report['error']})" if report.get("error") else ""))
    for w in report.get("warnings", []):
        print(f"Warning: {w}")
    print(f"Report: {report_path}")
    html_path = report_path.with_name("report.html")
    if html_path.exists():
        print(f"HTML report: {html_path}")
    return code


def _print_trials_summary(report: dict, report_path: Path) -> None:
    agg = report["aggregate"]
    s, n = agg["score"], agg["trials_scored"]
    for t in report["trials"]:
        score = f"{t['final']:.1f} ({t['verdict']})" if t["final"] is not None else f"no score: {t['status']}"
        print(f"  trial {t['trial']}: {score}")
    if n:
        spread = f" ± {s['se']:.1f} SE, 95% CI {s['ci95'][0]:.1f}-{s['ci95'][1]:.1f}" if s.get("se") is not None else ""
        print(f"Score: {s['mean']:.1f}/100{spread} over {n}/{agg['trials_requested']} trials ({agg['verdict']})  "
              f"[passed {agg['passes']}/{n}; pass@{n} {agg['pass_at'][str(n)]:.0%}; pass^{n} {agg['pass_hat'][str(n)]:.0%}]")
    else:
        print(f"No score: {report['status']} (no trial was scored)")
    syn = report.get("synthesis")
    if syn:
        print(f"Cross-trial consistency: {syn['consistency']}")
    for w in report.get("warnings", []):
        print(f"Warning: {w}")
    print(f"Report: {report_path}")


def _cmd_task(args: argparse.Namespace) -> int:
    from evalfw import task_tools
    from evalfw.task import TaskError, load_task
    from evalfw.workspace import WorkspaceError

    if args.task_command == "validate":
        try:
            task = load_task(args.task_dir)
        except TaskError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        workspace = None if args.no_checks else (args.workspace or Path.cwd()).expanduser().resolve()
        out = (args.out.expanduser().resolve() if args.out else task_tools.default_validate_dir(task))
        try:
            ok, text = task_tools.validate(task, workspace, out, carry_uncommitted=not args.clean)
        except WorkspaceError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(text)
        return 0 if ok else 1

    if args.task_command == "from-change":
        return _cmd_from_change(args)
    if args.task_command == "audit":
        return _cmd_audit(args)

    harness = get_harness("cursor")
    try:
        harness.preflight()
        model = ModelSpec.parse(args.model, args.model_param)
        out, lines = task_tools.draft(
            harness, model,
            prompt_path=args.prompt.expanduser().resolve(),
            expected_path=args.expected.expanduser().resolve() if args.expected else None,
            reference_path=args.reference.expanduser().resolve() if args.reference else None,
            workspace=(args.workspace or Path.cwd()).expanduser().resolve(),
            out_dir=args.out.expanduser().resolve(),
            timeout_s=args.timeout * 60,
            carry_uncommitted=not args.clean,
        )
    except (HarnessError, ValueError, WorkspaceError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    print(f"Draft task written to {out}. Review rubric.json, write any verify/ files, remove \"draft\": true, "
          f"then run `evalfw task validate {out}`.")
    return 0


def _cmd_from_change(args: argparse.Namespace) -> int:
    from evalfw.mine import from_change
    from evalfw.task import TaskError
    from evalfw.workspace import WorkspaceError

    harness = model = None
    try:
        if not args.no_llm:
            harness = get_harness("cursor")
            harness.preflight()  # fail before the tests run, not after
            model = ModelSpec.parse(args.model, args.model_param)
        if args.jira_file is not None and not args.jira_file.expanduser().is_file():
            raise ValueError(f"--jira-file {args.jira_file} does not exist")
        if args.setup_patch is not None and not args.setup_patch.expanduser().is_file():
            raise ValueError(f"--setup-patch {args.setup_patch} does not exist")
        mined = from_change(
            source=(args.workspace or Path.cwd()).expanduser().resolve(),
            spec=args.change,
            out_dir=args.out,
            jira=args.jira,
            jira_file=args.jira_file,
            test_globs=args.test_glob,
            runs=args.runs,
            python=args.python,
            test_args=args.test_args,
            test_timeout_s=args.test_timeout,
            setup_patch=args.setup_patch,
            workdir=args.workdir,
            environment=args.environment,
            granularity=args.granularity,
            audit=args.audit,
            harness=harness,
            model=model,
            llm_timeout_s=args.timeout * 60,
            validate=not args.no_validate,
        )
    except (HarnessError, ValueError, WorkspaceError, TaskError) as e:  # MineError, ProfileError are ValueErrors
        print(f"error: {e}", file=sys.stderr)
        return 2
    print("\n".join(mined.summary))
    return 0 if mined.validated_ok is not False and mined.audit_ok is not False else 1


def _cmd_audit(args: argparse.Namespace) -> int:
    from evalfw.audit import AuditError, audit_task, load_variants
    from evalfw.task import TaskError, load_task
    from evalfw.workspace import WorkspaceError

    try:
        task = load_task(args.task_dir)
        harness = model = None
        if args.regenerate or not load_variants(task):
            harness = get_harness("cursor")
            harness.preflight()
            model = ModelSpec.parse(args.model, args.model_param)
        result = audit_task(task, (args.workspace or Path.cwd()).expanduser().resolve(), harness=harness, model=model,
                            regenerate=args.regenerate, n_wrong=args.wrong, n_correct=args.correct,
                            timeout_s=args.timeout * 60)
    except (AuditError, HarnessError, TaskError, WorkspaceError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print("\n".join(result.summary))
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    load_env_file()
    args = _build_parser().parse_args(argv)
    if args.command == "models":
        return _cmd_models(args)
    if args.command == "task":
        return _cmd_task(args)
    return _cmd_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
