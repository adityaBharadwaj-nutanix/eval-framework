"""Environment profiles, Gerrit changes and the check audit (no network, no LLM)."""

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from evalfw import audit as auditmod
from evalfw import checks as checksmod
from evalfw import mine
from evalfw import workspace as ws
from evalfw.environment import ProfileError, load_environment
from evalfw.harness.base import FINISHED, TurnResult
from evalfw.rubric import parse_rubric
from evalfw.task import load_task

PY = sys.executable

from tests.test_mine import _commit, _git, repo  # noqa: E402,F401  (fixture)


# --- environment profiles ----------------------------------------------------------------------------------

RUNNER = """#!/bin/bash
# a test runner: pytest with a per-test report in the runner format ({selector: status})
set -u
xml=$(mktemp)
"$EVALFW_PY" -m pytest -q -p no:cacheprovider --junitxml="$xml" "$@"; rc=$?
if [ -n "${EVALFW_TEST_REPORT:-}" ]; then
  "$EVALFW_PY" - "$xml" "$EVALFW_TEST_REPORT" "$1" <<'EOF'
import json, sys, xml.etree.ElementTree as ET
out = {}
for tc in ET.parse(sys.argv[1]).getroot().iter("testcase"):
    tags = {c.tag for c in tc}
    out[sys.argv[3].split("::")[0] + "::" + tc.get("name")] = "failed" if tags & {"failure", "error"} else "passed"
json.dump(out, open(sys.argv[2], "w"))
EOF
fi
echo "runner saw framework=${EVALFW_TEST_FRAMEWORK:-} marker=${MARKER:-}"
exit $rc
"""


@pytest.fixture
def envdir(tmp_path: Path, monkeypatch) -> Path:
    d = tmp_path / "environments"
    (d / "calc").mkdir(parents=True)
    runner = d / "calc" / "run_tests.sh"
    runner.write_text(RUNNER)
    runner.chmod(0o755)
    (d / "calc" / "setup.patch").write_text(
        "diff --git a/build.cfg b/build.cfg\nnew file mode 100644\n--- /dev/null\n+++ b/build.cfg\n@@ -0,0 +1 @@\n+env\n")
    (d / "calc.json").write_text(json.dumps({
        "schema": "evalfw.environment/1", "description": "calc", "setup_patch": "calc/setup.patch",
        "test_runner": "calc/run_tests.sh", "env": {"MARKER": "from-profile", "EVALFW_PY": PY},
        "sandbox_ro": ["~/nonexistent-ro"], "sandbox_env": ["MARKER"]}))
    monkeypatch.setenv("EVALFW_ENVIRONMENTS", str(d))
    return d


def test_load_environment(envdir: Path):
    env = load_environment("calc")
    assert env.test_runner == envdir / "calc" / "run_tests.sh" and env.setup_patch == envdir / "calc" / "setup.patch"
    assert env.check_env() == {"MARKER": "from-profile", "EVALFW_PY": PY, "EVALFW_TEST_RUNNER": str(env.test_runner)}
    assert env.sandbox_ro == [Path("~/nonexistent-ro").expanduser()] and env.sandbox_env == ["MARKER"]
    with pytest.raises(ProfileError, match="not found"):
        load_environment("nope")
    (envdir / "bad.json").write_text(json.dumps({"schema": "evalfw.environment/1", "test_runner": "missing.sh", "x": 1}))
    with pytest.raises(ProfileError, match="unknown key 'x'.*not executable"):
        load_environment("bad")


def test_runner_checks(envdir: Path, tmp_path: Path):
    w = tmp_path / "w"
    w.mkdir()
    (w / "test_a.py").write_text("def test_ok():\n    assert True\n\ndef test_bad():\n    assert False\n")
    env = checksmod.check_env(verify_dir=None, workspace=w, worktree=w, baseline="x",
                              extra=load_environment("calc").check_env())

    def leaf(tests):
        return parse_rubric({"schema": "evalfw.rubric/1", "title": "T", "requirements": [
            {"id": "R1", "criterion": "c", "check": {"tests": tests, "runner": "environment", "framework": "pytest"}}]
        }).check_leaves()[0]

    ok = checksmod.run_check(leaf("test_a.py::test_ok"), cwd=w, env=env, name_status=[], subdir="", log_dir=tmp_path / "l")
    assert ok.status == "met" and "framework=pytest marker=from-profile" in ok.output_excerpt
    res, cases = checksmod.run_test_cases(leaf("test_a.py"), cwd=w, env=env, log_dir=tmp_path / "l", report_dir=tmp_path / "r")
    assert res.status == "not_met" and cases == {"test_a.py::test_ok": "passed", "test_a.py::test_bad": "failed"}
    no_runner = checksmod.check_env(verify_dir=None, workspace=w, worktree=w, baseline="x")
    res = checksmod.run_check(leaf("test_a.py"), cwd=w, env=no_runner, name_status=[], subdir="", log_dir=tmp_path / "l")
    assert res.status == "unverifiable" and "no environment profile" in res.detail


def test_from_change_with_environment(repo: Path, envdir: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mine, "WORK_ROOT", tmp_path / "work")
    out = tmp_path / "t"
    mined = mine.from_change(source=repo, spec="HEAD", out_dir=out, runs=1, environment="calc")
    assert mined.validated_ok is True
    task = load_task(out)
    assert json.loads((out / "task.json").read_text())["environment"] == "calc"
    assert task.environment.name == "calc" and task.pin.setup_patches == [envdir / "calc" / "setup.patch"]
    leaves = task.rubric.check_leaves()
    assert leaves and all(n.check["runner"] == "environment" for n in leaves)
    # the runner's per-test report was used: the new test in test_calc.py is a check of its own
    assert "tests/test_calc.py::test_thousands" in {n.check["tests"] for n in leaves}
    # a pinned workspace gets the profile's setup patch
    w = ws.prepare(repo, tmp_path / "wt", pin=task.pin)
    try:
        assert (w.path / "build.cfg").read_text() == "env\n"
    finally:
        ws.cleanup(w)


# --- Gerrit --------------------------------------------------------------------------------------------------


@pytest.fixture
def gerrit(tmp_path: Path, monkeypatch):
    """A fake Gerrit server (a bare repo with refs/changes/45/12345/{1,2}) and a user clone of it."""
    monkeypatch.setattr(mine, "GERRIT_CACHE", tmp_path / "gerrit-cache")
    work = tmp_path / "author"
    work.mkdir()
    _git(work, "init", "-q")
    _commit(work, {"calc.py": "def parse(s):\n    return int(s)\n",
                   "tests/test_calc.py": "from calc import parse\n\ndef test_parse():\n    assert parse('3') == 3\n",
                   "tests/conftest.py": "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))\n"},
            "initial")
    server = tmp_path / "server.git"
    _git(tmp_path, "init", "-q", "--bare", str(server))
    _git(work, "push", "-q", str(server), "HEAD:refs/heads/master")
    ps1 = _commit(work, {"calc.py": "def parse(s):\n    return int(s.replace(',', ''))\n"}, "Accept separators\n\nChange-Id: I1")
    _git(work, "push", "-q", str(server), "HEAD:refs/changes/45/12345/1")
    _git(work, "reset", "-q", "--hard", "HEAD~1")
    _commit(work, {"calc.py": "def parse(s):\n    return int(s.replace(',', '').strip())\n",
                   "tests/test_calc.py": "from calc import parse\n\ndef test_parse():\n    assert parse('3') == 3\n\n"
                                         "def test_sep():\n    assert parse('1,000') == 1000\n"},
            "Accept separators\n\nChange-Id: I1")
    _git(work, "push", "-q", str(server), "HEAD:refs/changes/45/12345/2")
    user = tmp_path / "user"
    _git(tmp_path, "clone", "-q", "--no-local", str(server), str(user))  # only reachable objects, like a real clone
    return user, ps1


def test_parse_gerrit(repo: Path):
    ref = mine.parse_gerrit("https://review.example.com/c/team/proj/+/608818/7", repo)
    assert (ref.number, ref.patchset, ref.host, ref.project, ref.web) == \
        (608818, 7, "review.example.com", "team/proj", "https://review.example.com")
    assert mine.parse_gerrit("https://review.example.com/#/c/608818/", repo).number == 608818
    assert mine.parse_gerrit("gerrit:12345/2", repo).patchset == 2
    assert mine.parse_gerrit("12345", repo).number == 12345
    assert mine.parse_gerrit("HEAD~1", repo) is None and mine.parse_gerrit("a..b", repo) is None


def test_resolve_gerrit_change(gerrit):
    user, ps1 = gerrit
    refs_before = _git(user, "for-each-ref")
    ch = mine.resolve_change(user, "12345")
    assert ch.source == user.resolve() and ch.top != ch.source  # fetched into a private overlay
    assert ch.base == _git(user, "rev-parse", "HEAD") and ch.gerrit.endswith("/+/12345/2")
    assert any("differs from patchset 1" in w for w in ch.warnings)
    assert _git(user, "for-each-ref") == refs_before  # the user's repository is not written to
    assert subprocess.run(["git", "cat-file", "-e", ch.tip], cwd=user).returncode != 0  # the patchset is not there
    ch1 = mine.resolve_change(user, "12345/1")
    assert ch1.tip == ps1 and not ch1.warnings
    with pytest.raises(mine.MineError, match="no patchset 9"):
        mine.resolve_change(user, "12345/9")
    with pytest.raises(mine.MineError, match="not found"):
        mine.resolve_change(user, "gerrit:999")


def test_from_change_gerrit(gerrit, tmp_path: Path, monkeypatch):
    user, _ = gerrit
    monkeypatch.setattr(mine, "WORK_ROOT", tmp_path / "work")
    mined = mine.from_change(source=user, spec="12345", out_dir=tmp_path / "t", runs=1, python=PY)
    assert mined.validated_ok is True  # validated against the user's repository
    meta = json.loads((tmp_path / "t" / "task.json").read_text())
    assert meta["source"]["gerrit"].endswith("/12345/2")
    leaves = load_task(tmp_path / "t").rubric.check_leaves()
    assert {n.check["tests"] for n in leaves} == {"tests/test_calc.py::test_sep", "tests/test_calc.py::test_parse"}
    review = (tmp_path / "t" / "REVIEW.md").read_text()
    assert "differs from patchset 1" in review and f"-w {user.resolve()}" in review


# --- audit ----------------------------------------------------------------------------------------------------

PLAN = {"wrong": [{"name": "no separators", "description": "revert parse", "why_wrong": "misses 1,234"},
                  {"name": "first separator only", "description": "replace one comma", "why_wrong": "1,234,567"}],
        "correct": [{"name": "join", "description": "filter commas", "how_it_differs": "no str.replace"},
                    {"name": "renamed", "description": "parse_list instead of parse_many", "how_it_differs": "name"}]}
VARIANT_CODE = {  # keyed by the planned description, which is what the writer is told
    "revert parse": "def parse(s):\n    return int(s)\n\n\ndef parse_many(text):\n    return [parse(x) for x in text.split()]\n",
    "replace one comma": "def parse(s):\n    return int(s.replace(',', '', 1))\n\n\n"
                            "def parse_many(text):\n    return [parse(x) for x in text.split()]\n",
    "filter commas": "def parse(s):\n    return int(''.join(c for c in s if c != ','))\n\n\n"
            "def parse_many(text):\n    return list(map(parse, text.split()))\n",
    "parse_list instead of parse_many": "def parse(s):\n    return int(s.replace(',', ''))\n\n\ndef parse_list(text):\n    return [parse(x) for x in text.split()]\n",
}


class FakeSession:
    def __init__(self, cfg):
        self.cfg = cfg

    def send(self, text, timeout_s):
        if self.cfg.read_only:
            return TurnResult(status=FINISHED, final_text="```json\n" + json.dumps(PLAN) + "\n```")
        name = next(n for n in VARIANT_CODE if n in text.split("(Why")[0].split("(How")[0])
        (self.cfg.cwd / "calc.py").write_text(VARIANT_CODE[name])
        return TurnResult(status=FINISHED, final_text="done")


class FakeHarness:
    sessions: list = []

    @contextmanager
    def open_session(self, cfg):
        self.sessions.append(cfg)
        yield FakeSession(cfg)


class Model:
    def label(self):
        return "fake"


def test_audit_finds_gaps_and_strict_checks(repo: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mine, "WORK_ROOT", tmp_path / "work")
    monkeypatch.setattr(auditmod, "WORK_ROOT", tmp_path / "audit-work")
    monkeypatch.setenv("EVALFW_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    out = tmp_path / "t"
    mine.from_change(source=repo, spec="HEAD", out_dir=out, runs=1, python=PY, validate=False)
    harness = FakeHarness()
    result = auditmod.audit_task(load_task(out), repo, harness=harness, model=Model(), n_wrong=2, n_correct=2)
    findings = "\n".join(result.findings)
    assert "gap: wrong variant 'first-separator-only'" in findings  # the tests only try one separator
    assert "too strict?: R1.2 fails the correct variant 'renamed'" in findings  # test_many imports parse_many
    assert "no-separators" not in findings and "'join'" not in findings
    assert not result.ok
    # writers got the executor's sandbox (bwrap is available here), with the task directory hidden
    writers = [c for c in harness.sessions if not c.read_only]
    if writers[0].sandbox is not None:
        assert out.resolve() in writers[0].sandbox.hide
    # variants are saved and rerun without an LLM
    saved = auditmod.load_variants(load_task(out))
    assert sorted(v.name for v in saved) == ["first-separator-only", "join", "no-separators", "renamed"]
    again = auditmod.audit_task(load_task(out), repo)
    assert again.findings == result.findings
    assert "## Audit (`evalfw task audit`)" in (out / "REVIEW.md").read_text()
    assert (out / "audit" / "report.md").is_file()
    assert not list((tmp_path / "worktrees").iterdir())  # variant clones are cleaned up


def test_jvm_reports_from_an_earlier_run_are_not_read(tmp_path: Path):
    """Surefire writes reports at the end of a run; the next run can start a moment later."""
    w = tmp_path / "w"
    reports = w / "mod" / "target" / "surefire-reports"
    reports.mkdir(parents=True)
    (w / "pom.xml").write_text("<project/>")
    (reports / "TEST-a.OldTest.xml").write_text('<testsuite><testcase classname="a.OldTest" name="t"/></testsuite>')
    fake_mvn = tmp_path / "bin" / "mvn"
    fake_mvn.parent.mkdir()
    fake_mvn.write_text("#!/bin/bash\nmkdir -p mod/target/surefire-reports\n"
                        "echo '<testsuite><testcase classname=\"a.NewTest\" name=\"t\"/></testsuite>' "
                        "> mod/target/surefire-reports/TEST-a.NewTest.xml\necho 'Tests run: 1'\n")
    fake_mvn.chmod(0o755)
    env = checksmod.check_env(verify_dir=None, workspace=w, worktree=w, baseline="x")
    env["PATH"] = f"{fake_mvn.parent}:{env['PATH']}"
    node = parse_rubric({"schema": "evalfw.rubric/1", "title": "T", "requirements": [
        {"id": "R1", "criterion": "c", "check": {"tests": "NewTest", "framework": "maven"}}]}).check_leaves()[0]
    res, cases = checksmod.run_test_cases(node, cwd=w, env=env, log_dir=tmp_path / "l", report_dir=tmp_path / "r")
    assert res.status == "met" and cases == {"NewTest#t": "passed"}
