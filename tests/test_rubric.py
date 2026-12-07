import copy
import json
import subprocess
from pathlib import Path

import pytest

from evalfw import checks as checksmod
from evalfw import workspace as ws
from evalfw.harness.base import ModelSpec, SessionConfig
from evalfw.harness.replay import ReplayHarness
from evalfw.judge.prompt import JudgeContext, build_judge_prompt
from evalfw.judge.schema import JudgeOutputError, parse_rubric_verdict
from evalfw.report import render_markdown
from evalfw.rubric import RubricError, expected_baseline, parse_rubric, score_rubric
from evalfw.scoring import compute_score
from evalfw.task import load_task, visibility_warning
from evalfw.task_tools import validate

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "fizzbuzz"


def _rubric(**over):
    raw = {
        "schema": "evalfw.rubric/1",
        "title": "T",
        "requirements": [
            {"id": "R1", "criterion": "exists", "weight": 1, "gate": True, "check": {"cmd": "true"}},
            {"id": "R2", "criterion": "works", "weight": 3, "prereqs": ["R1"], "children": [
                {"id": "R2.a", "criterion": "a", "weight": 1},
                {"id": "R2.b", "criterion": "b", "weight": 1},
            ]},
            {"id": "R3", "criterion": "tests", "weight": 2},
        ],
        "preferences": [{"id": "P1", "criterion": "nice"}],
    }
    raw.update(over)
    return raw


def _all(rubric, status="met", **override):
    st = {n.id: status for n in rubric.leaves(include_preferences=False)}
    st.update(override)
    return st


# --- parsing / validation ---------------------------------------------------------------


def test_example_task_rubric_is_valid():
    task = load_task(EXAMPLE)
    r = task.rubric
    assert [n.id for n in r.house] == ["H1", "H2", "H3", "H4", "H5"]
    assert {n.id for n in r.check_leaves()} == {"R1", "R2.a", "R2.b", "R3"}
    assert {"R4", "R5", "R6", "H1", "P1", "P2"} <= {n.id for n in r.judge_leaves()}
    assert task.verify_dir is not None and task.reference_patch is not None
    assert r.hash == parse_rubric(json.loads((EXAMPLE / "rubric.json").read_text())).hash


@pytest.mark.parametrize(
    "mutate,message",
    [
        (lambda r: r["requirements"].append({"id": "R1", "criterion": "dup"}), "duplicate node id"),
        (lambda r: r["requirements"][2].update(prereqs=["R9"]), "unknown prereq"),
        (lambda r: (r["requirements"][1]["children"][0].update(prereqs=["R3"]), r["requirements"][2].update(prereqs=["R2"])),
         "prerequisite cycle"),
        (lambda r: r["requirements"][2].update(id="H1"), "reserved"),
        (lambda r: r["requirements"][1].update(check={"cmd": "x"}), "only leaves"),
        (lambda r: r["requirements"][0]["check"].update(baseline="maybe"), "baseline"),
        (lambda r: r["requirements"][2].update(prereqs=["P1"]), "is a preference"),
        (lambda r: r["requirements"][1]["children"][0].update(prereqs=["R2"]), "ancestor"),
        (lambda r: r.update(house_share=1.5), "house_share"),
        (lambda r: r["requirements"][2].update(color="red"), "unknown keys"),
    ],
)
def test_invalid_rubrics_are_rejected(mutate, message):
    raw = _rubric()
    mutate(raw)
    with pytest.raises(RubricError, match=message):
        parse_rubric(raw)


def test_hash_changes_with_content():
    a = parse_rubric(_rubric())
    raw = _rubric()
    raw["requirements"][2]["weight"] = 3
    assert parse_rubric(_rubric()).hash == a.hash
    assert parse_rubric(raw).hash != a.hash


def test_expected_baseline_defaults():
    raw = _rubric(house_overrides={"H1": {"check": {"cmd": "make test"}}})
    raw["requirements"][2]["check"] = {"unchanged": ["tests/**"]}
    r = parse_rubric(raw).by_id()
    assert expected_baseline(r["R1"]) == "fail"
    assert expected_baseline(r["H1"]) == "pass"
    assert expected_baseline(r["R3"]) == "pass"


# --- scoring ------------------------------------------------------------------------------


def test_all_met_scores_100():
    r = parse_rubric(_rubric())
    s = score_rubric(r, _all(r), pass_threshold=70)
    assert (s["final"], s["verdict"], s["gates_failed"]) == (100.0, "PASS", [])


def test_tree_partial_credit_and_house_share():
    r = parse_rubric(_rubric())
    s = score_rubric(r, _all(r, **{"R2.a": "partially_met", "R3": "not_met"}), pass_threshold=70)
    # R2 = (0.5 + 1)/2 = 0.75 ; requirements = (1*1 + 3*0.75 + 2*0)/6 = 0.5417 ; house = 1 -> no penalty
    assert s["nodes"]["R2"]["status"] == "partially_met" and s["nodes"]["R2"]["score"] == 75.0
    assert s["requirements_score"] == pytest.approx(54.2, abs=0.05)
    assert s["final"] == pytest.approx(54.2, abs=0.05) and s["house_penalty"] == 0


def test_house_standards_only_penalise():
    r = parse_rubric(_rubric())
    # empty change: requirements all fail, house standards vacuously met -> 0, not 25
    empty = _all(r, "not_met", H1="met", H2="met", H3="met")
    assert score_rubric(r, empty, pass_threshold=70)["final"] == 0.0
    # perfect requirements, house standards at 60% -> 25% * 40% = 10% penalty
    weights = {"H1": 3, "H2": 3, "H3": 2, "H4": 2, "H5": 2}  # (3+3+0+1+1)/12 = 66.7% met
    st = _all(r, H1="met", H2="met", H3="not_met", H4="partially_met", H5="partially_met")
    met = (3 + 3 + 0 + 1 + 1) / sum(weights.values())
    s = score_rubric(r, st, pass_threshold=70)
    assert s["house_score"] == pytest.approx(met * 100, abs=0.05)
    assert s["final"] == pytest.approx(100 * (1 - 0.25 * (1 - met)), abs=0.05)


def test_unverifiable_leaves_are_left_out():
    r = parse_rubric(_rubric(house_share=0))
    s = score_rubric(r, _all(r, R3="unverifiable"), pass_threshold=70)
    assert s["final"] == 100.0 and s["unverifiable"] == ["R3"]


def test_prereq_failure_blocks_dependents_and_gate_fails_run():
    r = parse_rubric(_rubric(house_share=0))
    s = score_rubric(r, _all(r, R1="not_met"), pass_threshold=0)
    assert s["nodes"]["R2"]["status"] == "blocked" and s["nodes"]["R2"]["blocked_by"] == ["R1"]
    # R1 = 0 (w1), R2 blocked = 0 (w3), R3 = 1 (w2) -> 33.3
    assert s["final"] == pytest.approx(33.3, abs=0.05)
    assert s["gates_failed"] == ["R1"] and s["verdict"] == "FAIL"


def test_preferences_are_not_scored():
    r = parse_rubric(_rubric(house_share=0))
    st = _all(r)
    st["P1"] = "not_met"
    assert score_rubric(r, st, pass_threshold=70)["final"] == 100.0


def test_free_mode_ignores_unverifiable_scores():
    v = {
        "user_criteria": [{"id": "U1", "weight": 3, "status": "met", "score": 90},
                          {"id": "U2", "weight": 3, "status": "unverifiable", "score": 0}],
        "judge_criteria": [], "holistic_score": None,
    }
    s = compute_score(v, user_weight=0.7)
    assert s["final"] == 90.0 and s["unverifiable"] == ["U2"]


# --- checks -------------------------------------------------------------------------------


def test_glob_match():
    assert checksmod.glob_match("tests/a/b.py", "tests/**")
    assert checksmod.glob_match(".github/x.yml", ".github/**")
    assert checksmod.glob_match("setup.cfg", "setup.cfg")
    assert not checksmod.glob_match("src/tests.py", "tests/**")


def test_unchanged_check():
    node = parse_rubric(_rubric()).by_id()["R1"]
    node.check = {"unchanged": ["tests/**"]}
    added_only = [("A", "tests/test_new.py"), ("M", "src/x.py")]
    assert checksmod.run_unchanged(node, added_only).status == "met"
    edited = [("M", "tests/test_old.py")]
    assert checksmod.run_unchanged(node, edited).status == "not_met"
    renamed = [("R100", "tests/test_old.py -> tests/gone.py")]
    assert checksmod.run_unchanged(node, renamed).status == "not_met"
    # patterns are relative to the workspace subdirectory
    assert checksmod.run_unchanged(node, [("M", "pkg/tests/t.py")], "pkg").status == "not_met"
    assert checksmod.run_unchanged(node, [("M", "other/tests/t.py")], "pkg").status == "met"


@pytest.mark.parametrize("cmd,status", [("true", "met"), ("exit 3", "not_met"), ("no-such-cmd-xyz", "unverifiable"),
                                        ("sleep 5", "not_met")])
def test_command_check_statuses(tmp_path, cmd, status):
    node = parse_rubric(_rubric()).by_id()["R1"]
    node.check = {"cmd": cmd, "timeout_s": 1}
    res = checksmod.run_command(node, tmp_path, dict(**__import__("os").environ), tmp_path / "logs")
    assert res.status == status
    assert Path(res.log_path).exists()


# --- judge prompt / verdict ---------------------------------------------------------------


def _ctx(rubric=None, checks=()):
    return JudgeContext(
        task_prompt="do it", expected_outcomes="notes", workspace="/w", worktree_root="/w", baseline_commit="b",
        result_commit="r", executor_harness="SECRET-HARNESS", executor_model="SECRET-MODEL", executor_status="finished",
        executor_error=None, executor_final_message="done", rubric=rubric, check_results=list(checks),
    )


def test_judge_prompts_hide_executor_identity():
    r = parse_rubric(_rubric())
    for ctx in (_ctx(), _ctx(r)):
        text = build_judge_prompt(ctx)
        assert "SECRET-HARNESS" not in text and "SECRET-MODEL" not in text


def test_rubric_prompt_lists_only_judge_leaves():
    r = parse_rubric(_rubric())
    text = build_judge_prompt(_ctx(r, [{"id": "R1", "status": "met", "detail": "exit 0", "command": "true"}]))
    assert "decided by deterministic check: **met (exit 0)**" in text
    assert "Grade **every** leaf marked \"grade this\", and only those: R2.a, R2.b, R3, H1, H2, H3, H4, H5, P1." in text
    assert "<grader_notes>" in text


def test_rubric_verdict_requires_every_leaf():
    ids = ["R2.a", "R3"]
    good = {"grades": [{"id": "R2.a", "status": "Met"}, {"id": "R3", "status": "partial"}, {"id": "R1", "status": "met"}],
            "mergeability": {"mergeable_as_is": False, "estimated_fix_minutes": 20, "blocking_issues": ["x"]}}
    v = parse_rubric_verdict(json.dumps(good), required_ids=ids)
    assert v["grades"]["R2.a"]["status"] == "met" and v["grades"]["R3"]["status"] == "partially_met"
    assert v["ignored_grades"] == ["R1"] and v["mergeability"]["estimated_fix_minutes"] == 20
    bad = copy.deepcopy(good)
    bad["grades"] = bad["grades"][:1]
    with pytest.raises(JudgeOutputError, match="missing grades for leaves: R3"):
        parse_rubric_verdict(json.dumps(bad), required_ids=ids)


# --- workspace, replay harness, task tools ------------------------------------------------


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    (r / "README.md").write_text("hi\n")
    (r / ".gitignore").write_text("__pycache__/\n")
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "init")
    return r


def test_replay_harness_noop_and_reference(repo, tmp_path):
    w = ws.prepare(repo, tmp_path / "wt")
    try:
        patch = tmp_path / "ref.patch"
        (w.path / "hello.txt").write_text("hello\n")
        _git(w.path, "add", "-A")
        patch.write_text(_git(w.path, "diff", "--cached"))
        _git(w.path, "reset", "-q", "--hard")
        h = ReplayHarness()
        noop = h.open_session(SessionConfig("executor", w.agent_cwd, ModelSpec("noop"), tmp_path / "t1.jsonl"))
        assert noop.send("x", 10).ok and not (w.path / "hello.txt").exists()
        ref = h.open_session(SessionConfig("executor", w.agent_cwd, ModelSpec("reference", {"patch": str(patch)}),
                                           tmp_path / "t2.jsonl"))
        turn = ref.send("x", 10)
        assert turn.ok and (w.path / "hello.txt").read_text() == "hello\n" and "hello.txt" in turn.final_text
        # checks' debris is removed, the executor's result is kept
        ws.capture_changes(w, tmp_path / "ev")
        (w.path / "debris.txt").write_text("x")
        assert ws.restore_result(w) == ["debris.txt"]
        assert not (w.path / "debris.txt").exists() and (w.path / "hello.txt").exists()
    finally:
        ws.cleanup(w)


def _write_task(d: Path, check_cmd: str):
    (d / "verify").mkdir(parents=True)
    (d / "prompt.md").write_text("# Make hello\nCreate hello.txt containing hello.\n")
    (d / "verify" / "check.sh").write_text("grep -qx hello hello.txt\n")
    raw = _rubric(house_share=0)
    raw["requirements"] = [
        {"id": "R1", "criterion": "hello.txt says hello", "type": "behaves", "check": {"cmd": check_cmd}},
        {"id": "R2", "criterion": "README untouched", "check": {"unchanged": ["README.md"]}},
    ]
    raw["preferences"] = []
    (d / "rubric.json").write_text(json.dumps(raw))
    (d / "reference.patch").write_text(
        "diff --git a/hello.txt b/hello.txt\nnew file mode 100644\n--- /dev/null\n+++ b/hello.txt\n@@ -0,0 +1 @@\n+hello\n"
    )


def test_validate_runs_checks_on_baseline_and_reference(repo, tmp_path):
    good = tmp_path / "good-task"
    _write_task(good, 'bash "$EVALFW_VERIFY_DIR/check.sh"')
    ok, text = validate(load_task(good), repo, tmp_path / "v1")
    assert ok, text
    assert "| R1 | fail | not_met (exit 2) | met (exit 0) | OK |" in text
    weak = tmp_path / "weak-task"
    _write_task(weak, "true")  # passes on the untouched workspace: does not test the task
    ok, text = validate(load_task(weak), repo, tmp_path / "v2")
    assert not ok and "does not test the task" in text
    assert _git(repo, "worktree", "list").count("\n") == 1  # validation worktrees removed


def test_visibility_warning(repo, tmp_path):
    inside = repo / "tasks" / "t"
    _write_task(inside, "true")
    assert "inside the evaluated repository" in visibility_warning(load_task(inside), repo)
    outside = tmp_path / "t"
    _write_task(outside, "true")
    assert visibility_warning(load_task(outside), repo) is None


def test_render_rubric_report():
    r = parse_rubric(_rubric())
    statuses = _all(r, R3="not_met")
    score = score_rubric(r, statuses, pass_threshold=70)
    report = {
        "run_id": "x", "status": "completed", "error": None, "warnings": [],
        "task": {"title": "T", "expected_provided": False, "dir": {"dir": "/t", "rubric_hash": r.hash}},
        "config": {"harness": "cursor", "model": "m", "judge_harness": "cursor", "judge_model": "j"},
        "executor": {"status": "finished", "duration_s": 1, "tool_call_count": 0, "final_message": "done"},
        "changes": {}, "workspace": {}, "judge": {}, "artifacts": {},
        "rubric": r.to_dict(), "score": score,
        "checks": [{"id": "R1", "kind": "cmd", "status": "met", "detail": "exit 0", "command": "true"}],
        "verdict": {"mode": "rubric", "grades": {k: {"status": v, "evidence": ["e"], "reasoning": "why"}
                                                  for k, v in statuses.items() if k != "R1"},
                    "mergeability": {"mergeable_as_is": False, "estimated_fix_minutes": 15, "blocking_issues": ["b"]},
                    "commands_run": [], "executor_claims": {}, "strengths": [], "weaknesses": [],
                    "unrelated_or_risky_changes": [], "summary": "s", "confidence": "high"},
    }
    md = render_markdown(report)
    assert "Graded against the frozen rubric" in md and "| ↳ R2.a" in md.replace("&nbsp;", "")
    assert "about 15 min of work" in md and "## Deterministic checks" in md
