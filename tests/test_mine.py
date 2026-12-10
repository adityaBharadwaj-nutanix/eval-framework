"""Pinned tasks (task.json) and `evalfw task from-change`."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from evalfw import mine
from evalfw import workspace as ws
from evalfw.rubric import parse_rubric
from evalfw.task import TaskError, load_task
from evalfw.task_tools import validate

PY = sys.executable  # has pytest (dev dependency)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


CONFTEST = "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """base: parse() without thousands separators; fix: parse() accepts '1,234', with tests."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _commit(r, {"calc.py": "def parse(s):\n    return int(s)\n",
                "tests/conftest.py": CONFTEST,
                "tests/test_calc.py": "from calc import parse\n\n\ndef test_parse():\n    assert parse('3') == 3\n",
                "tests/test_other.py": "def test_other():\n    assert 1 + 1 == 2\n"}, "initial")
    _commit(r, {"calc.py": "SEPARATOR_CHARS = ','\n\n\ndef parse(s):\n    return int(s.replace(SEPARATOR_CHARS, ''))\n\n\n"
                           "def parse_many(text):\n    return [parse(x) for x in text.split()]\n",
                "tests/test_calc.py": "from calc import parse\n\n\ndef test_parse():\n    assert parse('3') == 3\n\n\n"
                                      "def test_thousands():\n    assert parse('1,234') == 1234\n",
                "tests/test_many.py": "from calc import parse_many\n\n\ndef test_many():\n    assert parse_many('1 2') == [1, 2]\n",
                "tests/test_other.py": "def test_other():\n    assert 2 + 2 == 4\n",
                "tests/data/sample.txt": "1,234\n"},
            "Accept thousands separators in parse()\n\nparse('1,234') used to raise ValueError.")
    return r


# --- pinned workspaces ----------------------------------------------------------------------------------


def test_pinned_prepare_starts_at_base_with_setup_patch_and_ignores_local_state(repo: Path, tmp_path: Path):
    base = _git(repo, "rev-parse", "HEAD~1")
    (repo / "calc.py").write_text("local edit\n")  # uncommitted: must not be carried
    (repo / "untracked.txt").write_text("x")
    setup = tmp_path / "setup.patch"
    setup.write_text("diff --git a/.mvn/maven.config b/.mvn/maven.config\nnew file mode 100644\n--- /dev/null\n"
                     "+++ b/.mvn/maven.config\n@@ -0,0 +1 @@\n+-Dfoo=bar\n")
    w = ws.prepare(repo / "tests", tmp_path / "wt", pin=ws.Pin(base=base[:10], workdir="", setup_patches=[setup]))
    try:
        assert w.pinned and w.source_head == base
        assert w.agent_cwd == w.path  # the task's workdir, not where --workspace pointed
        assert (w.path / "calc.py").read_text() == "def parse(s):\n    return int(s)\n"
        assert not (w.path / "untracked.txt").exists()
        assert (w.path / ".mvn" / "maven.config").read_text() == "-Dfoo=bar\n"
        # the setup patch is part of the baseline, so it is never attributed to the agent
        assert ws.capture_changes(w, tmp_path / "ev").empty
        # the later commit (the fix) is not in the clone's history
        log = _git(w.path, "log", "--all", "--format=%s")
        assert "Accept thousands" not in log
        assert w.to_dict()["pinned"] and w.to_dict()["setup_patches"] == [str(setup)]
    finally:
        ws.cleanup(w)


def test_pinned_prepare_refuses_a_missing_base(repo: Path, tmp_path: Path):
    with pytest.raises(ws.WorkspaceError, match="pinned to base commit deadbeef"):
        ws.prepare(repo, tmp_path / "wt", pin=ws.Pin(base="deadbeefdeadbeef"))


def test_pinned_prepare_uses_workdir(repo: Path, tmp_path: Path):
    base = _git(repo, "rev-parse", "HEAD~1")
    w = ws.prepare(repo, tmp_path / "wt", pin=ws.Pin(base=base, workdir="tests"))
    try:
        assert w.agent_cwd == w.path / "tests" and w.source_subdir == "tests"
    finally:
        ws.cleanup(w)


def _task_dir(tmp_path: Path, meta: dict | None, setup: str | None = None) -> Path:
    d = tmp_path / "task"
    d.mkdir()
    (d / "prompt.md").write_text("Do it.\n")
    (d / "rubric.json").write_text(json.dumps({"schema": "evalfw.rubric/1", "title": "T",
                                               "requirements": [{"id": "R1", "criterion": "c"}]}))
    if meta is not None:
        (d / "task.json").write_text(json.dumps(meta))
    if setup is not None:
        (d / "setup.patch").write_text(setup)
    return d


def test_task_json_is_loaded_and_validated(tmp_path: Path):
    base = "a" * 40
    t = load_task(_task_dir(tmp_path, {"schema": "evalfw.task/1", "source": {"base": base, "jira": "ENG-1"},
                                       "workdir": "sub"}, setup="x"))
    assert t.pin.base == base and t.pin.workdir == "sub" and t.pin.setup_patches == [t.dir / "setup.patch"]
    assert t.to_dict()["pinned_base"] == base


@pytest.mark.parametrize("meta, error", [
    ({"schema": "evalfw.task/1", "source": {}}, "source.base"),
    ({"schema": "nope", "source": {"base": "a" * 40}}, "schema"),
    ({"schema": "evalfw.task/1", "source": {"base": "a" * 40}, "workdir": "../x"}, "workdir"),
    ({"schema": "evalfw.task/1", "source": {"base": "a" * 40, "extra": 1}}, "unknown key source.extra"),
])
def test_task_json_errors(tmp_path: Path, meta, error):
    with pytest.raises(TaskError, match=error):
        load_task(_task_dir(tmp_path, meta))


def test_setup_patch_needs_task_json(tmp_path: Path):
    with pytest.raises(TaskError, match="needs a task.json"):
        load_task(_task_dir(tmp_path, None, setup="x"))


# --- resolving and splitting a change ---------------------------------------------------------------------


def test_resolve_change_commit_range_and_merge(repo: Path):
    ch = mine.resolve_change(repo, "HEAD")
    assert ch.base == _git(repo, "rev-parse", "HEAD~1") and ch.commits == [_git(repo, "rev-parse", "HEAD")]
    assert ch.subject() == "Accept thousands separators in parse()"
    rng = mine.resolve_change(repo, "HEAD~1..HEAD")
    assert rng.base == ch.base and rng.tip == ch.tip
    with pytest.raises(mine.MineError, match="not an ancestor"):
        mine.resolve_change(repo, "HEAD..HEAD~1")
    with pytest.raises(mine.MineError, match="root commit"):
        mine.resolve_change(repo, "HEAD~1")
    _git(repo, "checkout", "-qb", "side", "HEAD~1")
    _commit(repo, {"side.txt": "s\n"}, "side")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    with pytest.raises(mine.MineError, match=r"merge commit.*\^1\.\."):
        mine.resolve_change(repo, "HEAD")


def test_history_warnings_find_a_revert_of_the_change(repo: Path):
    fix = _git(repo, "rev-parse", "HEAD")
    _git(repo, "revert", "--no-edit", fix)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "cherry-pick", fix)  # the change, applied again
    ch = mine.resolve_change(repo, "HEAD")
    warnings = mine.history_warnings(ch, jira="thousands")
    assert any("exact reverse" in w for w in warnings) or any("same change" in w for w in warnings)
    assert any("mention thousands" in w for w in warnings)


@pytest.mark.parametrize("path, expected", [
    ("tests/test_calc.py", True), ("pkg/test_x.py", True), ("pkg/x_test.py", True), ("pkg/tests/data/a.json", True),
    ("module/src/test/java/a/FooTest.java", True), ("module/src/test/resources/x.xml", True), ("pkg/a_test.go", True),
    ("web/a.spec.ts", True), ("calc.py", False), ("latest/x.py", False), ("src/main/java/Tester.java", False),
    ("contests/x.py", False),
])
def test_is_test_path(path, expected):
    assert mine.is_test_path(path, mine.DEFAULT_TEST_GLOBS) is expected


def test_split_change_and_reference_patch(repo: Path):
    ch = mine.resolve_change(repo, "HEAD")
    files = mine.split_change(ch, mine.DEFAULT_TEST_GLOBS)
    assert {f.rel for f in files if not f.test} == {"calc.py"}
    assert {f.rel for f in files if f.test} == {"tests/test_calc.py", "tests/test_many.py", "tests/test_other.py",
                                               "tests/data/sample.txt"}
    patch = mine.reference_patch(ch, files).decode()
    assert "calc.py" in patch and "tests/" not in patch


def test_split_change_refuses_files_outside_workdir(repo: Path):
    ch = mine.resolve_change(repo / "tests", "HEAD")
    assert ch.workdir == "tests"
    with pytest.raises(mine.MineError, match="outside the task's directory"):
        mine.split_change(ch, mine.DEFAULT_TEST_GLOBS)


def test_check_for_test_file_frameworks():
    files = {"pom.xml", "core/pom.xml", "go.mod", "lib/build.gradle"}
    exists = files.__contains__
    assert mine.check_for_test_file("tests/test_a.py", exists, python="py3") == \
        ("python", {"tests": "tests/test_a.py", "python": "py3"})
    assert mine.check_for_test_file("tests/helpers.py", exists) is None
    assert mine.check_for_test_file("core/src/test/java/x/FooTest.java", exists) == \
        ("maven", {"tests": "FooTest", "framework": "maven", "args": "-pl core -am"})
    assert mine.check_for_test_file("lib/src/test/java/x/BarTests.java", exists) == \
        ("gradle", {"tests": "BarTests", "framework": "gradle", "cwd": "lib"})
    assert mine.check_for_test_file("pkg/sub/a_test.go", exists, args="-v") == \
        ("go", {"tests": "./pkg/sub", "framework": "go", "args": "-count=1 -v"})
    assert mine.check_for_test_file("web/a.spec.ts", exists) is None


def test_classify():
    assert mine.classify(["not_met"] * 3, ["met"] * 3)[0] == mine.F2P
    assert mine.classify(["met"] * 3, ["met"] * 3)[0] == mine.P2P
    assert "flaky" in mine.classify(["not_met"] * 3, ["met", "not_met", "met"])[1]
    assert "environment" in mine.classify(["unverifiable"], ["met"])[1]
    assert "fails before and after" in mine.classify(["not_met"], ["not_met"])[1]
    assert "fails after" in mine.classify(["met"], ["not_met"])[1]


# --- screens ----------------------------------------------------------------------------------------------


def test_candidate_names():
    lines = ["def parse_many(text):", "class FancyParser(Base):", "    SEPARATOR_CHARS = ','",
             "parser.add_argument('--log-to-stderr')", "def x():", "    def __init__(self):",
             "    public static List<String> buildFilter(Request r) {", "func (s *Srv) HandleThing(w Writer) {"]
    names = mine.candidate_names(lines, ["pkg/new_helpers.py", "README.md"])
    assert names == {"parse_many", "FancyParser", "SEPARATOR_CHARS", "--log-to-stderr", "buildFilter", "HandleThing",
                     "new_helpers"}


def test_new_names_excludes_names_present_at_base(repo: Path):
    ch = mine.resolve_change(repo, "HEAD")
    files = mine.split_change(ch, mine.DEFAULT_TEST_GLOBS)
    names = mine.new_names(ch, mine.reference_patch(ch, files).decode(), files)
    assert names == ["SEPARATOR_CHARS", "parse_many"]  # parse() already existed


def test_leak_screen():
    fix = ["    # Escape literal entity names so that regex metacharacters match themselves", "def _literal_pattern(n):"]
    prompt = ("# Bug\n\nVM names with brackets are not masked. Escape literal entity names so that regex metacharacters "
              "match themselves.\nAdd `_literal_pattern`. Also add a `--log-to-stderr` flag.")
    found = mine.leak_screen(prompt, ["_literal_pattern", "--log-to-stderr"], fix, stated={"--log-to-stderr"})
    assert len(found) == 3
    assert found[0]["phrases"] == ["escape literal entity names so that regex metacharacters match themselves"]
    assert found[1]["names"] == ["_literal_pattern"]
    assert found[2]["stated"] == ["--log-to-stderr"] and not found[2]["names"]


def _cand(i, rel, outcome, framework="python"):
    return mine.Candidate(id=f"T{i}", rel=rel, framework=framework, check={"tests": rel}, outcome=outcome)


def test_fixed_requirements_and_assembly():
    f2p = [_cand(1, "a/test_a.py", mine.F2P), _cand(2, "a/test_b.py", mine.F2P)]
    p2p = [_cand(3, "a/test_c.py", mine.P2P)]
    fixed = mine.fixed_requirements(f2p + p2p + [_cand(4, "a/test_d.py", mine.DROPPED)])
    assert [r["id"] for r in fixed] == ["R1", "R2"] and fixed[1]["prereqs"] == ["R1"]
    assert [c.leaf for c in f2p + p2p] == ["R1.1", "R1.2", "R2"]
    rubric, notes = mine.assemble_rubric(
        "T", fixed, [{"id": "R3", "criterion": "tests added", "type": "process", "check": {"cmd": "true"}}],
        {"R1.1": "Masks names with brackets."}, [{"id": "P1", "criterion": "small diff"}])
    r = parse_rubric(rubric)
    assert r.draft and [n.id for n in r.check_leaves()] == ["R1.1", "R1.2", "R2"]
    assert r.by_id()["R1.1"].criterion == "Masks names with brackets."
    assert r.by_id()["R3"].check is None and any("R3" in n for n in notes)
    assert mine.fixed_requirements([]) == []
    rubric, notes = mine.assemble_rubric("T", [], [])
    assert rubric["requirements"][0]["criterion"].startswith("TODO") and notes


# --- the whole command ------------------------------------------------------------------------------------


def test_from_change_end_to_end(repo: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mine, "WORK_ROOT", tmp_path / "work")
    jira = tmp_path / "issue.md"
    jira.write_text("parse() fails on 1,234\n")
    out = tmp_path / "tasks" / "eng-1"
    mined = mine.from_change(source=repo, spec="HEAD", out_dir=out, jira="ENG-1", jira_file=jira, runs=2, python=PY)
    assert mined.validated_ok is True

    task = load_task(out)
    assert task.pin.base == _git(repo, "rev-parse", "HEAD~1")
    meta = json.loads((out / "task.json").read_text())
    assert meta["source"]["change"] == _git(repo, "rev-parse", "HEAD") and meta["source"]["jira"] == "ENG-1"
    assert (out / "verify" / "tests" / "test_many.py").is_file() and (out / "verify" / "tests" / "data" / "sample.txt").is_file()
    assert "tests/" not in (out / "reference.patch").read_text()

    rubric = task.rubric
    assert rubric.draft
    leaves = {n.id: n for n in rubric.check_leaves()}
    # per test: test_thousands (new) and test_many (new name) fail before and pass after; test_parse, in the same
    # file as test_thousands, passes both and becomes a guard, like test_other.py
    assert {n.check["tests"] for n in leaves.values() if n.check["baseline"] == "fail"} == \
        {"tests/test_calc.py::test_thousands", "tests/test_many.py::test_many"}
    assert sorted(n.check["tests"] for n in leaves.values() if n.check["baseline"] == "pass") == \
        ["tests/test_calc.py::test_parse", "tests/test_other.py"]
    assert all("tests/data/sample.txt" in n.check["copy"] for n in leaves.values())
    assert rubric.by_id()["R1.1"].criterion == "Thousands (`test_thousands`)"

    review = (out / "REVIEW.md").read_text()
    assert "`tests/test_many.py` (leaves R1.2) uses `parse_many`" in review  # interface screen
    assert "| R1.1 | &nbsp;&nbsp;`test_thousands` |" in review
    assert "names `SEPARATOR_CHARS`" not in review  # commit message does not use it
    assert "tests/data/sample.txt" in review  # support file, copied but not run
    assert "## Validation" in review and "| R1.1 | fail |" in review
    assert "parse() fails on 1,234" in (out / "prompt.md").read_text()
    assert any(line.startswith("Validate   OK") for line in mined.summary)

    # the agent's view: a pinned run of this task starts at the base whatever the repo's HEAD is
    _commit(repo, {"later.txt": "x\n"}, "later work")
    ok, text = validate(load_task(out), repo, tmp_path / "revalidate")
    assert ok, text


def test_from_change_refuses_a_non_empty_out_dir(repo: Path, tmp_path: Path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "x").write_text("x")
    with pytest.raises(mine.MineError, match="not empty"):
        mine.from_change(source=repo, spec="HEAD", out_dir=out)


def test_from_change_falls_back_when_the_llm_fails(repo: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mine, "WORK_ROOT", tmp_path / "work")

    class Broken:
        def open_session(self, cfg):
            raise RuntimeError("no API")

    class Model:
        def label(self):
            return "m"

    mined = mine.from_change(source=repo, spec="HEAD", out_dir=tmp_path / "t", runs=1, python=PY, harness=Broken(),
                             model=Model(), validate=False)
    assert "drafting with m failed" in (tmp_path / "t" / "REVIEW.md").read_text()
    assert "DRAFT, written without an LLM" in (tmp_path / "t" / "prompt.md").read_text()
    assert mined.validated_ok is None


def test_from_change_file_granularity(repo: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mine, "WORK_ROOT", tmp_path / "work")
    mine.from_change(source=repo, spec="HEAD", out_dir=tmp_path / "t", runs=1, python=PY, granularity="file",
                     validate=False)
    leaves = load_task(tmp_path / "t").rubric.check_leaves()
    tests = sorted((str(n.check["tests"]), n.check["baseline"]) for n in leaves)
    # test_calc.py: only its failing test is selected; test_many.py: the whole file
    assert tests == [("tests/test_calc.py::test_parse", "pass"), ("tests/test_calc.py::test_thousands", "fail"),
                     ("tests/test_many.py", "fail"), ("tests/test_other.py", "pass")]


def test_case_parsers():
    from evalfw import checks

    xml = """<testsuites><testsuite>
      <testcase classname="tests.test_x.TestX" name="test_a"/>
      <testcase classname="tests.test_x" name="test_b[1]"><failure message="x"/></testcase>
      <testcase classname="tests.test_x" name="test_c"><skipped/></testcase>
    </testsuite></testsuites>"""
    cases = checks._junit_cases(xml)
    assert cases == [("tests.test_x.TestX", "test_a", "passed"), ("tests.test_x", "test_b[1]", "failed"),
                     ("tests.test_x", "test_c", "skipped")]
    assert checks._pytest_selector("tests/test_x.py", "tests.test_x.TestX", "test_a") == "tests/test_x.py::TestX::test_a"
    assert checks._pytest_selector("tests/test_x.py", "test_x", "test_b") == "tests/test_x.py::test_b"
    out = "\n".join(json.dumps(e) for e in [
        {"Action": "run", "Test": "TestA"}, {"Action": "pass", "Test": "TestA"}, {"Action": "fail", "Test": "TestB/sub"},
        {"Action": "fail", "Test": "TestB"}, {"Action": "pass"}])
    assert checks._go_cases(out, "./pkg") == ({"./pkg:^TestA$": "passed", "./pkg:^TestB$": "failed"}, True)


def test_resolve_cases_and_humanize():
    def res(status):
        return mine.CheckResult("T1", "tests", status, "")

    c = mine.Candidate(id="T1", rel="t/test_a.py", framework="python", check={"tests": "t/test_a.py"})
    c.before, c.after = [res("not_met")] * 2, [res("met")] * 2
    c.before_cases = [None, {"t/test_a.py::test_old": "passed", "t/test_a.py::test_new": "failed"}]
    c.after_cases = [{"t/test_a.py::test_old": "passed", "t/test_a.py::test_new": "passed",
                      "t/test_a.py::test_skip": "skipped"}] * 2
    mine.resolve_cases(c, 'def test_new():\n    """Masks literal names."""\n')
    by = {u.label: u for u in c.cases}
    assert by["test_new"].outcome == mine.F2P and by["test_new"].criterion == "Masks literal names. (`test_new`)"
    assert by["test_old"].outcome == mine.DROPPED and "flaky" in by["test_old"].reason  # failed with the file once
    assert by["test_skip"].outcome == mine.DROPPED and "skipped" in by["test_skip"].reason
    assert mine._humanize("testFilterWithBraces") == "Filter with braces"
    assert mine._humanize("TestX::test_storage_pool_metachars[a]") == "Storage pool metachars"
