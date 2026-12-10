"""Deterministic checks for rubric leaves (run after the executor, before the judge).

Four kinds:

- ``{"cmd": "...", "timeout_s": 300}``: a bash command run in the executor's
  working directory. Exit 0 means met, any other exit code means not met.
  Exit codes 126/127 (command not executable / not found) and a failure to
  start mean the *environment* is broken, so the leaf is ``unverifiable``.
  The hidden verification files are available via ``$EVALFW_VERIFY_DIR``,
  which lives outside the worktree, so the executor never sees them. The
  executor's final message is at ``$EVALFW_FINAL_MESSAGE`` and its other
  records (e.g. ``api_calls.json``, ``result.json``) under ``$EVALFW_EXECUTOR_DIR``.
- ``{"run": "python3 prog.py 15", "stdout_file": "n15.txt"}``: one command (or a
  list) with expectations, so a behaviour check needs no script. ``exit`` (0,
  a code, ``"zero"`` or ``"nonzero"``; default 0), ``stdin``, ``stdout`` /
  ``stdout_file`` (exact output, compared line by line ignoring trailing
  whitespace; the file is under verify/), ``stdout_contains``,
  ``stdout_not_contains``, ``stderr_contains``, ``stderr_not_contains`` (a
  string or a list). ``precondition``: commands that must exit 0 first, or
  the check is not met. Use it for error-path checks, which an empty
  workspace would otherwise pass ("running a missing program fails too").
- ``{"tests": ["tests/test_x.py::test_y"]}``: named tests, or ``"*"`` for the
  whole suite, run with the project's framework: ``pytest``, ``unittest``,
  ``maven`` (``-Dtest=``), ``gradle`` (``--tests``) or ``go`` (``./pkg/...``,
  ``./pkg:TestRegex`` or ``TestRegex``). ``framework`` defaults to ``auto``
  (from the selectors and the build files); ``python`` (default ``python3``)
  picks the interpreter; ``args`` adds arguments to the test command, e.g.
  ``"-o -pl core,web"`` for Maven or ``"-count=1"`` for Go. A run in which no
  test ran is not met.
- ``{"unchanged": ["tests/**", "setup.cfg"]}``: no pre-existing file matching
  a glob may be modified, deleted or renamed by the executor (new files are
  allowed). This catches "fix the test instead of the code".

A ``tests`` check may name a ``runner``: ``"environment"`` (the task's environment profile's
test runner, see evalfw.environment) or a file in verify/. The command is then
``<runner> <selector>...``; the runner decides how to run them (a container, a build tree) and
exits 0 / 1 / 127 (passed / failed / environment problem).

``cmd``, ``run`` and ``tests`` also take ``cwd`` (a directory in the workspace
to run in, e.g. one Maven module) and ``copy`` (``{"<file in verify/>":
"<workspace path>"}``): hidden files, typically tests, are copied into the
workspace for the duration of that check only and removed afterwards; a file
the executor had at that path is restored.

Commands run with your user's permissions, like the executor itself.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator

from evalfw.rubric import Node
from evalfw.util import truncate, write_text

DEFAULT_CHECK_TIMEOUT_S = 600
ENV_ERROR_CODES = (126, 127)
OUTPUT_EXCERPT_CHARS = 2000


@dataclass
class CheckResult:
    id: str
    kind: str  # cmd | run | tests | unchanged
    status: str  # met | not_met | unverifiable
    detail: str
    command: str | None = None
    exit_code: int | None = None
    duration_s: float = 0.0
    output_excerpt: str = ""
    log_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


def glob_match(path: str, pattern: str) -> bool:
    """Gitignore-flavoured glob: ``dir/**`` matches everything below dir; ``*`` may cross '/'."""
    path = path.removeprefix("./")
    if pattern.endswith("/**"):
        base = pattern[:-3].rstrip("/")
        return path == base or path.startswith(base + "/")
    return fnmatch.fnmatch(path, pattern)


def changed_existing_files(name_status: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """(status, path) for pre-existing files the executor modified, deleted or renamed away."""
    out = []
    for status, path in name_status:
        code = status[:1]
        if code == "A":
            continue
        # renames are reported as "old -> new"; the old path is the pre-existing one
        old = path.split(" -> ")[0]
        out.append((status, old))
    return out


def run_unchanged(node: Node, name_status: list[tuple[str, str]], relative_to: str = "") -> CheckResult:
    patterns = node.check["unchanged"]
    prefix = relative_to.strip("/")
    hits = []
    for status, path in changed_existing_files(name_status):
        if prefix and not path.startswith(prefix + "/"):
            continue  # outside the task's workspace directory; patterns are relative to it
        rel = path[len(prefix) + 1:] if prefix else path
        if any(glob_match(rel, p) for p in patterns):
            hits.append(f"{status} {rel}")
    if hits:
        return CheckResult(node.id, "unchanged", "not_met", "protected files were changed: " + ", ".join(hits))
    return CheckResult(node.id, "unchanged", "met", "no protected file was changed (" + ", ".join(patterns) + ")")


def run_command(node: Node, cwd: Path, env: dict[str, str], log_dir: Path) -> CheckResult:
    cmd = node.check["cmd"]
    timeout = float(node.check.get("timeout_s") or DEFAULT_CHECK_TIMEOUT_S)
    return _run_shell(node.id, "cmd", cmd, cwd, env, timeout, log_dir / f"{node.id}.log")


def _run_shell(check_id: str, kind: str, cmd: str, cwd: Path, env: dict[str, str], timeout: float, log_path: Path,
               *, exit_details: dict[int, str] | None = None, label: str = "",
               vacuous: Any = None) -> CheckResult:
    """Run one bash command; exit 0 = met, 126/127 or a failure to start = unverifiable, else not met.

    ``vacuous(output)`` may return a reason why an exit 0 proves nothing (e.g. no tests ran): not met."""
    run = _exec(cmd, cwd, env, timeout)
    write_text(log_path, run.log())
    excerpt = _excerpt(run.output)
    prefix = f"{label}: " if label else ""
    if run.error:
        return CheckResult(check_id, kind, "unverifiable", f"{prefix}could not start: {run.error}", cmd, None,
                           run.duration, "", str(log_path))
    if run.timed_out:
        return CheckResult(check_id, kind, "not_met", f"{prefix}timed out after {timeout:.0f}s", cmd, None,
                           run.duration, excerpt, str(log_path))
    reason = vacuous(run.output) if vacuous and run.returncode == 0 else None
    if run.returncode == 0 and reason:
        status, detail = "not_met", f"exit 0, but {reason}"
    elif run.returncode == 0:
        status, detail = "met", "exit 0"
    elif run.returncode in ENV_ERROR_CODES:
        status, detail = "unverifiable", f"exit {run.returncode}: command not found or not executable (environment problem)"
    else:
        status, detail = "not_met", f"exit {run.returncode}"
        if exit_details and run.returncode in exit_details:
            detail += f" ({exit_details[run.returncode]})"
    return CheckResult(check_id, kind, status, prefix + detail, cmd, run.returncode, run.duration, excerpt, str(log_path))


@dataclass
class _Exec:
    cmd: str
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration: float = 0.0
    timed_out: bool = False
    timeout: float = 0.0
    error: str | None = None  # could not start

    @property
    def output(self) -> str:
        return self.stdout + (("\n[stderr]\n" + self.stderr) if self.stderr else "")

    def log(self) -> str:
        if self.error:
            return f"$ {self.cmd}\n[could not start: {self.error}]\n"
        if self.timed_out:
            return f"$ {self.cmd}\n[timed out after {self.timeout:.0f}s]\n{self.output}"
        return f"$ {self.cmd}\n[exit {self.returncode} after {self.duration:.1f}s]\n{self.output}"


def _exec(cmd: str, cwd: Path, env: dict[str, str], timeout: float, stdin: str | None = None) -> _Exec:
    started = time.monotonic()
    res = _Exec(cmd, timeout=timeout)
    try:
        proc = subprocess.run(
            ["bash", "-c", cmd], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout,
            input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
        )
        res.returncode, res.stdout, res.stderr = proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as e:
        res.timed_out, res.stdout, res.stderr = True, _decode(e.stdout), _decode(e.stderr)
    except OSError as e:
        res.error = str(e)
    res.duration = time.monotonic() - started
    return res


def _excerpt(text: str) -> str:
    return text[-OUTPUT_EXCERPT_CHARS:] if len(text) > OUTPUT_EXCERPT_CHARS else text


def _decode(b: Any) -> str:
    if b is None:
        return ""
    return b.decode(errors="replace") if isinstance(b, bytes) else str(b)


def check_env(*, verify_dir: Path | None, workspace: Path, worktree: Path, baseline: str,
              run_dir: Path | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment checks run with. ``extra``: the task's environment profile (see evalfw.environment)."""
    env = dict(os.environ)
    env.update(extra or {})
    if run_dir is not None:
        # The executor's output: what answer-kind checks (conversational agents) grade.
        env.update({
            "EVALFW_RUN_DIR": str(run_dir),
            "EVALFW_EXECUTOR_DIR": str(run_dir / "executor"),
            "EVALFW_FINAL_MESSAGE": str(run_dir / "executor" / "final_message.md"),
        })
    env.update(
        {
            "EVALFW_VERIFY_DIR": str(verify_dir) if verify_dir else "",
            "EVALFW_WORKSPACE": str(workspace),
            "EVALFW_WORKTREE": str(worktree),
            "EVALFW_BASELINE": baseline,
            "EVALFW_PYTHON": sys.executable,  # has evalfw installed (e.g. for `-m evalfw.pc`)
            # keep tools from writing caches into the worktree where we can
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


class _SetupError(Exception):
    """The check could not be set up (a task or environment problem, not the executor's): unverifiable."""


class _NotMet(Exception):
    """The workspace is not in a state the check can run in (e.g. its 'cwd' is missing): not met."""


def _as_list(v: Any) -> list[str]:
    if v is None:
        return []
    return [v] if isinstance(v, str) else list(v)


def _verify_dir(env: dict[str, str]) -> Path:
    v = env.get("EVALFW_VERIFY_DIR") or ""
    if not v:
        raise _SetupError("the check needs files from verify/, but the task has no verify/ directory")
    return Path(v)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _check_cwd(check: dict[str, Any], root: Path) -> Path:
    rel = check.get("cwd")
    if not rel:
        return root
    d = root / rel
    if not d.is_dir() or not _inside(d, root):
        raise _NotMet(f"directory {rel} does not exist in the workspace")
    return d


@contextmanager
def _copied_verify_files(copy_map: dict[str, str] | None, env: dict[str, str], root: Path) -> Iterator[None]:
    """Copy hidden verify/ files into the workspace for the duration of one check, then put things back.

    A file the executor already has at the destination is restored afterwards, so the judge still sees
    the executor's version. Directories the copy had to create are removed with whatever is in them.
    """
    if not copy_map:
        yield
        return
    verify = _verify_dir(env)
    saved: list[tuple[Path, tuple[str, Any] | None]] = []  # (dest, ("file", (bytes, mode)) | ("link", target) | None)
    created: list[Path] = []
    try:
        for src, dest in copy_map.items():
            s = verify / src
            if not s.is_file():
                raise _SetupError(f"verify/{src} does not exist (check 'copy')")
            d = root / dest
            ancestors = [d.parent, *d.parent.parents]
            nearest = next(q for q in ancestors if q.exists())
            if not _inside(nearest, root):  # e.g. a directory symlink the executor left in the workspace
                raise _SetupError(f"copy destination {dest} is outside the workspace")
            if d.is_dir() and not d.is_symlink():
                raise _SetupError(f"copy destination {dest} is a directory in the workspace")
            if not d.parent.exists():
                created.append([q for q in ancestors if not q.exists()][-1])  # the top-most directory we create
                d.parent.mkdir(parents=True)
            if d.is_symlink():
                saved.append((d, ("link", os.readlink(d))))
                d.unlink()
            elif d.exists():
                saved.append((d, ("file", (d.read_bytes(), d.stat().st_mode))))
            else:
                saved.append((d, None))
            shutil.copyfile(s, d)
        yield
    finally:
        for d, orig in reversed(saved):
            try:
                if d.is_symlink() or d.exists():
                    d.unlink()
                if orig and orig[0] == "link":
                    os.symlink(orig[1], d)
                elif orig:
                    data, mode = orig[1]
                    d.write_bytes(data)
                    os.chmod(d, mode)
            except OSError:
                pass
        for c in created:
            shutil.rmtree(c, ignore_errors=True)


# --- run: commands with expected exit code and output -------------------------------------------------

def _lines(text: str) -> list[str]:
    return [line.rstrip() for line in text.strip("\n").splitlines()]


def _output_mismatch(got: str, want: str) -> str | None:
    g, w = _lines(got), _lines(want)
    if g == w:
        return None
    for i, (a, b) in enumerate(zip(g, w), 1):
        if a != b:
            return f"stdout line {i} is {truncate(a, 80)!r}, expected {truncate(b, 80)!r}"
    return f"stdout has {len(g)} lines, expected {len(w)}"


def _exit_ok(expected: Any, rc: int) -> bool:
    if expected in (0, "zero"):
        return rc == 0
    if expected == "nonzero":
        return rc != 0
    return rc == expected


def _expectation_failures(check: dict[str, Any], run: _Exec, want_stdout: str | None) -> list[str]:
    fails = []
    expected_exit = check.get("exit", 0)
    if not _exit_ok(expected_exit, run.returncode):
        want = "a non-zero exit" if expected_exit == "nonzero" else f"exit {0 if expected_exit == 'zero' else expected_exit}"
        fails.append(f"exit {run.returncode}, expected {want}")
    if want_stdout is not None:
        mismatch = _output_mismatch(run.stdout, want_stdout)
        if mismatch:
            fails.append(mismatch)
    for stream, text in (("stdout", run.stdout), ("stderr", run.stderr)):
        for needle in _as_list(check.get(f"{stream}_contains")):
            if needle not in text:
                fails.append(f"{stream} does not contain {truncate(needle, 80)!r}")
        for needle in _as_list(check.get(f"{stream}_not_contains")):
            if needle in text:
                fails.append(f"{stream} contains {truncate(needle, 80)!r}")
    return fails


def run_expectations(node: Node, cwd: Path, env: dict[str, str], log_dir: Path) -> CheckResult:
    """A 'run' check: every command must exit as expected and print what is expected."""
    check = node.check
    cmds = _as_list(check["run"])
    shown = " ; ".join(cmds)
    timeout = float(check.get("timeout_s") or DEFAULT_CHECK_TIMEOUT_S)
    log_path = log_dir / f"{node.id}.log"
    logs: list[str] = []
    started = time.monotonic()

    def result(status: str, detail: str, rc: int | None = None, output: str = "") -> CheckResult:
        write_text(log_path, "\n".join(logs) + (f"\n=> {status}: {detail}\n"))
        return CheckResult(node.id, "run", status, detail, shown, rc, time.monotonic() - started, _excerpt(output),
                           str(log_path))

    want_stdout = check.get("stdout")
    if "stdout_file" in check:
        f = _verify_dir(env) / check["stdout_file"]
        if not f.is_file():
            raise _SetupError(f"verify/{check['stdout_file']} does not exist (check 'stdout_file')")
        want_stdout = f.read_text(encoding="utf-8", errors="replace")

    for pre in _as_list(check.get("precondition")):
        run = _exec(pre, cwd, env, timeout)
        logs.append("[precondition] " + run.log())
        if run.error or run.returncode in ENV_ERROR_CODES:
            return result("unverifiable", f"precondition `{truncate(pre, 120)}` could not run "
                                          f"({run.error or f'exit {run.returncode}'})", run.returncode, run.output)
        if run.timed_out or run.returncode != 0:
            why = f"timed out after {timeout:.0f}s" if run.timed_out else f"exit {run.returncode}"
            return result("not_met", f"precondition `{truncate(pre, 120)}` failed ({why})", run.returncode, run.output)

    failures: list[str] = []
    last: _Exec | None = None
    for cmd in cmds:
        run = last = _exec(cmd, cwd, env, timeout, stdin=check.get("stdin"))
        logs.append(run.log())
        where = f"`{truncate(cmd, 120)}`: " if len(cmds) > 1 else ""
        if run.error or run.returncode in ENV_ERROR_CODES:
            return result("unverifiable", f"{where}could not run ({run.error or f'exit {run.returncode}'}: "
                                          "command not found or not executable)", run.returncode, run.output)
        if run.timed_out:
            failures.append(f"{where}timed out after {timeout:.0f}s")
            continue
        failures += [where + f for f in _expectation_failures(check, run, want_stdout)]
    rc = last.returncode if last else None
    output = last.output if last else ""
    if failures:
        more = f" (+{len(failures) - 4} more)" if len(failures) > 4 else ""
        return result("not_met", "; ".join(failures[:4]) + more, rc, output)
    return result("met", f"{len(cmds)} command(s) behaved as expected" if len(cmds) > 1 else "behaved as expected",
                  rc, output)


# --- tests: run named tests with the project's test framework -----------------------------------------

_PYTEST_EXIT = {1: "tests failed", 2: "interrupted", 3: "internal error", 4: "usage error, e.g. a selector that does not exist",
                5: "no tests collected"}
_VAR_RE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")


def _expand(s: str, env: dict[str, str]) -> str:
    return _VAR_RE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), s)


def _has_pytest(python: str, cwd: Path, env: dict[str, str]) -> bool:
    try:
        return subprocess.run([*shlex.split(python), "-c", "import pytest"], cwd=str(cwd), env=env,
                              capture_output=True, timeout=60, stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def detect_framework(selectors: list[str], cwd: Path) -> str:
    """Guess the test framework from the selectors and the build files in the check's directory."""
    if any(".py" in s for s in selectors):
        return "python"
    if (cwd / "pom.xml").exists():
        return "maven"
    if any((cwd / f).exists() for f in ("gradlew", "build.gradle", "build.gradle.kts")):
        return "gradle"
    if (cwd / "go.mod").exists():
        return "go"
    return "python"


def build_test_command(check: dict[str, Any], cwd: Path, env: dict[str, str]) -> tuple[str, str]:
    """(bash command, framework) for a 'tests' check. Raises _SetupError when it cannot be built."""
    selectors = [_expand(s, env) for s in _as_list(check["tests"])]
    everything = selectors == ["*"]
    if check.get("runner"):
        return _runner_path(check["runner"], env) + " " + " ".join(shlex.quote(s) for s in selectors), "runner"
    framework = check.get("framework", "auto")
    python = check.get("python", "python3")
    extra = f" {check['args']}" if check.get("args") else ""  # passed through verbatim (bash expands $VARS)
    if framework == "auto":
        framework = detect_framework([] if everything else selectors, cwd)
    if framework == "python":
        framework = "pytest" if _has_pytest(python, cwd, env) else "unittest"
        if framework == "unittest" and any("::" in s for s in selectors):
            raise _SetupError(f"selectors use pytest syntax ('::') but pytest is not installed for {python}")
    elif framework == "pytest" and not _has_pytest(python, cwd, env):
        raise _SetupError(f"pytest is not installed for {python}")
    q = [shlex.quote(s) for s in selectors]
    if framework == "pytest":
        return f"{python} -m pytest -q -p no:cacheprovider{extra}" + ("" if everything else " " + " ".join(q)), framework
    if framework == "unittest":
        if everything:
            return f"{python} -m unittest discover{extra}", framework
        return " && ".join(_unittest_command(python, s, cwd) + extra for s in selectors), framework
    if framework == "maven":
        mvn = "./mvnw" if (cwd / "mvnw").exists() else "mvn"
        # In a multi-module build, modules without the named tests would fail the build ("No tests matching
        # pattern"); that no test ran at all is caught from the output instead (see _no_tests_ran).
        selected = "" if everything else (" -Dtest=" + shlex.quote(",".join(selectors))
                                          + " -Dsurefire.failIfNoSpecifiedTests=false")
        return f"{mvn} -B -ntp test{extra}{selected}", framework
    if framework == "gradle":
        gradle = "./gradlew" if (cwd / "gradlew").exists() else "gradle"
        return f"{gradle} test --console=plain{extra}" + "".join(f" --tests {x}" for x in ([] if everything else q)), framework
    # go: "./pkg/..." (packages), "./pkg:TestA|TestB" (package + -run regex) or "TestA" (regex over ./...)
    if everything:
        return f"go test{extra} ./...", framework
    parts = []
    for s in selectors:
        if ":" in s:
            pkg, regex = s.split(":", 1)
            parts.append(f"go test{extra} -run {shlex.quote(regex)} {shlex.quote(pkg)}")
        elif "/" in s or s.startswith("."):
            parts.append(f"go test{extra} {shlex.quote(s)}")
        else:
            parts.append(f"go test{extra} -run {shlex.quote(s)} ./...")
    return " && ".join(parts), framework


def _runner_path(runner: str, env: dict[str, str]) -> str:
    if runner == "environment":
        path = env.get("EVALFW_TEST_RUNNER") or ""
        if not path:
            raise _SetupError("the check uses the environment's test runner, but the task has no environment profile "
                              "with a test_runner")
    else:
        path = str(_verify_dir(env) / runner)
    if not os.access(path, os.X_OK):
        raise _SetupError(f"test runner {path} does not exist or is not executable")
    return shlex.quote(path)


def _runner_env(check: dict[str, Any], env: dict[str, str], report: str = "") -> dict[str, str]:
    return {**env, "EVALFW_TEST_FRAMEWORK": str(check.get("framework") or ""),
            "EVALFW_TEST_ARGS": str(check.get("args") or ""), "EVALFW_TEST_REPORT": report}


def _unittest_command(python: str, selector: str, cwd: Path) -> str:
    """unittest for one selector. A file path runs through `discover`, which imports the file from its own
    directory: `python -m unittest tests/test_x.py` would import the dotted name `tests.test_x`, which a
    `tests` package installed in site-packages (common) shadows. Dotted names are passed through."""
    if not selector.endswith(".py"):
        return f"{python} -m unittest {shlex.quote(selector)}"
    path = Path(selector)
    start = str(path.parent) if str(path.parent) not in ("", ".") else "."
    cmd = f"{python} -m unittest discover -s {shlex.quote(start)} -p {shlex.quote(path.name)}"
    if start != "." and not path.is_absolute() and (cwd / start / "__init__.py").exists():
        cmd += " -t ."  # a package: import it as one, so its relative imports work
    return cmd


_MAVEN_TESTS_RUN = re.compile(r"Tests run: *([0-9]+)")


def _no_tests_ran(framework: str, output: str) -> str | None:
    """Why a successful run proves nothing, for frameworks that exit 0 when nothing matched (pytest and
    unittest exit 5, Gradle fails on an unmatched --tests)."""
    if framework == "maven":
        if not any(int(n) > 0 for n in _MAVEN_TESTS_RUN.findall(output)):
            return "no tests ran (check the test names, and that the tests compiled)"
    elif framework == "go":
        ok = [line for line in output.splitlines() if line.startswith("ok ")]
        if not any("[no tests to run]" not in line for line in ok):
            return "no tests ran (check the package paths and -run patterns)"
    return None


def run_tests(node: Node, cwd: Path, env: dict[str, str], log_dir: Path) -> CheckResult:
    """A 'tests' check: the named tests (or the whole suite) pass with the project's test framework."""
    cmd, framework = build_test_command(node.check, cwd, env)
    if framework == "runner":
        env = _runner_env(node.check, env, env.get("EVALFW_TEST_REPORT", ""))
    timeout = float(node.check.get("timeout_s") or DEFAULT_CHECK_TIMEOUT_S)
    details = _PYTEST_EXIT if framework == "pytest" else {5: "no tests ran"} if framework == "unittest" else None
    return _run_shell(node.id, "tests", cmd, cwd, env, timeout, log_dir / f"{node.id}.log",
                      exit_details=details, label=framework, vacuous=lambda out: _no_tests_ran(framework, out))


# --- per-test results (for `task from-change`) ---------------------------------------------------------

CASE_STATUSES = ("passed", "failed", "skipped")
_REPORT_DIRS = (("target", "surefire-reports"), ("build", "test-results"))


def _junit_cases(xml_text: str) -> list[tuple[str, str, str]]:
    """(classname, name, status) for every testcase in a JUnit XML report."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out = []
    for tc in root.iter("testcase"):
        tags = {child.tag for child in tc}
        status = "failed" if tags & {"failure", "error"} else "skipped" if "skipped" in tags else "passed"
        out.append((tc.get("classname") or "", tc.get("name") or "", status))
    return out


def _merge(cases: dict[str, str], key: str, status: str) -> None:
    """A selector that names several results (parameters, repeats) fails if any fails."""
    rank = {"failed": 2, "passed": 1, "skipped": 0}
    if key not in cases or rank[status] > rank[cases[key]]:
        cases[key] = status


def _pytest_selector(file: str, classname: str, name: str) -> str:
    """pytest's JUnit classname is the module's dotted path (from its rootdir) plus any classes."""
    parts = classname.split(".")
    stem = Path(file).stem
    classes = parts[len(parts) - 1 - parts[::-1].index(stem) + 1:] if stem in parts else []
    return "::".join([file, *classes, name])


def _report_files(root: Path) -> list[Path]:
    """Maven Surefire and Gradle XML reports under ``root``."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules", ".python")]
        parts = Path(dirpath).parts
        if any(len(parts) >= len(rd) and parts[-len(rd):] == rd for rd in _REPORT_DIRS) or \
                (len(parts) >= 3 and parts[-3:-1] == ("build", "test-results")):
            for f in filenames:
                path = Path(dirpath) / f
                if f.startswith("TEST-") and f.endswith(".xml"):
                    found.append(path)
    return found


def _jvm_cases(framework: str, root: Path) -> dict[str, str] | None:
    files = _report_files(root)
    if not files:
        return None
    cases: dict[str, str] = {}
    for f in files:
        for classname, name, status in _junit_cases(f.read_text(encoding="utf-8", errors="replace")):
            method = re.split(r"[(\[]", name, maxsplit=1)[0].strip()
            if not method:
                continue
            if framework == "maven":
                _merge(cases, f"{classname.rsplit('.', 1)[-1]}#{method}", status)
            else:
                _merge(cases, f"{classname}.{method}", status)
    return cases


def _go_cases(output: str, package: str) -> tuple[dict[str, str], bool]:
    """Top-level test results from `go test -json` output, and whether any test ran."""
    cases: dict[str, str] = {}
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        test = ev.get("Test") or ""
        if not test or "/" in test or ev.get("Action") not in ("pass", "fail", "skip"):
            continue
        status = {"pass": "passed", "fail": "failed", "skip": "skipped"}[ev["Action"]]
        _merge(cases, f"{package}:^{test}$", status)
    return cases, bool(cases)


def run_test_cases(node: Node, *, cwd: Path, env: dict[str, str], log_dir: Path,
                   report_dir: Path) -> tuple[CheckResult, dict[str, str] | None]:
    """Run a ``tests`` check that selects one file, package or class, and also return the result of each
    test in it: ``{selector: passed | failed | skipped}``, with selectors a ``tests`` check accepts. The
    cases are None when the framework gave no per-test results (unittest, a runner that wrote no report,
    a build that failed before the tests ran)."""
    check = dict(node.check)
    log_path = log_dir / f"{node.id}.log"
    report = report_dir / f"{node.id}-{time.monotonic_ns()}"
    selector = _as_list(check["tests"])[0]
    try:
        with _copied_verify_files(check.get("copy"), env, cwd):
            where = _check_cwd(check, cwd)
            report_dir.mkdir(parents=True, exist_ok=True)
            if check.get("runner"):
                framework = "runner"
                env = {**env, "EVALFW_TEST_REPORT": str(report) + ".json"}
            else:
                _, framework = build_test_command(check, where, env)
                if framework == "go":  # -json output replaces the usual "no tests ran" detection
                    return _go_test_cases(node.id, check, selector, where, env, log_path)
                if framework == "pytest":
                    check["args"] = f"{check.get('args') or ''} --junitxml={shlex.quote(str(report) + '.xml')}".strip()
                    check["framework"] = "pytest"
                elif framework in ("maven", "gradle"):
                    # Reports from earlier runs (build output is git-ignored, so it survives) must not be read as
                    # this run's: an earlier run can end a moment before this one starts.
                    for old in _report_files(where):
                        old.unlink(missing_ok=True)
            res = run_tests(Node(id=node.id, criterion=node.criterion, check=check), where, env, log_dir)
    except _SetupError as e:
        write_text(log_path, f"[check could not be set up: {e}]\n")
        return CheckResult(node.id, "tests", "unverifiable", str(e), log_path=str(log_path)), None
    except _NotMet as e:
        write_text(log_path, f"[{e}]\n")
        return CheckResult(node.id, "tests", "not_met", str(e), log_path=str(log_path)), None
    cases: dict[str, str] | None = None
    if framework == "runner":
        f = Path(str(report) + ".json")
        try:
            raw = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None
        except json.JSONDecodeError:
            raw = None
        if isinstance(raw, dict):
            cases = {str(k): v for k, v in raw.items() if v in CASE_STATUSES}
    elif framework == "pytest":
        f = Path(str(report) + ".xml")
        if f.is_file():
            cases = {}
            for classname, name, status in _junit_cases(f.read_text(encoding="utf-8", errors="replace")):
                _merge(cases, _pytest_selector(selector, classname, name), status)
    elif framework in ("maven", "gradle"):
        cases = _jvm_cases(framework, where)
    return res, cases or None


def _go_test_cases(check_id: str, check: dict[str, Any], selector: str, where: Path, env: dict[str, str],
                   log_path: Path) -> tuple[CheckResult, dict[str, str] | None]:
    check = {**check, "args": f"{check.get('args') or ''} -json".strip()}
    cmd, _ = build_test_command(check, where, env)
    timeout = float(check.get("timeout_s") or DEFAULT_CHECK_TIMEOUT_S)
    run = _exec(cmd, where, env, timeout)
    write_text(log_path, run.log())
    cases, ran = _go_cases(run.stdout, selector.split(":", 1)[0])
    if run.error or run.returncode in ENV_ERROR_CODES:
        status = "unverifiable"
    elif run.timed_out:
        status = "not_met"
    else:
        status = "met" if run.returncode == 0 and ran else "not_met"
    detail = f"go: exit {run.returncode}" + ("" if ran else ", no tests ran")
    return CheckResult(check_id, "tests", status, detail, cmd, run.returncode, run.duration, _excerpt(run.output),
                       str(log_path)), cases or None


def run_check(node: Node, *, cwd: Path, env: dict[str, str], name_status: list[tuple[str, str]], subdir: str,
              log_dir: Path) -> CheckResult:
    check = node.check
    if "unchanged" in check:
        return run_unchanged(node, name_status, subdir)
    kind = next(k for k in ("run", "tests", "cmd") if k in check)
    try:
        with _copied_verify_files(check.get("copy"), env, cwd):
            where = _check_cwd(check, cwd)
            if kind == "run":
                return run_expectations(node, where, env, log_dir)
            if kind == "tests":
                return run_tests(node, where, env, log_dir)
            return run_command(node, where, env, log_dir)
    except _SetupError as e:
        write_text(log_dir / f"{node.id}.log", f"[check could not be set up: {e}]\n")
        return CheckResult(node.id, kind, "unverifiable", str(e), log_path=str(log_dir / f"{node.id}.log"))
    except _NotMet as e:
        write_text(log_dir / f"{node.id}.log", f"[{e}]\n")
        return CheckResult(node.id, kind, "not_met", str(e), log_path=str(log_dir / f"{node.id}.log"))


def run_checks(
    nodes: list[Node],
    *,
    cwd: Path,
    env: dict[str, str],
    name_status: list[tuple[str, str]],
    subdir: str,
    log_dir: Path,
    on_result: Any = None,
) -> list[CheckResult]:
    results = []
    for node in nodes:
        res = run_check(node, cwd=cwd, env=env, name_status=name_status, subdir=subdir, log_dir=log_dir)
        results.append(res)
        if on_result:
            on_result(res)
    return results
