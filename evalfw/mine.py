"""`evalfw task from-change`: a draft task from a merged change, the way SWE-bench builds its tasks.

    evalfw task from-change <commit | BASE..TIP> -o <task-dir> [--jira KEY] [--jira-file issue.md]

1. Resolve the change: one commit (its first parent is the base; merge commits are refused) or a
   range ``BASE..TIP``. The change must not be reachable from the base. The base's recent history
   is searched for the change itself, its exact revert and commits naming the Jira key: the agent
   could find the answer there with ``git log``.
2. Split the diff by path. Files matching the test globs are the change's tests: their
   post-change contents go to ``verify/``. Everything else is ``reference.patch``.
3. Run each test file the change added or edited ``runs`` times in two states: the base with the
   tests in place, and the base with the reference applied (tests again in place). The tests run
   exactly as the generated ``tests`` checks (with ``copy``) will run them:

   - fails before and passes after, every time: a check leaf (FAIL_TO_PASS);
   - passes before and after: a regression guard (PASS_TO_PASS) with a prerequisite on the core leaves;
   - anything else (flaky, fails after, never passes, cannot run): dropped and listed in REVIEW.md.

4. Interface screen: tests that use names the fix introduces (functions, classes, flags,
   constants, new modules that do not exist at the base) are flagged. They fail correct fixes that
   chose other names.
5. An LLM, read-only in a clone of the base, drafts the prompt from the commit message(s) and the
   Jira text, then the judge-graded rest of the rubric around the fixed check leaves. A leak
   screen flags prompt sentences that share new names or 6-word phrases with the fix. With
   ``--no-llm`` the prompt is the commit message, marked for rewriting.
6. Writes the task (task.json, prompt.md, expected.md, rubric.json with ``"draft": true``,
   reference.patch, verify/, REVIEW.md) and runs ``evalfw task validate`` on it.

The source repository is only read.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from evalfw import checks as checksmod
from evalfw import workspace as wsmod
from evalfw.checks import CheckResult
from evalfw.rubric import HOUSE_STANDARDS, NODE_TYPES, Node, parse_rubric
from evalfw.task import (EXPECTED, PROMPT, REFERENCE, REVIEW, RUBRIC, SETUP_PATCH, TASK_JSON, TASK_SCHEMA, VERIFY,
                         load_task)
from evalfw.util import log, slugify, truncate, write_json, write_text

DEFAULT_TEST_GLOBS = ("test_*.py", "*_test.py", "tests/**", "src/test/**", "*_test.go", "*Test.java", "*.spec.ts")
DEFAULT_RUNS = 3
WORK_ROOT = Path("~/.evalfw/from-change")
LLM_DIFF_CHARS = 60_000
PHRASE_WORDS = 6

F2P, P2P, DROPPED = "fail_to_pass", "pass_to_pass", "dropped"


class MineError(ValueError):
    pass


def _git(args: list[str], cwd: Path, **kw: Any) -> Any:
    return wsmod.git(args, cwd, **kw)


def _out(args: list[str], cwd: Path) -> str:
    return _git(args, cwd).stdout.strip()


# --- 1. the change ------------------------------------------------------------------------------------


@dataclass
class Change:
    top: Path  # the source repository
    workdir: str  # the agent's directory, relative to top ("" is the root)
    base: str
    tip: str
    commits: list[str]  # oldest first
    spec: str
    remote: str | None = None
    source: Path | None = None  # the user's repository, when ``top`` is a private overlay (Gerrit changes)
    gerrit: str | None = None  # the Gerrit change and patchset it came from
    warnings: list[str] = field(default_factory=list)

    @property
    def repo(self) -> Path:
        """The user's repository: what later runs pass as --workspace."""
        return self.source or self.top

    def messages(self) -> str:
        """Every commit message of the change, oldest first."""
        out = []
        for c in self.commits:
            out.append(f"commit {c[:12]}\n\n" + _out(["log", "-1", "--format=%B", c], self.top).strip())
        return "\n\n".join(out)

    def subject(self) -> str:
        return _out(["log", "-1", "--format=%s", self.commits[-1]], self.top)


def _rev(top: Path, ref: str) -> str:
    proc = _git(["rev-parse", "-q", "--verify", f"{ref}^{{commit}}"], top, check=False)
    if proc.returncode != 0:
        raise MineError(f"{ref!r} is not a commit in {top}")
    return proc.stdout.strip()


def _is_ancestor(top: Path, a: str, b: str) -> bool:
    return _git(["merge-base", "--is-ancestor", a, b], top, check=False).returncode == 0


def resolve_change(source: Path, spec: str, workdir: str | None = None) -> Change:
    """The change named by ``spec`` (a commit or ``BASE..TIP``) in the repo at ``source``.

    ``workdir`` defaults to where ``source`` points inside the repo."""
    top, subdir, _, _ = wsmod.resolve_repo(source)
    spec = spec.strip()
    wd = subdir if workdir is None else workdir
    wd = "" if wd in (".", "") else wd.strip("/")
    ref = parse_gerrit(spec, top)
    if ref is not None:
        return resolve_gerrit(top, ref, spec, wd)
    if "..." in spec:
        raise MineError("use BASE..TIP (two dots) for a range")
    if ".." in spec:
        a, b = spec.split("..", 1)
        base, tip = _rev(top, a or "HEAD"), _rev(top, b or "HEAD")
        if not _is_ancestor(top, base, tip):
            raise MineError(f"{a} is not an ancestor of {b}: a range must start at a commit the change is built on")
        commits = _out(["rev-list", "--reverse", f"{base}..{tip}"], top).split()
        if not commits:
            raise MineError(f"the range {spec} holds no commits")
    else:
        tip = _rev(top, spec)
        parents = _out(["rev-list", "--parents", "-n", "1", tip], top).split()[1:]
        if not parents:
            raise MineError(f"{spec} is a root commit: there is no base to start from")
        if len(parents) > 1:
            raise MineError(f"{spec} is a merge commit. Pass the range it merged instead, for example "
                            f"`{tip[:12]}^1..{tip[:12]}`")
        base, commits = parents[0], [tip]
    if _is_ancestor(top, tip, base):
        raise MineError("the change is reachable from its base, so the agent could read it from the history")
    remotes = _out(["remote"], top).split()
    remote = None
    if remotes:
        name = "origin" if "origin" in remotes else remotes[0]
        remote = _git(["remote", "get-url", name], top, check=False).stdout.strip() or None
    return Change(top=top, workdir=wd, base=base, tip=tip, commits=commits, spec=spec, remote=remote)


# --- Gerrit changes -------------------------------------------------------------------------------------

GERRIT_CACHE = Path("~/.cache/evalfw/gerrit")
_GERRIT_URL = re.compile(r"^(?P<scheme>https?)://(?P<host>[^/]+)(?P<prefix>/.*?)?/(?:#/)?c/(?:(?P<project>.+?)/\+/)?"
                         r"(?P<num>\d+)(?:/(?P<ps>\d+))?/?(?:[?#].*)?$")
_GERRIT_NUM = re.compile(r"^(?P<prefix>gerrit:)?(?P<num>\d+)(?:/(?P<ps>\d+))?$")


@dataclass
class GerritRef:
    number: int
    patchset: int | None = None
    host: str | None = None  # from a URL
    project: str | None = None
    web: str | None = None  # https://host[/prefix]


def parse_gerrit(spec: str, top: Path) -> GerritRef | None:
    """A Gerrit change in ``spec``: a URL, ``gerrit:N[/PS]``, or a number that is not a commit id."""
    m = _GERRIT_URL.match(spec)
    if m:
        web = f"{m['scheme']}://{m['host']}{m['prefix'] or ''}"
        return GerritRef(int(m["num"]), int(m["ps"]) if m["ps"] else None, m["host"], m["project"], web)
    m = _GERRIT_NUM.match(spec)
    if not m:
        return None
    if not m["prefix"] and not m["ps"]:
        is_commit = _git(["rev-parse", "-q", "--verify", f"{spec}^{{commit}}"], top, check=False).returncode == 0
        if is_commit:
            if len(spec) >= 7:
                return None  # a commit id that happens to be all digits
            raise MineError(f"{spec} is both a commit id prefix and a possible Gerrit change number: write "
                            f"gerrit:{spec} or the full commit id")
    return GerritRef(int(m["num"]), int(m["ps"]) if m["ps"] else None)


def _net_git(args: list[str], cwd: Path, config: Path | None = None, timeout: float = 900) -> str:
    """git against a remote server: no password prompts; ``config`` (the user's repo config) is included."""
    inc = ["-c", f"include.path={config}"] if config else []
    try:
        proc = subprocess.run(["git", *inc, *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise MineError(f"git {' '.join(args[:2])} timed out after {timeout:.0f}s") from None
    if proc.returncode != 0:
        raise MineError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()}")
    return proc.stdout


def _gerrit_remote(top: Path, ref: GerritRef) -> str:
    """The URL to fetch the change from: a remote of the user's repo on the change's host, else origin."""
    remotes = {}
    for name in _out(["remote"], top).split():
        remotes[name] = _git(["remote", "get-url", name], top, check=False).stdout.strip()
    if ref.host:
        hits = [u for u in remotes.values() if ref.host in u and (not ref.project or u.rstrip("/").removesuffix(".git")
                                                                     .endswith("/" + ref.project))]
        if hits:
            return hits[0]
        if not ref.project:
            raise MineError(f"no remote of {top} is on {ref.host}, and the URL names no project")
        return f"{ref.web}/{ref.project}"
    if "origin" in remotes:
        return remotes["origin"]
    if len(remotes) == 1:
        return next(iter(remotes.values()))
    raise MineError(f"{top} has no 'origin' remote to fetch Gerrit change {ref.number} from: pass the change URL")


def _overlay(top: Path) -> Path:
    """A private repository that borrows the user's objects (git alternates) and holds fetched patchsets, so the
    user's repository is never written to."""
    import hashlib

    path = GERRIT_CACHE.expanduser() / f"{slugify(top.name)}-{hashlib.sha256(str(top).encode()).hexdigest()[:8]}"
    common = Path(_out(["rev-parse", "--git-common-dir"], top))
    objects = (common if common.is_absolute() else top / common).resolve() / "objects"
    if not (path / ".git").is_dir():
        path.mkdir(parents=True, exist_ok=True)
        _git(["init", "-q", str(path)], path.parent)
    write_text(path / ".git" / "objects" / "info" / "alternates", f"{objects}\n")
    return path


def resolve_gerrit(top: Path, ref: GerritRef, spec: str, workdir: str) -> Change:
    url = _gerrit_remote(top, ref)
    config = Path(_out(["rev-parse", "--git-dir"], top))
    config = (config if config.is_absolute() else top / config) / "config"
    prefix = f"refs/changes/{ref.number % 100:02d}/{ref.number}/"
    log(f"Gerrit change {ref.number}: listing patchsets on {url}", tag="from-change")
    listing = _net_git(["ls-remote", url, prefix + "*"], top, config)
    patchsets = {}
    for line in listing.splitlines():
        sha, _, name = line.partition("\t")
        if name.startswith(prefix) and name[len(prefix):].isdigit():
            patchsets[int(name[len(prefix):])] = sha
    if not patchsets:
        raise MineError(f"Gerrit change {ref.number} was not found on {url} (or you have no access to it)")
    latest = max(patchsets)
    ps = ref.patchset or latest
    if ps not in patchsets:
        raise MineError(f"change {ref.number} has no patchset {ps} (it has 1..{latest})")
    overlay = _overlay(top)
    wanted = [ps] + ([ps - 1] if ps - 1 in patchsets else [])
    log(f"fetching patchset(s) {', '.join(map(str, wanted))} into {overlay}", tag="from-change")
    _net_git(["fetch", "-q", "--no-tags", url,
              *[f"+{prefix}{n}:refs/evalfw/gerrit/{ref.number}/{n}" for n in wanted]], overlay, config)
    tip = patchsets[ps]
    parents = _out(["rev-list", "--parents", "-n", "1", tip], overlay).split()[1:]
    if len(parents) != 1:
        raise MineError(f"patchset {ps} of change {ref.number} is a merge or root commit")
    base = parents[0]
    if _git(["cat-file", "-e", f"{base}^{{commit}}"], top, check=False).returncode != 0:
        raise MineError(f"the base of patchset {ps} ({base[:12]}) is not in {top}, so later runs could not start there. "
                        f"Fetch the change's target branch into {top} first")
    _git(["update-ref", "HEAD", tip], overlay)  # the overlay needs a commit to be cloned from
    warnings = []
    if ps - 1 in patchsets:
        prev = patchsets[ps - 1]
        here = _patch_ids(_git(["diff", base, tip], overlay, binary=True).stdout, overlay)
        before = _patch_ids(_git(["diff", f"{prev}^", prev], overlay, binary=True).stdout, overlay)
        if here and before and here[0][0] != before[0][0]:
            warnings.append(f"patchset {ps} differs from patchset {ps - 1} (if {ps} was made on submit, by a rebase, "
                            f"check that it matches what was reviewed; pass {ref.number}/{ps - 1} to use the earlier one)")
    web = ref.web or url.removesuffix(".git").rsplit("/", 1)[0]
    project = ref.project or url.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]
    gerrit = f"{web}/c/{project}/+/{ref.number}/{ps}"
    return Change(top=overlay, workdir=workdir, base=base, tip=tip, commits=[tip], spec=spec, remote=url,
                  source=top, gerrit=gerrit, warnings=warnings)


def _patch_ids(diff: bytes, top: Path) -> list[tuple[str, str]]:
    if not diff.strip():
        return []
    out = _git(["patch-id", "--stable"], top, input=diff, binary=True).stdout.decode(errors="replace")
    return [tuple(line.split()[:2]) for line in out.splitlines() if len(line.split()) >= 2]  # type: ignore[misc]


def history_warnings(ch: Change, depth: int = wsmod.DEFAULT_HISTORY_DEPTH, jira: str | None = None) -> list[str]:
    """Ways the agent could find the answer in the history it is given (the base's last ``depth`` commits)."""
    warnings = []
    fwd = _patch_ids(_git(["diff", ch.base, ch.tip], ch.top, binary=True).stdout, ch.top)
    rev = _patch_ids(_git(["diff", ch.tip, ch.base], ch.top, binary=True).stdout, ch.top)
    history = _git(["log", "-p", "--no-merges", f"-n{depth}", "--format=commit %H", ch.base], ch.top,
                   binary=True).stdout
    for pid, commit in _patch_ids(history, ch.top):
        if rev and pid == rev[0][0]:
            warnings.append(f"commit {commit[:12]} in the base's history is the exact reverse of this change: the agent "
                            "could revert it to get the fix. Consider a base before that commit")
        elif fwd and pid == fwd[0][0]:
            warnings.append(f"commit {commit[:12]} in the base's history makes this same change (it was applied before "
                            "and later undone): the agent could find it in `git log`")
    if jira:
        hits = _out(["log", f"-n{depth}", "-i", "--fixed-strings", f"--grep={jira}", "--format=%h %s", ch.base], ch.top)
        if hits:
            warnings.append(f"commits in the base's recent history mention {jira} (an earlier attempt or a partial fix "
                            "the agent can read): " + "; ".join(hits.splitlines()[:5]))
    return warnings


# --- 2. split the diff --------------------------------------------------------------------------------


def is_test_path(path: str, globs: list[str] | tuple[str, ...]) -> bool:
    """Whether a repo path is a test file. A glob without '/' matches the file name; ``dir/**`` matches
    anything below a directory of that name (at any depth); other globs match the path, or its tail."""
    name = path.rsplit("/", 1)[-1]
    for g in globs:
        if g.endswith("/**"):
            d = g[:-3].strip("/")
            if ("/" + path).find("/" + d + "/") >= 0:
                return True
        elif "/" in g:
            if fnmatch.fnmatch(path, g) or fnmatch.fnmatch(path, "*/" + g):
                return True
        elif fnmatch.fnmatch(name, g):
            return True
    return False


@dataclass
class FileChange:
    status: str  # A (added), M (modified), D (deleted), T (type change)
    path: str  # relative to the repo root
    rel: str  # relative to the task's workdir
    test: bool


def split_change(ch: Change, globs: list[str] | tuple[str, ...]) -> list[FileChange]:
    raw = _git(["diff", "--name-status", "--no-renames", "-z", ch.base, ch.tip], ch.top).stdout.split("\0")
    files, outside = [], []
    prefix = ch.workdir + "/" if ch.workdir else ""
    for status, path in zip(raw[0::2], raw[1::2]):
        if not status:
            continue
        if prefix and not path.startswith(prefix):
            outside.append(path)
            continue
        rel = path[len(prefix):]
        files.append(FileChange(status[:1], path, rel, is_test_path(rel, globs)))
    if outside:
        raise MineError(f"the change touches files outside the task's directory {ch.workdir}/: "
                        + ", ".join(outside[:5]) + (" ..." if len(outside) > 5 else "")
                        + ". Run from the repository root (or pass --workdir)")
    if not files:
        raise MineError("the change is empty")
    return files


def reference_patch(ch: Change, files: list[FileChange]) -> bytes:
    paths = [f.path for f in files if not f.test]
    if not paths:
        raise MineError("every file of the change is a test file: there is no fix to make. Check --test-glob")
    relative = [f"--relative={ch.workdir}"] if ch.workdir else []
    return _git(["diff", "--binary", "--no-renames", *relative, ch.base, ch.tip, "--", *paths], ch.top,
                binary=True).stdout


def _blob(ch: Change, path: str) -> bytes:
    return _git(["cat-file", "blob", f"{ch.tip}:{path}"], ch.top, binary=True).stdout


# --- 3. test files to checks ---------------------------------------------------------------------------


@dataclass
class Case:
    """One test in a test file, from per-test results (JUnit XML, `go test -json`, a runner's report)."""

    selector: str  # what a `tests` check accepts, e.g. tests/test_x.py::TestX::test_y, FooTest#bar
    label: str  # short name for tables, e.g. TestX::test_y
    before: list[str] = field(default_factory=list)  # per run: met | not_met | skipped | unverifiable
    after: list[str] = field(default_factory=list)
    outcome: str = ""
    reason: str = ""
    criterion: str = ""
    leaf: str = ""


@dataclass
class Candidate:
    """A test file the change added or edited, and how it ran before and after the change."""

    id: str
    rel: str  # test file, relative to the workdir
    framework: str
    check: dict[str, Any]
    before: list[CheckResult] = field(default_factory=list)
    after: list[CheckResult] = field(default_factory=list)
    before_cases: list[dict[str, str] | None] = field(default_factory=list)  # per run
    after_cases: list[dict[str, str] | None] = field(default_factory=list)
    outcome: str = ""  # file level
    reason: str = ""
    cases: list[Case] | None = None  # None: no per-test results, the file is one unit
    names: list[str] = field(default_factory=list)  # names the fix introduces that the test uses
    leaf: str = ""  # the rubric leaf the whole file became, if any

    def units(self) -> list[Any]:
        """What was classified: its cases, or the file itself."""
        return list(self.cases) if self.cases is not None else [self]


_JAVA_TEST_RE = re.compile(r"^(Test\w*|\w+(Test|Tests|TestCase))\.java$")


def _ancestors(rel_dir: str) -> list[str]:
    """``a/b/c`` -> ``["a/b/c", "a/b", "a", ""]``."""
    parts = [p for p in rel_dir.split("/") if p]
    return ["/".join(parts[:i]) for i in range(len(parts), -1, -1)]


def _join(d: str, name: str) -> str:
    return f"{d}/{name}" if d else name


def check_for_test_file(rel: str, exists: Callable[[str], bool], *, python: str | None = None,
                        args: str | None = None, timeout_s: float | None = None,
                        runner: bool = False) -> tuple[str, dict[str, Any]] | None:
    """(framework, ``tests`` check) that runs one test file, or None if no supported framework runs it.

    ``rel`` is relative to the workdir; ``exists(path)`` says whether a file exists there after the change.
    ``runner``: run it through the environment profile's test runner (``"runner": "environment"``)."""
    name = rel.rsplit("/", 1)[-1]
    rel_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
    check: dict[str, Any]
    extra: list[str] = []
    if rel.endswith(".py") and (fnmatch.fnmatch(name, "test_*.py") or fnmatch.fnmatch(name, "*_test.py")):
        framework, check = "python", {"tests": rel}
        if python and not runner:
            check["python"] = python
    elif rel.endswith(".java") and "/src/test/" in "/" + rel and _JAVA_TEST_RE.match(name):
        cls = name[:-5]
        ups = _ancestors(rel_dir)
        module = next((d for d in ups if exists(_join(d, "pom.xml")) or exists(_join(d, "build.gradle"))
                       or exists(_join(d, "build.gradle.kts"))), None)
        if module is None:
            return None
        if exists(_join(module, "pom.xml")):
            framework = "maven"
            root = [d for d in _ancestors(module) if exists(_join(d, "pom.xml"))][-1]  # the top-most build
            check = {"tests": cls, "framework": "maven"}
            if root:
                check["cwd"] = root
            if module != root:
                extra.append(f"-pl {module[len(root) + 1:] if root else module} -am")
        else:
            framework = "gradle"
            check = {"tests": cls, "framework": "gradle"}
            if module:
                check["cwd"] = module
    elif name.endswith("_test.go"):
        modroot = next((d for d in _ancestors(rel_dir) if exists(_join(d, "go.mod"))), None)
        if modroot is None:
            return None
        pkg = rel_dir[len(modroot):].strip("/") if modroot else rel_dir
        framework = "go"
        check = {"tests": "./" + pkg if pkg else ".", "framework": "go"}
        if modroot:
            check["cwd"] = modroot
        extra.append("-count=1")  # no cached results: each run must really run
    else:
        return None
    if args:
        extra.append(args)
    if extra:
        check["args"] = " ".join(extra)
    if timeout_s:
        check["timeout_s"] = timeout_s
    if runner:
        check["runner"] = "environment"
    return framework, check


def classify(before: list[str], after: list[str]) -> tuple[str, str]:
    """(outcome, reason) from the statuses of every run before and after the change."""
    def fmt(statuses: list[str]) -> str:
        return ", ".join({"met": "pass", "not_met": "fail"}.get(s, s) for s in statuses)

    if "unverifiable" in before + after:
        return DROPPED, f"could not run (environment problem): before {fmt(before)}; after {fmt(after)}"
    if "skipped" in before + after:
        return DROPPED, f"skipped: before {fmt(before)}; after {fmt(after)}"
    if len(set(before)) > 1 or len(set(after)) > 1:
        return DROPPED, f"flaky: before {fmt(before)}; after {fmt(after)}"
    b, a = before[0], after[0]
    if b == "not_met" and a == "met":
        return F2P, "fails before the change and passes after it"
    if b == "met" and a == "met":
        return P2P, "passes before and after the change"
    if b == "not_met" and a == "not_met":
        return DROPPED, ("fails before and after the change: usually the environment (a dependency, a build step "
                         "or a test runner this repository needs); see the log")
    return DROPPED, "passes before the change and fails after it"


def run_states(ch: Change, pin: wsmod.Pin, cands: list[Candidate], verify: Path, reference: Path, runs: int,
               work: Path, extra_env: dict[str, str] | None = None) -> None:
    """Run every candidate ``runs`` times on the base and on the base + reference (tests copied in by each check),
    recording per-test results where the framework gives them."""
    for state, patch in (("before", None), ("after", reference)):
        ws = wsmod.prepare(ch.top, work / f"{state}-ws", pin=pin, history_depth=1)
        try:
            if patch is not None:
                wsmod.apply_patch(ws.agent_cwd, patch)
            wsmod.capture_changes(ws, work / f"{state}-evidence")  # a result commit, so restore_result works
            env = checksmod.check_env(verify_dir=verify, workspace=ws.agent_cwd, worktree=ws.path, baseline=ws.baseline,
                                      extra=extra_env)
            for i in range(runs):
                for c in cands:
                    log(f"{state} the change, run {i + 1}/{runs}: {c.rel}", tag="from-change")
                    node = Node(id=c.id, criterion=c.rel, check=c.check)
                    res, cases = checksmod.run_test_cases(node, cwd=ws.agent_cwd, env=env,
                                                          log_dir=work / "logs" / state / f"run{i + 1}",
                                                          report_dir=work / "reports" / state / f"run{i + 1}")
                    getattr(c, state).append(res)
                    getattr(c, f"{state}_cases").append(cases)
                    wsmod.restore_result(ws)  # files a test left behind must not reach the next run
        finally:
            wsmod.cleanup(ws)


_CASE_STATUS = {"passed": "met", "failed": "not_met", "skipped": "skipped"}


def _case_label(c: Candidate, selector: str) -> str:
    if selector.startswith(c.rel + "::"):
        return selector[len(c.rel) + 2:]
    if c.framework == "go":
        return selector.split(":", 1)[-1].strip("^$")
    if c.framework == "gradle":
        return ".".join(selector.split(".")[-2:])
    return selector


def _humanize(name: str) -> str:
    name = re.sub(r"\[.*\]$", "", name.split("::")[-1].split("#")[-1].split(".")[-1])
    name = re.sub(r"^(test_?|Test_?)", "", name)
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name).replace("_", " ").split()
    text = " ".join(words).lower()
    return text[:1].upper() + text[1:] if text else name


def python_docstrings(text: str) -> dict[str, str]:
    """First docstring line of each test function, keyed ``func`` or ``Class::func``."""
    import ast

    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return {}
    out: dict[str, str] = {}

    def visit(nodes: list[Any], prefix: str) -> None:
        for n in nodes:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                doc = ast.get_docstring(n)
                if doc:
                    out[prefix + n.name] = doc.strip().splitlines()[0].strip()
            elif isinstance(n, ast.ClassDef):
                visit(n.body, prefix + n.name + "::")

    visit(tree.body, "")
    return out


def resolve_cases(c: Candidate, test_text: str) -> None:
    """Classify each test of ``c`` from its per-test results, when every run after the change has them."""
    if not c.after_cases or any(cs is None for cs in c.after_cases):
        return
    if any(r.status == "unverifiable" for r in c.before + c.after):
        return  # the file-level outcome already says the environment is broken
    selectors: list[str] = []
    for cs in c.after_cases:
        selectors += [k for k in cs if k not in selectors]  # type: ignore[union-attr]
    if c.framework == "go":  # a package's tests: keep the ones this file defines
        defined = set(re.findall(r"^func (Test\w+)\(", test_text, re.M))
        selectors = [k for k in selectors if k.split(":", 1)[-1].strip("^$") in defined]
    if not selectors:
        return
    docs = python_docstrings(test_text) if c.rel.endswith(".py") else {}

    def status(res: CheckResult, cases: dict[str, str] | None, key: str) -> str:
        if cases is None:
            return "not_met"  # the run produced no per-test results: it failed before any test ran
        return _CASE_STATUS.get(cases.get(key, ""), "not_met")

    c.cases = []
    for key in selectors:
        label = _case_label(c, key)
        case = Case(selector=key, label=label,
                    before=[status(r, cs, key) for r, cs in zip(c.before, c.before_cases)],
                    after=[status(r, cs, key) for r, cs in zip(c.after, c.after_cases)])
        case.outcome, case.reason = classify(case.before, case.after)
        doc = docs.get(re.sub(r"\[.*\]$", "", label))
        case.criterion = f"{doc or _humanize(label)} (`{label}`)"
        c.cases.append(case)


# --- 4. names the fix introduces ------------------------------------------------------------------------

_NAME_PATTERNS = [
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)"),
    re.compile(r"\b(?:class|interface|enum|record|struct|trait|type)\s+([A-Za-z_]\w*)"),
    re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"),
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_]\w*)"),
    re.compile(r"^\s*(?:(?:public|protected|private|static|final|abstract|synchronized|default)\s+)+"
               r"[\w<>\[\],.? ]+?\s+([A-Za-z_]\w*)\s*\("),
    re.compile(r"^\s*(?:(?:public|protected|private|static|final|const|var|let)\s+)*(?:[\w<>\[\]]+\s+)?"
               r"([A-Z][A-Z0-9]*_[A-Z0-9_]+|[A-Z]{4,})\s*[:=]"),
]
_FLAG_RE = re.compile(r"(?<![\w-])(--[a-z][a-z0-9]*(?:[-_][a-z0-9]+)+)")
_STOP = {"main", "test", "tests", "self", "init", "name", "value", "data", "none", "true", "false", "setup",
         "teardown", "string", "list", "dict", "object", "type", "class", "return", "result"}
_SOURCE_EXT = (".py", ".java", ".go", ".ts", ".js", ".kt", ".scala", ".rb", ".cc", ".cpp", ".c", ".h", ".rs")


def added_lines(patch: str) -> list[str]:
    return [line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++")]


def candidate_names(lines: list[str], new_files: list[str]) -> set[str]:
    """Definitions, flags and constants on added lines, and the module names of new source files."""
    names: set[str] = set()
    for line in lines:
        for pat in _NAME_PATTERNS:
            m = pat.search(line)
            if m:
                names.add(m.group(1))
        names.update(_FLAG_RE.findall(line))
    for path in new_files:
        stem, dot, ext = path.rsplit("/", 1)[-1].rpartition(".")
        if dot and "." + ext in _SOURCE_EXT:
            names.add(stem)
    return {n for n in names if len(n) >= 4 and n.lower() not in _STOP and not n.startswith("__")}


def _present_at(top: Path, commit: str, names: list[str], *, word: bool) -> set[str]:
    found: set[str] = set()
    for i in range(0, len(names), 100):
        chunk = names[i:i + 100]
        args = ["grep", "-o", "-h", "-I", "-F", *(["-w"] if word else [])]
        for n in chunk:
            args += ["-e", n]
        proc = _git([*args, commit, "--"], top, check=False)
        if proc.returncode not in (0, 1):
            raise MineError(f"git grep failed: {proc.stderr.strip()}")
        found.update(line.strip() for line in proc.stdout.splitlines())
    return found


def new_names(ch: Change, ref_text: str, files: list[FileChange]) -> list[str]:
    """Names the fix introduces: candidate names from the reference that do not occur at the base."""
    cands = candidate_names(added_lines(ref_text), [f.rel for f in files if f.status == "A" and not f.test])
    ids = sorted(n for n in cands if not n.startswith("--"))
    flags = sorted(n for n in cands if n.startswith("--"))
    present = _present_at(ch.top, ch.base, ids, word=True) | _present_at(ch.top, ch.base, flags, word=False)
    return sorted(cands - present)


def _uses(text: str, name: str) -> bool:
    if name.startswith("--"):
        return name in text
    return re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", text) is not None


def names_used(text: str, names: list[str]) -> list[str]:
    return [n for n in names if _uses(text, n)]


# --- 5. leak screen -------------------------------------------------------------------------------------


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]+", text.lower())


def leak_screen(prompt: str, names: list[str], fix_lines: list[str], *,
                stated: set[str] | None = None) -> list[dict[str, Any]]:
    """Prompt sentences that share a name the fix introduces, or a phrase of 6+ words, with the fix's added lines.

    Names in ``stated`` (deliberately part of the required interface) are reported as such."""
    words = _words(" ".join(fix_lines))
    grams = {tuple(words[i:i + PHRASE_WORDS]) for i in range(len(words) - PHRASE_WORDS + 1)}
    stated = stated or set()
    findings = []
    for raw in re.split(r"(?<=[.!?])\s+|\n+", prompt):
        sentence = raw.strip().lstrip("-*#> ").strip()
        if not sentence:
            continue
        hits = names_used(sentence, names)
        w = _words(sentence)
        starts = [i for i in range(len(w) - PHRASE_WORDS + 1) if tuple(w[i:i + PHRASE_WORDS]) in grams]
        phrases, span = [], None
        for i in starts:  # merge overlapping 6-word windows into the longest shared phrase
            if span and i <= span[1]:
                span[1] = i + PHRASE_WORDS
            else:
                if span:
                    phrases.append(" ".join(w[span[0]:span[1]]))
                span = [i, i + PHRASE_WORDS]
        if span:
            phrases.append(" ".join(w[span[0]:span[1]]))
        if hits or phrases:
            findings.append({"sentence": sentence, "names": [n for n in hits if n not in stated],
                             "stated": [n for n in hits if n in stated], "phrases": phrases})
    return [f for f in findings if f["names"] or f["phrases"] or f["stated"]]


# --- the rubric's fixed part ----------------------------------------------------------------------------


CASE_FRAMEWORKS = ("python", "go")  # granularity "auto": one leaf per test for these (cheap to run one by one)


def _with_tests(c: Candidate, tests: Any, baseline: str) -> dict[str, Any]:
    return {**c.check, "tests": tests, "baseline": baseline}


def _selection(c: Candidate, units: list[Case]) -> Any:
    """The `tests` value that runs exactly ``units``: the whole file when they are all its tests."""
    if c.cases is None or len(units) == len(c.cases):
        return c.check["tests"]
    return units[0].selector if len(units) == 1 else [u.selector for u in units]


def fixed_requirements(cands: list[Candidate], granularity: str = "auto") -> list[dict[str, Any]]:
    """Check leaves from the change's tests.

    R1 (FAIL_TO_PASS): one leaf per test (granularity "case") or per test file ("file"; "auto" picks per
    framework), grouped by file. R2 (PASS_TO_PASS): one regression guard per file, prerequisite R1.
    Sets ``leaf`` on the candidates and cases that became leaves."""
    groups: list[tuple[Candidate, list[dict[str, Any]], list[Any]]] = []  # (file, leaves, the units of each leaf)
    guards: list[tuple[Candidate, dict[str, Any], list[Any]]] = []
    for c in cands:
        f2p = [u for u in c.units() if u.outcome == F2P]
        p2p = [u for u in c.units() if u.outcome == P2P]
        per_case = c.cases is not None and (granularity == "case" or
                                            (granularity == "auto" and c.framework in CASE_FRAMEWORKS))
        if f2p and per_case:
            groups.append((c, [{"criterion": u.criterion, "type": "behaves", "weight": 1,
                                "check": _with_tests(c, u.selector, "fail")} for u in f2p], [[u] for u in f2p]))
        elif f2p:
            what = f"the tests in `{c.rel}`" + ("" if c.cases is None or len(f2p) == len(c.cases)
                                                 else f" changed by the fix ({len(f2p)} of {len(c.cases)})")
            groups.append((c, [{"criterion": f"{what[0].upper() + what[1:]} pass (they fail before the change).",
                                "type": "behaves", "weight": 1,
                                "check": _with_tests(c, _selection(c, f2p), "fail")}], [f2p]))
        if p2p:
            what = f"the tests in `{c.rel}`" if c.cases is None or len(p2p) == len(c.cases) else \
                f"{len(p2p)} existing test(s) in `{c.rel}`"
            guards.append((c, {"criterion": f"{what[0].upper() + what[1:]} still pass.", "type": "behaves",
                               "weight": 1, "check": _with_tests(c, _selection(c, p2p), "pass")}, p2p))

    reqs: list[dict[str, Any]] = []
    if groups:
        def tag(units: list[Any], leaf_id: str) -> None:
            for u in units:
                u.leaf = leaf_id

        flat = len(groups) == 1
        if flat and len(groups[0][1]) == 1:
            c, leaves, units = groups[0]
            leaf = leaves[0]
            reqs.append({"id": "R1", **leaf, "weight": 3})
            tag(units[0], "R1")
        else:
            children = []
            for gi, (c, leaves, units) in enumerate(groups, 1):
                if flat:
                    for li, (leaf, us) in enumerate(zip(leaves, units), 1):
                        children.append({"id": f"R1.{li}", **leaf})
                        tag(us, f"R1.{li}")
                elif len(leaves) == 1:
                    children.append({"id": f"R1.{gi}", **leaves[0]})
                    tag(units[0], f"R1.{gi}")
                else:
                    sub = []
                    for li, (leaf, us) in enumerate(zip(leaves, units), 1):
                        sub.append({"id": f"R1.{gi}.{li}", **leaf})
                        tag(us, f"R1.{gi}.{li}")
                    children.append({"id": f"R1.{gi}", "criterion": f"The new or changed tests in `{c.rel}` pass.",
                                     "type": "behaves", "weight": len(leaves), "children": sub})
            reqs.append({"id": "R1", "criterion": "The behaviour the change's tests cover is implemented.",
                         "type": "behaves", "weight": 3, "children": children})
    prereq = {"prereqs": ["R1"]} if groups else {}
    gid = "R2" if groups else "R1"
    if len(guards) == 1:
        c, leaf, units = guards[0]
        reqs.append({"id": gid, **leaf, **prereq})
        for u in units:
            u.leaf = gid
    elif guards:
        children = []
        for i, (c, leaf, units) in enumerate(guards, 1):
            children.append({"id": f"{gid}.{i}", **leaf})
            for u in units:
                u.leaf = f"{gid}.{i}"
        reqs.append({"id": gid, "criterion": "Tests the change touched that already passed still pass.",
                     "type": "behaves", "weight": 1, **prereq, "children": children})
    return reqs


def _check_leaf_ids(reqs: list[dict[str, Any]]) -> list[str]:
    out = []
    for r in reqs:
        out += _check_leaf_ids(r.get("children") or []) if r.get("children") else ([r["id"]] if r.get("check") else [])
    return out


def assemble_rubric(title: str, fixed: list[dict[str, Any]], extra: list[dict[str, Any]],
                    criteria: dict[str, str] | None = None, preferences: list[dict[str, Any]] | None = None,
                    ) -> tuple[dict[str, Any], list[str]]:
    """The draft rubric: fixed check leaves (criteria may be reworded) plus judge-graded leaves.

    Returns (rubric, notes). Checks the drafter put on its own leaves are removed (noted)."""
    notes: list[str] = []
    fixed = json.loads(json.dumps(fixed))

    def reword(nodes: list[dict[str, Any]]) -> None:
        for n in nodes:
            text = (criteria or {}).get(n["id"])
            if isinstance(text, str) and text.strip():
                n["criterion"] = text.strip()
            reword(n.get("children") or [])

    def strip_checks(nodes: list[dict[str, Any]]) -> None:
        for n in nodes:
            if "check" in n:
                del n["check"]
                notes.append(f"{n.get('id')}: the drafter proposed a check; it was removed (only checks verified "
                             "against the base and the reference are kept)")
            strip_checks(n.get("children") or [])

    reword(fixed)
    extra = json.loads(json.dumps(extra or []))
    strip_checks(extra)
    raw: dict[str, Any] = {"schema": "evalfw.rubric/1", "title": title, "draft": True,
                           "requirements": fixed + extra}
    if preferences:
        raw["preferences"] = preferences
    if not raw["requirements"]:
        raw["requirements"] = [{"id": "R1", "type": "behaves", "weight": 1,
                                "criterion": "TODO: what a correct change does (no test of the change could be used as "
                                             "a check)"}]
        notes.append("no test of the change became a check: R1 is a placeholder for the author")
    return raw, notes


# --- LLM drafting ---------------------------------------------------------------------------------------


def _prompt_request(ch: Change, jira_text: str | None, ref_text: str, tests_text: str, names: list[str],
                    cwd: Path) -> str:
    blocks = [f"<commit_messages>\n{ch.messages()}\n</commit_messages>"]
    if jira_text:
        blocks.append(f"<jira_issue>\n{jira_text.strip()}\n</jira_issue>")
    blocks.append(f"<fix_diff>\n{truncate(ref_text, LLM_DIFF_CHARS)}\n</fix_diff>")
    if tests_text:
        blocks.append(f"<test_changes>\n{truncate(tests_text, LLM_DIFF_CHARS // 2)}\n</test_changes>")
    blocks.append("<names_the_fix_introduces>\n" + ("\n".join(names) or "(none found)") + "\n</names_the_fix_introduces>")
    return f"""\
You are turning a merged code change into a task for evaluating AI coding agents. An agent will start
from the commit before the change and must make the change itself, guided only by the task prompt you
write. Hidden copies of the change's tests then grade its work, and a judge grades the rest. You are in
a read-only copy of the repository at that starting commit: `{cwd}`. Look around if it helps; do NOT
modify anything.

{chr(10).join(blocks)}

# Write the task prompt

Write it like a good bug report or feature request from the issue's reporter:
- State the problem and the required, observable behaviour: what a user or caller sees today and what
  they should see. Give the concrete details a developer needs (inputs, error messages, configuration
  keys, the component affected, how to reproduce).
- Do not describe the fix. No root-cause explanation that points at the code to change, and no file,
  function, class or variable names that come from the fix. Names that already exist and that a
  reporter would know (the component, a command, a public API, the module that misbehaves) are fine.
- A test that uses a name the fix introduces (listed above) fails every correct fix that chose a
  different name. If such a name is part of the requirement (a new command-line flag, a public API
  that callers use), state it in the prompt as a required interface and list it in
  `interface_in_prompt`. Otherwise leave it out.
- If the change added or updated tests, ask for regression tests, the way the team would.
- Never mention hidden tests, the merged change, the commit, or that this is an evaluation.

Also write notes for the judge (`expected`, never shown to the agent), in markdown: the source (commit
ids), the root cause, what a good fix looks like, plausible partial or wrong fixes and why they fall
short, and acceptable alternative designs.

# Output

Respond with a single JSON object in a ```json fenced block, and nothing after it:

```
{{"title": "<short task title>",
  "prompt": "<the task prompt, markdown>",
  "expected": "<notes for the judge, markdown>",
  "interface_in_prompt": ["<names from the list above that the prompt states as required interface>"],
  "questions_for_author": ["<anything the author should decide or check>"]}}
```
"""


def _rubric_request(fixed: list[dict[str, Any]], next_id: int, core: str | None) -> str:
    house = "\n".join(f"- {h['id']}: {h['criterion']}" for h in HOUSE_STANDARDS)
    fixed_text = json.dumps(fixed, indent=1) if fixed else "(none: no test of the change could be used as a check)"
    prereq = (f"Constraint-style requirements (\"does not change the API\", \"stays in scope\") are met by an empty "
              f"change, so give them `\"prereqs\": [\"{core}\"]`." if core else
              "Give constraint-style requirements a prerequisite on the core requirement.")
    return f"""\
Now draft the grading rubric for this task. These requirements are fixed: they are deterministic checks
built from the change's own tests, verified to fail before the change and pass after it (or, with
"baseline": "pass", to pass both times):

<fixed_requirements>
{fixed_text}
</fixed_requirements>

Do not change their ids, structure or checks. You may reword their criteria so that each states the
behaviour its tests prove (read the test files in the change); put rewordings under `check_criteria`.

Add judge-graded requirements for what the tests cannot prove, such as: regression tests were added
for the new behaviour; the change is complete in every place that needs it (not only the cases the
tests cover); configuration, documentation or migrations the change needs; error handling. Rules:
- Each is atomic and traces back to something the task prompt asks for. Do not add a `check` to
  them: the judge grades them.
- Weights 1-5, relative to siblings. Allowed types: {", ".join(NODE_TYPES)}.
- {prereq}
- Use ids R{next_id}, R{next_id + 1}, ... Typically 2-5 requirements.
- Do not include these house standards (evalfw adds them to every task), and do not use ids H1..H5:
{house}
- Soft, nice-to-have criteria go under `preferences` (ids P1, P2, ...).

Respond with a single JSON object in a ```json fenced block, and nothing after it:

```
{{"check_criteria": {{"<fixed leaf id>": "<clearer criterion>"}},
  "requirements": [{{"id": "R{next_id}", "criterion": "...", "weight": 1-5, "type": "...", "prereqs": ["..."],
                    "notes": "<what the judge should look at>"}}],
  "preferences": [{{"id": "P1", "criterion": "..."}}],
  "questions_for_author": ["..."]}}
```
"""


@dataclass
class Drafts:
    title: str
    prompt: str
    expected: str
    rubric: dict[str, Any]
    interface_in_prompt: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # for REVIEW.md
    drafted_by: str = "no LLM (--no-llm)"


def plain_drafts(ch: Change, jira_text: str | None, fixed: list[dict[str, Any]]) -> Drafts:
    """Drafts without an LLM: the prompt is the commit message, to be rewritten by the author."""
    subject = ch.subject()
    prompt = ["<!-- DRAFT, written without an LLM from the Jira text and the commit message. A commit message",
              "     usually describes the fix: rewrite this as the problem and the required behaviour. -->", "",
              f"# {subject}", ""]
    if jira_text:
        prompt += [jira_text.strip(), ""]
    prompt += [ch.messages(), ""]
    rubric, notes = assemble_rubric(subject, fixed, [])
    return Drafts(title=subject, prompt="\n".join(prompt), expected=_expected_header(ch), rubric=rubric, notes=notes)


def _expected_header(ch: Change, body: str = "") -> str:
    commits = ", ".join(c[:12] for c in ch.commits)
    head = ["# Notes for the judge (never shown to the executor)", "",
            f"Source: merged change {commits} ({ch.subject()!r})" + (f" in {ch.remote}" if ch.remote else "") + ".",
            f"`{REFERENCE}` is the change without its tests; the tests are in `{VERIFY}/`.", ""]
    if body.strip():
        return "\n".join(head) + "\n" + body.strip() + "\n"
    return "\n".join(head + ["## Commit message(s)", "", ch.messages(), ""])


def llm_drafts(harness: Any, model: Any, ch: Change, pin: wsmod.Pin, jira_text: str | None, ref_text: str,
               tests_text: str, names: list[str], fixed: list[dict[str, Any]], core: str | None, work: Path,
               timeout_s: float) -> Drafts:
    from evalfw.harness.base import SessionConfig
    from evalfw.task_tools import ask_json

    ws = wsmod.prepare(ch.top, work / "draft-ws", pin=pin, history_depth=1)
    try:
        cfg = SessionConfig(role="task-drafter", cwd=ws.agent_cwd, model=model,
                            transcript_path=work / "draft-transcript.jsonl", read_only=True)

        def accept_prompt(obj: dict[str, Any]) -> dict[str, Any]:
            for key in ("title", "prompt", "expected"):
                if not isinstance(obj.get(key), str) or not obj[key].strip():
                    raise ValueError(f"'{key}' must be a non-empty string")
            return obj

        state: dict[str, Any] = {}

        def accept_rubric(obj: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
            reqs = obj.get("requirements") or []
            if not isinstance(reqs, list):
                raise ValueError("'requirements' must be a list")
            rubric, notes = assemble_rubric(state["title"], fixed, reqs, obj.get("check_criteria") or {},
                                            obj.get("preferences") or None)
            parse_rubric(rubric)  # raises RubricError (a ValueError) with every problem
            return rubric, notes + [str(q) for q in obj.get("questions_for_author") or []]

        log(f"drafting the prompt and rubric with {model.label()}", tag="from-change")
        with harness.open_session(cfg) as session:
            p, err = ask_json(session, _prompt_request(ch, jira_text, ref_text, tests_text, names, ws.agent_cwd),
                              timeout_s, accept_prompt, what="prompt")
            if p is None:
                raise MineError(f"the drafting agent did not produce a prompt: {err}")
            state["title"] = p["title"].strip()
            next_id = len(fixed) + 1
            r, err = ask_json(session, _rubric_request(fixed, next_id, core), timeout_s, accept_rubric, what="rubric")
            if r is None:
                raise MineError(f"the drafting agent did not produce a valid rubric: {err}")
    finally:
        wsmod.cleanup(ws)
    rubric, rubric_notes = r
    return Drafts(title=p["title"].strip(), prompt=p["prompt"].strip() + "\n",
                  expected=_expected_header(ch, p["expected"]), rubric=rubric,
                  interface_in_prompt=[str(n) for n in p.get("interface_in_prompt") or []],
                  questions=[str(q) for q in p.get("questions_for_author") or []] + rubric_notes,
                  drafted_by=model.label())


# --- REVIEW.md ------------------------------------------------------------------------------------------


def _runs(statuses: list[str]) -> str:
    if not statuses:
        return "not run"
    labels = [{"met": "pass", "not_met": "fail"}.get(x, x) for x in statuses]
    if len(set(labels)) == 1:
        return f"{labels[0]} ×{len(labels)}"
    return ", ".join(labels)


def _statuses(results: list[CheckResult]) -> list[str]:
    return [r.status for r in results]


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


_OUTCOME = {F2P: "check (FAIL_TO_PASS)", P2P: "regression guard (PASS_TO_PASS)", DROPPED: "dropped"}


@dataclass
class Mined:
    out_dir: Path
    work: Path
    summary: list[str]
    validated_ok: bool | None
    audit_ok: bool | None = None


def review_markdown(*, ch: Change, name: str, files: list[FileChange], ref_stat: str, cands: list[Candidate],
                    others: list[FileChange], drafts: Drafts, names: list[str], leaks: list[dict[str, Any]],
                    history: list[str], runs: int, jira: str | None, jira_text: str | None, work: Path,
                    warnings: list[str], environment: Any = None) -> str:
    units = [u for c in cands for u in c.units()]
    f2p = [u for u in units if u.outcome == F2P]
    L = [f"# Review: {name}", "",
         f"Drafted by `evalfw task from-change {ch.spec}` on {time.strftime('%Y-%m-%d %H:%M')}. Work through every "
         f"item, then delete this file and remove `\"draft\": true` from `{RUBRIC}`.", "",
         "## Source", "",
         "| | |", "|---|---|",
         f"| Repository | `{ch.repo}`" + (f" ({ch.remote})" if ch.remote else "") + " |",
         *([f"| Gerrit | {ch.gerrit} |"] if ch.gerrit else []),
         f"| Base | `{ch.base[:12]}`" + (" (parent of the change)" if len(ch.commits) == 1 else "") + " |",
         f"| Change | {', '.join(f'`{c[:12]}`' for c in ch.commits)}: {_cell(ch.subject())} |",
         f"| Agent's directory | `{ch.workdir or '.'}` |",
         *([f"| Environment | `{environment.name}` ({environment.path})"
            + (": tests run through its test runner" if environment.test_runner else "") + " |"] if environment else []),
         f"| Reference | {_cell(ref_stat)} → `{REFERENCE}` |",
         f"| Tests | {sum(1 for f in files if f.test and f.status != 'D')} test file(s) → `{VERIFY}/`; "
         f"{len(cands)} run {runs}× before and after ({len(units)} test(s) or files classified) |",
         f"| Jira | {jira or 'none'}" + ("" if jira_text else " (not read: pass --jira-file with the issue text)"
                                         if jira else "") + " |",
         f"| Drafted by | {drafts.drafted_by} |", ""]
    if warnings:
        L += ["## Warnings", "", *[f"- {w}" for w in warnings], ""]

    L += ["## Checklist", ""]
    L += ["- [ ] **Prompt** (`prompt.md`) states the problem and the required behaviour, not the fix."]
    if drafts.drafted_by.startswith("no LLM"):
        L += ["  It is the commit message, which usually describes the fix: rewrite it."]
    if leaks:
        L += ["  The leak screen flagged these sentences (names the fix introduces, or phrases shared with its "
              "added lines):", ""]
        for f in leaks:
            why = []
            if f["names"]:
                why.append("names " + ", ".join(f"`{n}`" for n in f["names"]))
            if f["stated"]:
                why.append("required interface " + ", ".join(f"`{n}`" for n in f["stated"]) + " (stated on purpose)")
            if f["phrases"]:
                why.append("phrases " + "; ".join(f"\"{p}\"" for p in f["phrases"]))
            L.append(f"  - \"{truncate(f['sentence'], 200)}\": {'; '.join(why)}")
        L.append("")
    else:
        L += ["  The leak screen found no new names or shared 6-word phrases.", ""]

    flagged = [c for c in cands if c.names and any(u.outcome in (F2P, P2P) for u in c.units())]
    L += ["- [ ] **Interface**: tests that use names the fix introduces fail correct fixes that chose other names."]
    if flagged:
        L += ["  For each, pick one: (1) state the name in the prompt, if it is part of the requirement; (2) make the "
              "leaf judge-graded, keeping the test as `notes`; (3) rewrite the test to go through public entry "
              "points.", ""]
        for c in flagged:
            leaves = sorted({u.leaf for u in c.units() if u.leaf})
            L.append(f"  - `{c.rel}` (leaves {', '.join(leaves)}) uses " + ", ".join(f"`{n}`" for n in c.names)
                     + (" (stated in the prompt)" if set(c.names) <= set(drafts.interface_in_prompt) else ""))
        L.append("")
    else:
        L += ["  None of the tests that became checks uses one" + (f" (names found: {', '.join(f'`{n}`' for n in names[:20])})"
                                                                     if names else "") + ".", ""]

    dropped = [(c, u) for c in cands for u in c.units() if u.outcome == DROPPED]
    L += ["- [ ] **Tests that did not become checks**:" + (" none." if not dropped and not others else "")]
    if dropped:
        L += ["", "  | Test | Before | After | Why | Log |", "  |---|---|---|---|---|"]
        for c, u in dropped:
            # the most telling log: a run after the change that did not pass, else any run that did not pass
            bad = [r.log_path for r in c.after + c.before if r.status != "met" and r.log_path]
            what = f"`{c.rel}`" if u is c else f"`{c.rel}` `{u.label}`"
            L.append(f"  | {what} | {_runs(u.before if u is not c else _statuses(c.before))} | "
                     f"{_runs(u.after if u is not c else _statuses(c.after))} | {_cell(u.reason)} | "
                     + (f"`{bad[0]}`" if bad else "") + " |")
        L.append("")
    if others:
        L += ["", "  Changed test-path files that were not run (support files, or no supported framework); they are "
              "copied into place for every check:", ""]
        L += [f"  - `{f.rel}`" + (" (deleted by the change; the checks leave it in place)" if f.status == "D" else "")
              for f in others]
        L.append("")
    if not f2p:
        L += ["  **No test of the change fails before it and passes after it**, so the rubric has no FAIL_TO_PASS "
              "check. Write a hidden check in `verify/` (see examples/README.md), make the tests run here "
              "(`--python`, `--test-args`), or describe the repository's test setup in an environment profile "
              "(`--environment`).", ""]

    L += [f"- [ ] **Rubric** (`{RUBRIC}`): the check leaves ({', '.join(_check_leaf_ids(drafts.rubric['requirements'])) or 'none'}) "
          "come from the change's tests; the other leaves are drafts. Check weights, prerequisites and that every "
          "requirement traces back to the prompt."]
    if drafts.questions or drafts.notes:
        L += ["", *[f"  - {q}" for q in drafts.notes + drafts.questions]]
    L.append("")
    L += [f"- [ ] **Notes for the judge** (`{EXPECTED}`): root cause, a good fix, partial fixes.", ""]
    if history:
        L += ["- [ ] **History**: the agent's clone holds the base's recent history:", ""]
        L += [f"  - {h}" for h in history]
        L.append("")
    L += ["- [ ] **Audit** the checks with generated wrong and correct variants (calls an LLM):", "",
          "  ```", f"  evalfw task audit <task-dir> -w {ch.repo}", "  ```", "",
          "- [ ] **Calibrate** the judge: the empty patch should score near 0 and the reference near 100:", "",
          "  ```", f"  evalfw run --task <task-dir> -w {ch.repo} --harness replay --model noop",
          f"  evalfw run --task <task-dir> -w {ch.repo} --harness replay --model reference", "  ```", ""]

    L += ["## Test results", "",
          f"Each test file ran {runs}× on the base with the change's tests in place (before), and {runs}× with the "
          "reference applied as well (after), exactly as its check will run. Files with per-test results "
          "(JUnit XML, `go test -json`, a runner's report) are classified test by test.", "",
          "| Leaf | Test | Framework | Before | After | Outcome |", "|---|---|---|---|---|---|"]
    for c in cands:
        if c.cases is None:
            L.append(f"| {c.leaf or '-'} | `{c.rel}` | {c.framework} | {_runs(_statuses(c.before))} | "
                     f"{_runs(_statuses(c.after))} | {_OUTCOME.get(c.outcome, c.outcome)} |")
            continue
        L.append(f"| | `{c.rel}` | {c.framework} | {_runs(_statuses(c.before))} | {_runs(_statuses(c.after))} | "
                 f"{len(c.cases)} test(s): |")
        for u in c.cases:
            L.append(f"| {u.leaf or '-'} | &nbsp;&nbsp;`{_cell(u.label)}` | | {_runs(u.before)} | {_runs(u.after)} | "
                     f"{_OUTCOME.get(u.outcome, u.outcome)} |")
    L += ["", f"Logs: `{work / 'logs'}`", ""]
    return "\n".join(L)


def replace_section(text: str, heading: str, body: str) -> str:
    """Replace the ``## heading`` section of a markdown document (up to the next ``## ``), or append it."""
    marker = f"\n## {heading}"
    i = text.find(marker)
    if i < 0:
        return text.rstrip() + "\n\n" + f"## {heading}\n" + body.strip("\n") + "\n"
    j = text.find("\n## ", i + len(marker))
    rest = text[j:] if j >= 0 else "\n"
    return text[:i] + marker + "\n" + body.strip("\n") + "\n" + rest


# --- the whole command ----------------------------------------------------------------------------------


def from_change(
    *,
    source: Path,
    spec: str,
    out_dir: Path,
    jira: str | None = None,
    jira_file: Path | None = None,
    test_globs: list[str] | None = None,
    runs: int = DEFAULT_RUNS,
    python: str | None = None,
    test_args: str | None = None,
    test_timeout_s: float | None = None,
    setup_patch: Path | None = None,
    workdir: str | None = None,
    environment: str | None = None,
    granularity: str = "auto",
    harness: Any = None,  # None: no LLM
    model: Any = None,
    llm_timeout_s: float = 900,
    validate: bool = True,
    audit: bool = False,
) -> Mined:
    from evalfw.environment import load_environment

    out_dir = out_dir.expanduser().resolve()
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise MineError(f"{out_dir} already exists and is not empty")
    if runs < 1:
        raise MineError("--runs must be at least 1")
    if granularity not in ("auto", "case", "file"):
        raise MineError("granularity must be auto, case or file")
    if audit and harness is None:
        raise MineError("--audit needs an LLM (it generates the variants); drop --no-llm")
    env = load_environment(environment) if environment else None
    ch = resolve_change(source, spec, workdir)
    globs = list(DEFAULT_TEST_GLOBS) + list(test_globs or [])
    jira_text = jira_file.expanduser().read_text(encoding="utf-8") if jira_file else None
    work = WORK_ROOT.expanduser() / f"{time.strftime('%Y%m%d-%H%M%S')}-{slugify(out_dir.name)}"
    stage = work / "task"
    stage.mkdir(parents=True)
    warnings: list[str] = list(ch.warnings)
    try:
        out_dir.relative_to(ch.repo)
        warnings.append(f"the task directory {out_dir} is inside the repository {ch.repo}: an agent run from this "
                        "clone could read the rubric and hidden tests. Move it outside")
    except ValueError:
        pass

    # 1-2. resolve and split
    files = split_change(ch, globs)
    ref_bytes = reference_patch(ch, files)
    (stage / REFERENCE).write_bytes(ref_bytes)
    ref_text = ref_bytes.decode("utf-8", errors="replace")
    ref_stat = _out(["diff", "--shortstat", ch.base, ch.tip, "--", *[f.path for f in files if not f.test]], ch.top)
    history = history_warnings(ch, jira=jira)
    patches = [env.setup_patch] if env and env.setup_patch else []
    if setup_patch is not None:
        shutil.copy2(setup_patch.expanduser(), stage / SETUP_PATCH)
        patches.append(stage / SETUP_PATCH)
    pin = wsmod.Pin(base=ch.base, workdir=ch.workdir, setup_patches=patches)
    log(f"base {ch.base[:12]}, change {', '.join(c[:12] for c in ch.commits)}: "
        f"{sum(1 for f in files if not f.test)} source file(s), {sum(1 for f in files if f.test)} test file(s)",
        tag="from-change")

    verify = stage / VERIFY
    tests = [f for f in files if f.test and f.status != "D"]
    copy_map = {f.rel: f.rel for f in tests}
    tests_text_parts = []
    for f in tests:
        dest = verify / f.rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_blob(ch, f.path))
    if tests:
        tests_text_parts.append(_out(["diff", "--no-renames", ch.base, ch.tip, "--", *[f.path for f in tests]], ch.top))

    # 3. run the tests before and after
    exists_cache: dict[str, bool] = {}

    def exists(rel: str) -> bool:
        path = f"{ch.workdir}/{rel}" if ch.workdir else rel
        if path not in exists_cache:
            exists_cache[path] = _git(["cat-file", "-e", f"{ch.tip}:{path}"], ch.top, check=False).returncode == 0
        return exists_cache[path]

    cands: list[Candidate] = []
    others: list[FileChange] = [f for f in files if f.test and f.status == "D"]
    use_runner = bool(env and env.test_runner)
    for f in tests:
        tc = check_for_test_file(f.rel, exists, python=python, args=test_args, timeout_s=test_timeout_s,
                                 runner=use_runner)
        if tc is None:
            others.append(f)
            continue
        framework, check = tc
        check["copy"] = dict(copy_map)
        cands.append(Candidate(id=f"T{len(cands) + 1}", rel=f.rel, framework=framework, check=check))
    if cands:
        run_states(ch, pin, cands, verify, stage / REFERENCE, runs, work, env.check_env() if env else None)
    for c in cands:
        c.outcome, c.reason = classify(_statuses(c.before), _statuses(c.after))
        resolve_cases(c, (verify / c.rel).read_text(encoding="utf-8", errors="replace"))

    # 4. interface screen
    names = new_names(ch, ref_text, files)
    for c in cands:
        c.names = names_used((verify / c.rel).read_text(encoding="utf-8", errors="replace"), names)

    units = [u for c in cands for u in c.units()]
    n_f2p = sum(1 for u in units if u.outcome == F2P)
    n_p2p = sum(1 for u in units if u.outcome == P2P)
    fixed = fixed_requirements(cands, granularity)

    # 5. prompt and rubric
    if harness is not None:
        try:
            drafts = llm_drafts(harness, model, ch, pin, jira_text, ref_text, "\n".join(tests_text_parts), names,
                                fixed, "R1" if n_f2p else None, work, llm_timeout_s)
        except Exception as e:  # keep the test results; the author can still write the prompt by hand
            log(f"LLM drafting failed ({truncate(str(e), 300)}); writing plain drafts", tag="warning", force=True)
            drafts = plain_drafts(ch, jira_text, fixed)
            drafts.drafted_by = f"no LLM: drafting with {model.label()} failed ({truncate(str(e), 200)})"
    else:
        drafts = plain_drafts(ch, jira_text, fixed)
    leaks = leak_screen(drafts.prompt, names, added_lines(ref_text), stated=set(drafts.interface_in_prompt))

    # 6. write the task
    write_text(stage / PROMPT, drafts.prompt)
    write_text(stage / EXPECTED, drafts.expected)
    write_json(stage / RUBRIC, drafts.rubric)
    meta: dict[str, Any] = {"schema": TASK_SCHEMA,
                            "source": {"base": ch.base, "change": ch.tip,
                                       **({"commits": ch.commits} if len(ch.commits) > 1 else {}),
                                       **({"repo": ch.remote} if ch.remote else {}),
                                       **({"gerrit": ch.gerrit} if ch.gerrit else {}),
                                       **({"jira": jira} if jira else {})}}
    if ch.workdir:
        meta["workdir"] = ch.workdir
    if env:
        meta["environment"] = env.name
    write_json(stage / TASK_JSON, meta)
    review = review_markdown(ch=ch, name=out_dir.name, files=files, ref_stat=ref_stat, cands=cands, others=others,
                             drafts=drafts, names=names, leaks=leaks, history=history, runs=runs, jira=jira,
                             jira_text=jira_text, work=work, warnings=warnings, environment=env)
    review = review.replace("<task-dir>", str(out_dir))
    write_text(stage / REVIEW, review)
    load_task(stage)  # the task must load as written
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    if out_dir.exists():
        out_dir.rmdir()
    shutil.copytree(stage, out_dir)
    shutil.rmtree(stage, ignore_errors=True)

    parsed = parse_rubric(drafts.rubric)
    validated_ok = None
    if validate:
        from evalfw.task_tools import validate as validate_task

        log("validating the task on the base and the reference", tag="from-change")
        validated_ok, text = validate_task(load_task(out_dir), ch.repo, work / "validate")
        body = text.split("\n", 1)[1] if text.startswith("# ") else text
        body = body.split("\n## Next", 1)[0]  # the checklist already has the calibration commands
        review = replace_section((out_dir / REVIEW).read_text(encoding="utf-8"), "Validation (`evalfw task validate`)",
                                 body.replace("\n## ", "\n### "))
        write_text(out_dir / REVIEW, review)

    audit_ok = None
    audit_lines: list[str] = []
    if audit and parsed.check_leaves():
        from evalfw.audit import audit_task

        result = audit_task(load_task(out_dir), ch.repo, harness=harness, model=model, timeout_s=llm_timeout_s)
        audit_ok, audit_lines = result.ok, result.summary

    summary = [
        f"Base       {ch.base[:12]}" + (" (parent of " + ch.tip[:12] + ")" if len(ch.commits) == 1 else "")
        + (f"  [{ch.gerrit}]" if ch.gerrit else ""),
        f"Reference  {ref_stat.strip() or 'no source changes'}  -> {REFERENCE}",
        f"Tests      {len(tests)} test file(s) in the change -> {VERIFY}/ (copied into place at check time)",
        f"           {len(cands)} file(s) run {runs}x before and after, {len(units)} test(s) or files classified: "
        f"{n_f2p} fail before and pass after -> checks; {n_p2p} pass both -> regression guards; "
        f"{len(units) - n_f2p - n_p2p} dropped",
    ]
    flagged = [c for c in cands if c.names and any(u.outcome in (F2P, P2P) for u in c.units())]
    if flagged:
        summary.append(f"           {len(flagged)} test file(s) use names the fix added -> see {REVIEW}")
    summary.append(f"Prompt     drafted by {drafts.drafted_by}; {len(leaks)} sentence(s) flagged by the leak screen")
    judged = [n for n in parsed.leaves(include_preferences=False) if n.group == "requirements" and n.graded_by == "judge"]
    summary.append(f"Rubric     {len(parsed.check_leaves())} check leaves, {len(judged)} judge leaves (draft)")
    for h in history + warnings:
        summary.append(f"Warning    {h}")
    if validated_ok is not None and not parsed.check_leaves():
        summary.append("Validate   no checks to run: the rubric is graded by the judge alone")
    elif validated_ok is not None:
        summary.append("Validate   " + ("OK: every check fails on the base (or passes, for guards) and passes with the "
                                        "reference" if validated_ok else f"PROBLEMS: see {REVIEW}"))
    summary += audit_lines
    summary.append(f"Next       review {out_dir / REVIEW}, then remove \"draft\": true")
    return Mined(out_dir=out_dir, work=work, summary=summary, validated_ok=validated_ok, audit_ok=audit_ok)


__all__ = ["from_change", "resolve_change", "split_change", "is_test_path", "check_for_test_file", "classify",
           "resolve_cases", "new_names", "leak_screen", "fixed_requirements", "assemble_rubric", "parse_gerrit",
           "replace_section", "MineError", "DEFAULT_TEST_GLOBS"]
