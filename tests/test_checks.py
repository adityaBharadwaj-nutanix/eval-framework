"""Built-in check kinds: run (commands with expectations), tests (test frameworks), copy and cwd."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from evalfw import checks as checksmod
from evalfw.rubric import RubricError, parse_rubric
from evalfw.task import load_task
from evalfw.task_tools import _verify_refs_missing, validate

PY = sys.executable  # has pytest (dev dependency)

FIZZBUZZ = """\
import sys
if len(sys.argv) != 2 or not sys.argv[1].lstrip("-").isdigit() or int(sys.argv[1]) < 0:
    print("error: usage: fizzbuzz.py N", file=sys.stderr)
    sys.exit(2)
for i in range(1, int(sys.argv[1]) + 1):
    print("FizzBuzz" if i % 15 == 0 else "Fizz" if i % 3 == 0 else "Buzz" if i % 5 == 0 else i)
"""
FIZZ15 = "1\n2\nFizz\n4\nBuzz\nFizz\n7\n8\nFizz\nBuzz\n11\nFizz\n13\n14\nFizzBuzz\n"


def _rubric_with(check):
    return {"schema": "evalfw.rubric/1", "title": "T",
            "requirements": [{"id": "R1", "criterion": "c", "check": check}]}


def _leaf(check):
    return parse_rubric(_rubric_with(check)).check_leaves()[0]


def _run(check, cwd, verify=None, tmp=None):
    env = checksmod.check_env(verify_dir=verify, workspace=cwd, worktree=cwd, baseline="x")
    return checksmod.run_check(_leaf(check), cwd=cwd, env=env, name_status=[], subdir="",
                               log_dir=(tmp or cwd.parent) / "logs")


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "ws"
    w.mkdir()
    (w / "fizzbuzz.py").write_text(FIZZBUZZ)
    return w


@pytest.fixture
def verify(tmp_path):
    v = tmp_path / "verify"
    v.mkdir()
    (v / "n15.txt").write_text(FIZZ15)
    return v


# --- schema ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("check", [
    {"run": "python3 x.py", "stdout_file": "out.txt", "precondition": "true"},
    {"run": ["a", "b"], "exit": "nonzero", "stderr_contains": ["error"], "stderr_not_contains": "Traceback"},
    {"run": "a", "exit": 3, "stdin": "x\n", "stdout": "y", "cwd": "sub", "baseline": "pass", "timeout_s": 5},
    {"tests": "*"},
    {"tests": ["t.py::test_a"], "framework": "pytest", "python": "/bin/python3.11", "copy": {"t.py": "tests/t.py"}},
    {"cmd": "true", "copy": {"a": "b/c"}, "cwd": "pkg"},
    {"tests": ["FooTest"], "framework": "maven", "args": "-o -pl core,web"},
])
def test_valid_checks_parse(check):
    parse_rubric(_rubric_with(check))


@pytest.mark.parametrize("check, msg", [
    ({"run": "a", "tests": "b"}, "exactly one of"),
    ({"timeout_s": 3}, "exactly one of"),
    ({"run": "a", "framework": "pytest"}, "unknown keys for a 'run' check: framework"),
    ({"unchanged": ["x"], "cwd": "a"}, "unknown keys for a 'unchanged' check: cwd"),
    ({"run": "a", "exit": "maybe"}, "'exit'"),
    ({"run": "a", "exit": True}, "'exit'"),
    ({"run": "a", "stdout": "x", "stdout_file": "y"}, "at most one"),
    ({"run": ""}, "'run' must be"),
    ({"run": "a", "stdout_contains": []}, "stdout_contains"),
    ({"tests": "x", "framework": "nose"}, "'framework'"),
    ({"tests": []}, "'tests' must be"),
    ({"tests": "x", "args": ["-o"]}, "'args' must be"),
    ({"run": "a", "args": "-o"}, "unknown keys for a 'run' check: args"),
    ({"cmd": "x", "cwd": "../up"}, "'cwd'"),
    ({"cmd": "x", "copy": {"t.py": "/etc/t.py"}}, "'copy'"),
    ({"cmd": "x", "copy": {"../t.py": "t.py"}}, "'copy'"),
])
def test_invalid_checks_are_refused(check, msg):
    with pytest.raises(RubricError, match=msg.replace("(", r"\(").replace("'", "'")):
        parse_rubric(_rubric_with(check))


# --- run ------------------------------------------------------------------------------------------

def test_run_exact_stdout_from_verify_file(ws, verify):
    res = _run({"run": "python3 fizzbuzz.py 15", "stdout_file": "n15.txt"}, ws, verify)
    assert (res.status, res.kind, res.command) == ("met", "run", "python3 fizzbuzz.py 15")
    res = _run({"run": "python3 fizzbuzz.py 14", "stdout_file": "n15.txt"}, ws, verify)
    assert res.status == "not_met" and "14 lines, expected 15" in res.detail
    (ws / "fizzbuzz.py").write_text(FIZZBUZZ.replace('"Fizz" if i % 3', '"fizz" if i % 3'))
    res = _run({"run": "python3 fizzbuzz.py 15", "stdout": FIZZ15}, ws)
    assert res.status == "not_met" and "line 3 is 'fizz', expected 'Fizz'" in res.detail


def test_run_error_paths_with_precondition(ws):
    check = {"run": ["python3 fizzbuzz.py", "python3 fizzbuzz.py abc", "python3 fizzbuzz.py -3"],
             "exit": "nonzero", "stderr_contains": "error", "stderr_not_contains": "Traceback",
             "precondition": "python3 fizzbuzz.py 3"}
    assert _run(check, ws).status == "met"
    # An empty workspace fails every invalid call too: the precondition keeps that from passing.
    (ws / "fizzbuzz.py").unlink()
    res = _run(check, ws)
    assert res.status == "not_met" and res.detail.startswith("precondition `python3 fizzbuzz.py 3` failed")
    # Without it, "exits non-zero without a traceback" passes vacuously.
    no_pre = {k: v for k, v in check.items() if k not in ("precondition", "stderr_contains")}
    assert _run(no_pre, ws).status == "met"


def test_run_reports_each_failing_command(ws):
    res = _run({"run": ["python3 fizzbuzz.py 1", "python3 fizzbuzz.py x"], "exit": 0}, ws)
    assert res.status == "not_met"
    assert res.detail == "`python3 fizzbuzz.py x`: exit 2, expected exit 0"
    assert (ws.parent / "logs" / "R1.log").read_text().count("$ python3 fizzbuzz.py") == 2


def test_run_contains_stdin_and_exit_code(ws):
    assert _run({"run": "cat", "stdin": "hello world\n", "stdout_contains": ["hello", "world"]}, ws).status == "met"
    assert _run({"run": "exit 3", "exit": 3}, ws).status == "met"
    res = _run({"run": "echo hi", "stdout_not_contains": "hi"}, ws)
    assert res.status == "not_met" and "stdout contains 'hi'" in res.detail


def test_run_environment_problems_are_unverifiable(ws):
    res = _run({"run": "no-such-tool-xyz --version"}, ws)
    assert res.status == "unverifiable" and "command not found" in res.detail
    res = _run({"run": "true", "stdout_file": "n15.txt"}, ws)  # no verify/ dir
    assert res.status == "unverifiable" and "no verify/ directory" in res.detail


def test_run_timeout_is_not_met(ws):
    res = _run({"run": "sleep 5", "timeout_s": 0.3}, ws)
    assert res.status == "not_met" and "timed out" in res.detail


# --- cwd and copy ---------------------------------------------------------------------------------

def test_cwd(ws):
    (ws / "pkg").mkdir()
    (ws / "pkg" / "marker").write_text("x")
    assert _run({"cmd": "test -f marker", "cwd": "pkg"}, ws).status == "met"
    res = _run({"cmd": "true", "cwd": "missing"}, ws)
    assert res.status == "not_met" and "does not exist" in res.detail


def test_copy_places_hidden_files_and_restores_the_workspace(ws, verify):
    (verify / "hidden.txt").write_text("hidden\n")
    (ws / "mine.txt").write_text("executor's\n")
    check = {"cmd": "grep -qx hidden new/dir/h.txt && grep -q FizzBuzz mine.txt",
             "copy": {"hidden.txt": "new/dir/h.txt", "n15.txt": "mine.txt"}}
    assert _run(check, ws, verify).status == "met"
    assert not (ws / "new").exists()  # created directories are removed
    assert (ws / "mine.txt").read_text() == "executor's\n"  # the executor's file is restored


def test_copy_problems_are_unverifiable(ws, verify, tmp_path):
    res = _run({"cmd": "true", "copy": {"nope.py": "t.py"}}, ws, verify)
    assert res.status == "unverifiable" and "verify/nope.py does not exist" in res.detail
    res = _run({"cmd": "true", "copy": {"n15.txt": "t.txt"}}, ws)
    assert res.status == "unverifiable" and "no verify/ directory" in res.detail
    outside = tmp_path / "outside"
    outside.mkdir()
    (ws / "escape").symlink_to(outside)
    res = _run({"cmd": "true", "copy": {"n15.txt": "escape/x.txt"}}, ws, verify)
    assert res.status == "unverifiable" and "outside the workspace" in res.detail
    assert not (outside / "x.txt").exists()


def test_copy_over_a_symlink_restores_it(ws, verify):
    (ws / "target.txt").write_text("t\n")
    (ws / "link.txt").symlink_to("target.txt")
    assert _run({"cmd": "grep -q FizzBuzz link.txt", "copy": {"n15.txt": "link.txt"}}, ws, verify).status == "met"
    assert (ws / "link.txt").is_symlink() and (ws / "target.txt").read_text() == "t\n"


# --- tests ----------------------------------------------------------------------------------------

TEST_FILE = """\
import unittest
from fizzbuzz_lib import fizz

class T(unittest.TestCase):
    def test_three(self):
        self.assertEqual(fizz(3), "Fizz")
    def test_one(self):
        self.assertEqual(fizz(1), "1")
"""


def test_tests_with_pytest_and_unittest(ws):
    (ws / "fizzbuzz_lib.py").write_text('def fizz(i):\n    return "Fizz" if i % 3 == 0 else str(i)\n')
    (ws / "test_fb.py").write_text(TEST_FILE)
    res = _run({"tests": "test_fb.py::T::test_three", "python": PY}, ws)
    assert (res.status, res.kind) == ("met", "tests") and res.detail == "pytest: exit 0"
    assert "-m pytest" in res.command and "test_fb.py::T::test_three" in res.command
    assert _run({"tests": "*", "python": PY}, ws).status == "met"
    assert _run({"tests": "test_fb.py", "framework": "unittest", "python": PY}, ws).status == "met"
    (ws / "fizzbuzz_lib.py").write_text("def fizz(i):\n    return str(i)\n")
    res = _run({"tests": ["test_fb.py"], "python": PY}, ws)
    assert res.status == "not_met" and res.detail == "pytest: exit 1 (tests failed)"
    res = _run({"tests": "test_fb.py::T::test_missing", "python": PY}, ws)
    assert res.status == "not_met" and "exit 4" in res.detail


def test_unittest_file_selector_is_not_shadowed_by_an_installed_tests_package(ws, tmp_path):
    # Some third-party packages install a top-level `tests` package into site-packages. Then
    # `python -m unittest tests/test_x.py` imports `tests.test_x` from that package and fails.
    decoy = tmp_path / "site" / "tests"
    decoy.mkdir(parents=True)
    (decoy / "__init__.py").write_text("")
    (ws / "fizzbuzz_lib.py").write_text('def fizz(i):\n    return "Fizz" if i % 3 == 0 else str(i)\n')
    (ws / "tests").mkdir()
    (ws / "tests" / "test_fb.py").write_text(TEST_FILE)
    env = checksmod.check_env(verify_dir=None, workspace=ws, worktree=ws, baseline="x")
    env["PYTHONPATH"] = str(tmp_path / "site")
    res = checksmod.run_check(_leaf({"tests": "tests/test_fb.py", "framework": "unittest", "python": PY}),
                              cwd=ws, env=env, name_status=[], subdir="", log_dir=tmp_path / "logs")
    assert res.status == "met", (tmp_path / "logs" / "R1.log").read_text()


def test_hidden_tests_are_copied_in(ws, verify):
    (ws / "fizzbuzz_lib.py").write_text('def fizz(i):\n    return "Fizz" if i % 3 == 0 else str(i)\n')
    (verify / "test_hidden.py").write_text(TEST_FILE)
    res = _run({"tests": "tests/test_hidden.py", "python": PY, "copy": {"test_hidden.py": "tests/test_hidden.py"}},
               ws, verify)
    assert res.status == "met", res.detail
    assert not (ws / "tests").exists()


def test_pytest_syntax_without_pytest_is_unverifiable(ws, monkeypatch):
    monkeypatch.setattr(checksmod, "_has_pytest", lambda *a: False)
    res = _run({"tests": "test_fb.py::T::test_one"}, ws)
    assert res.status == "unverifiable" and "pytest is not installed" in res.detail
    res = _run({"tests": "test_fb.py", "framework": "pytest"}, ws)
    assert res.status == "unverifiable"


@pytest.mark.parametrize("files, check, expected", [
    (["pom.xml"], {"tests": ["FooTest", "BarTest#baz"]},
     "mvn -B -ntp test -Dtest='FooTest,BarTest#baz' -Dsurefire.failIfNoSpecifiedTests=false"),
    (["pom.xml", "mvnw"], {"tests": "*"}, "./mvnw -B -ntp test"),
    (["pom.xml"], {"tests": "FooTest", "args": "-o -pl core,web"},
     "mvn -B -ntp test -o -pl core,web -Dtest=FooTest -Dsurefire.failIfNoSpecifiedTests=false"),
    (["go.mod"], {"tests": ["./a:TestX", "TestZ"], "args": "-count=1"},
     "go test -count=1 -run TestX ./a && go test -count=1 -run TestZ ./..."),
    ([], {"tests": "t.py", "framework": "unittest", "args": "-v"},
     "python3 -m unittest discover -s . -p t.py -v"),
    (["build.gradle"], {"tests": "com.x.FooTest"}, "gradle test --console=plain --tests com.x.FooTest"),
    (["go.mod"], {"tests": ["./pkg/a:TestX|TestY", "./pkg/b/...", "TestZ"]},
     "go test -run 'TestX|TestY' ./pkg/a && go test ./pkg/b/... && go test -run TestZ ./..."),
    (["go.mod"], {"tests": "*"}, "go test ./..."),
    (["pom.xml"], {"tests": "$EVALFW_VERIFY_DIR/t.py", "python": "/bin/python3.11"},
     "/bin/python3.11 -m unittest discover -s /v -p t.py"),
    ([], {"tests": ["test_a.py", "tests.test_b.T.test_c"], "framework": "unittest"},
     "python3 -m unittest discover -s . -p test_a.py && python3 -m unittest tests.test_b.T.test_c"),
    (["pkg/__init__.py"], {"tests": "pkg/test_d.py", "framework": "unittest"},
     "python3 -m unittest discover -s pkg -p test_d.py -t ."),
])
def test_test_commands(tmp_path, monkeypatch, files, check, expected):
    monkeypatch.setattr(checksmod, "_has_pytest", lambda *a: False)
    for f in files:
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text("")
    cmd, _ = checksmod.build_test_command(check, tmp_path, {"EVALFW_VERIFY_DIR": "/v"})
    assert cmd == expected


@pytest.mark.parametrize("framework, output, vacuous", [
    ("maven", "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0", False),
    ("maven", "[INFO] No tests to run.\n[INFO] BUILD SUCCESS", True),
    ("maven", "[INFO] Tests run: 0, Failures: 0, Errors: 0, Skipped: 0", True),
    ("go", "ok  \texample.com/m/a\t0.01s", False),
    ("go", "ok  \texample.com/m/a\t(cached)", False),
    ("go", "testing: warning: no tests to run\nok  \texample.com/m/a\t0.01s [no tests to run]", True),
    ("go", "?   \texample.com/m/a\t[no test files]", True),
    ("gradle", "BUILD SUCCESSFUL", False),
])
def test_no_tests_ran(framework, output, vacuous):
    assert bool(checksmod._no_tests_ran(framework, output)) is vacuous


def test_a_maven_run_where_no_test_matched_is_not_met(ws):
    # A wrong test name with -Dsurefire.failIfNoSpecifiedTests=false exits 0; that must not count as a pass.
    (ws / "pom.xml").write_text("<project/>")
    mvnw = ws / "mvnw"
    mvnw.write_text('#!/bin/sh\necho "$@" > args.txt\necho "[INFO] No tests to run."\necho "[INFO] BUILD SUCCESS"\n')
    mvnw.chmod(0o755)
    res = _run({"tests": "TypoTest"}, ws)
    assert res.status == "not_met" and "no tests ran" in res.detail, res.detail
    mvnw.write_text('#!/bin/sh\necho "[INFO] Tests run: 2, Failures: 0, Errors: 0, Skipped: 0"\n')
    assert _run({"tests": "RealTest"}, ws).status == "met"


# --- task tools -----------------------------------------------------------------------------------

def test_lint_finds_missing_verify_files(tmp_path):
    v = tmp_path / "verify"
    v.mkdir()
    (v / "ok.txt").write_text("")
    assert _verify_refs_missing({"run": "x", "stdout_file": "ok.txt"}, v) == []
    assert _verify_refs_missing({"tests": "t", "copy": {"gone.py": "t.py"}}, v) == [
        "check refers to verify/gone.py, which does not exist"]
    assert _verify_refs_missing({"run": ["a", "$EVALFW_VERIFY_DIR/x"]}, None) == [
        "check uses files from verify/ but the task has no verify/ directory"]
    assert _verify_refs_missing({"cmd": "true"}, None) == []


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def test_validate_a_task_built_only_from_builtin_checks(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("hi\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    (repo / "fizzbuzz.py").write_text(FIZZBUZZ)
    _git(repo, "add", "-A")
    reference = _git(repo, "diff", "--cached")
    _git(repo, "reset", "-q", "--hard")
    (repo / "fizzbuzz.py").unlink(missing_ok=True)

    task = tmp_path / "task"
    (task / "verify").mkdir(parents=True)
    (task / "verify" / "n15.txt").write_text(FIZZ15)
    (task / "verify" / "test_hidden.py").write_text(
        f"import subprocess, sys\n\ndef test_five():\n"
        f"    out = subprocess.run([sys.executable, 'fizzbuzz.py', '5'], capture_output=True, text=True).stdout\n"
        f"    assert out.split()[-1] == 'Buzz'\n")
    (task / "prompt.md").write_text("# FizzBuzz\nAdd fizzbuzz.py.\n")
    (task / "reference.patch").write_text(reference)
    (task / "rubric.json").write_text(json.dumps({
        "schema": "evalfw.rubric/1", "title": "FizzBuzz", "house_share": 0,
        "requirements": [
            {"id": "R1", "criterion": "runs", "gate": True, "check": {"run": "python3 fizzbuzz.py 1"}},
            {"id": "R2", "criterion": "N=15", "prereqs": ["R1"],
             "check": {"run": "python3 fizzbuzz.py 15", "stdout_file": "n15.txt"}},
            {"id": "R3", "criterion": "errors", "prereqs": ["R1"],
             "check": {"run": ["python3 fizzbuzz.py", "python3 fizzbuzz.py abc"], "exit": "nonzero",
                       "stderr_not_contains": "Traceback", "precondition": "python3 fizzbuzz.py 3"}},
            {"id": "R4", "criterion": "hidden test", "prereqs": ["R1"],
             "check": {"tests": "test_hidden.py", "python": PY, "copy": {"test_hidden.py": "test_hidden.py"}}},
            {"id": "R5", "criterion": "README untouched", "check": {"unchanged": ["README.md"]}},
        ]}))
    ok, text = validate(load_task(task), repo, tmp_path / "v")
    assert ok, text
    for leaf in ("R1", "R2", "R3", "R4"):
        assert f"| {leaf} | fail | not_met" in text and "| met" in text, text
