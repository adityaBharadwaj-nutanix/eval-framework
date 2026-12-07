import json
import re
import subprocess
from pathlib import Path

import pytest

from evalfw import runner
from evalfw.harness import get_harness as real_get_harness
from evalfw.harness.base import FINISHED, Harness, ModelSpec, SANDBOX_NOT_NEEDED, Session, SessionConfig, TurnResult
from evalfw.judge.prompt import JudgeContext, build_judge_prompt
from evalfw.judge.schema import JudgeOutputError, frozen_criteria, parse_verdict
from evalfw.judge.synthesis import validate_synthesis
from evalfw.report import render_trials_markdown
from evalfw.task import load_task
from evalfw.trials import aggregate, criteria_matrix, pass_estimates, score_stats, t95

# ---------------------------------------------------------------------------
# statistics


def test_score_stats_mean_se_and_t_interval():
    s = score_stats([60.0, 70.0, 80.0])
    assert (s["n"], s["mean"], s["sd"], s["se"], s["median"], s["min"], s["max"]) == (3, 70.0, 10.0, 5.8, 70.0, 60.0, 80.0)
    half = 4.303 * 10 / 3 ** 0.5  # t(df=2) * SE
    assert s["ci95"] == [round(70 - half, 1), round(70 + half, 1)]


def test_score_stats_single_and_empty():
    assert score_stats([42.0])["se"] is None and score_stats([42.0])["mean"] == 42.0
    assert score_stats([])["mean"] is None


def test_t95_uses_the_next_smaller_tabulated_df():
    assert t95(2) == 4.303
    assert t95(22) == t95(20)  # conservative: wider than the true t(22)
    assert t95(10_000) == t95(120)


def test_pass_estimates_are_unbiased_and_bounded():
    e = pass_estimates(4, 2)
    assert e["pass_at"]["1"] == e["pass_hat"]["1"] == 0.5
    assert e["pass_at"]["4"] == 1.0 and e["pass_hat"]["4"] == 0.0
    assert e["pass_hat"]["2"] == round(1 / 6, 4)  # C(2,2)/C(4,2)
    assert e["pass_at"]["2"] == round(1 - 1 / 6, 4)  # 1 - C(2,2)/C(4,2)
    assert pass_estimates(3, 3)["pass_hat"]["3"] == 1.0
    assert pass_estimates(3, 0)["pass_at"]["3"] == 0.0


def _row(i, final, verdict, status="completed"):
    return {"trial": i, "final": final, "verdict": verdict, "status": status, "gates_failed": [], "executor_status": "finished",
            "executor_duration_s": 10.0, "executor_usage": {"input_tokens": 5}, "judge_usage": {}, "source_head": "abc"}


def test_aggregate_majority_verdict_ignores_unscored_trials():
    rows = [_row(1, 80.0, "PASS"), _row(2, 50.0, "FAIL"), _row(3, 90.0, "PASS"), _row(4, None, None, "judge_failed")]
    agg = aggregate(rows, trials_requested=4, pass_threshold=70)
    assert (agg["trials_scored"], agg["passes"], agg["verdict"], agg["pass_rate"]) == (3, 2, "PASS", round(2 / 3, 4))
    assert agg["executor_usage_total"] == {"input_tokens": 20}
    assert aggregate(rows[:2], trials_requested=2, pass_threshold=70)["verdict"] == "FAIL"  # a tie is not a majority


# ---------------------------------------------------------------------------
# frozen criteria (free mode)

FIXED = {
    "user_criteria": [{"id": "U1", "source": "user", "criterion": "prints hello", "weight": 5}],
    "judge_criteria": [{"id": "J1", "source": "judge", "criterion": "tests pass", "weight": 2, "rationale": "no regressions"}],
}


def _graded(**status):
    return json.dumps({
        "user_criteria": [{"id": "U1", "criterion": "reworded", "weight": 1, "status": status.get("U1", "met"), "score": 90}],
        "judge_criteria": [{"id": "J1", "status": status.get("J1", "not_met"), "score": 10},
                           {"id": "J9", "criterion": "extra", "status": "met", "score": 100}],
        "summary": "s", "confidence": "high",
    })


def test_fixed_criteria_keep_their_text_and_weight():
    v = parse_verdict(_graded(), expect_user_criteria=True, fixed=FIXED)
    u, j = v["user_criteria"][0], v["judge_criteria"][0]
    assert (u["criterion"], u["weight"], u["status"], u["score"]) == ("prints hello", 5, "met", 90)
    assert (j["criterion"], j["weight"], j["rationale"], j["status"]) == ("tests pass", 2, "no regressions", "not_met")
    assert len(v["judge_criteria"]) == 1 and v["ignored_criteria"] == ["J9"] and v["criteria_frozen"]


def test_fixed_criteria_missing_grade_is_an_error():
    raw = json.loads(_graded())
    raw["judge_criteria"] = []
    with pytest.raises(JudgeOutputError, match="missing grades for criteria: J1"):
        parse_verdict(json.dumps(raw), expect_user_criteria=True, fixed=FIXED)


def test_frozen_criteria_strips_grades():
    v = parse_verdict(_graded(), expect_user_criteria=True, fixed=FIXED)
    assert frozen_criteria(v) == FIXED


def _ctx(**kw):
    return JudgeContext(task_prompt="do it", expected_outcomes=None, workspace="/w", worktree_root="/w",
                        baseline_commit="b", result_commit="r", executor_harness="h", executor_model="m",
                        executor_status="finished", executor_error=None, executor_final_message="done", **kw)


def test_prompt_with_fixed_criteria_lists_them_and_forbids_changes():
    p = build_judge_prompt(_ctx(trials=3, fixed_criteria=FIXED))
    assert "Criteria (fixed)" in p and "**U1** (weight 5): prints hello" in p and "*Why:* no regressions" in p
    assert "Derive the complete set" not in p


def test_first_trial_prompt_asks_for_reusable_criteria():
    assert "reused, unchanged, to grade all of them" in build_judge_prompt(_ctx(trials=3))
    assert "reused, unchanged" not in build_judge_prompt(_ctx())


def test_validate_synthesis_clamps_trial_numbers():
    s = validate_synthesis({"summary": "ok", "consistency": "LOW", "best_trial": 9, "worst_trial": "2",
                            "recurring_failures": [{"issue": "x", "trials": [1, 7]}, "y"],
                            "trial_notes": [{"trial": 2, "note": "b"}, {"trial": 1, "note": "a"}]}, n_trials=3)
    assert (s["consistency"], s["best_trial"], s["worst_trial"]) == ("low", None, 2)
    assert s["recurring_failures"] == [{"issue": "x", "trials": [1], "criteria": []},
                                       {"issue": "y", "trials": [], "criteria": []}]
    assert [t["trial"] for t in s["trial_notes"]] == [1, 2]
    with pytest.raises(JudgeOutputError):
        validate_synthesis({}, n_trials=2)


# ---------------------------------------------------------------------------
# end to end: replay executor + a scripted judge


class _FakeJudgeSession(Session):
    def __init__(self, owner: "_FakeJudge") -> None:
        self.owner = owner

    def send(self, prompt: str, timeout_s: float) -> TurnResult:
        self.owner.prompts.append(prompt)
        return TurnResult(status=FINISHED, final_text="```json\n" + json.dumps(self.owner.reply(prompt)) + "\n```",
                          duration_s=1.0, usage={"input_tokens": 100})

    def close(self) -> None:
        pass


class _FakeJudge(Harness):
    """Stands in for the Cursor judge: grades trials in turn, then writes the cross-trial review."""

    name = "cursor"
    sandbox_support = SANDBOX_NOT_NEEDED

    def __init__(self, statuses: list[str]) -> None:
        self.statuses = statuses  # status of the second criterion in trial 1, 2, ...
        self.prompts: list[str] = []
        self.graded = 0

    def open_session(self, cfg: SessionConfig) -> Session:
        return _FakeJudgeSession(self)

    def reply(self, prompt: str) -> dict:
        common = {"summary": "s", "strengths": ["a"], "weaknesses": [], "confidence": "high"}
        if "independent attempts by the same AI agent" in prompt:
            return {"summary": "Consistent on output, flaky on tests.", "consistency": "medium",
                    "recurring_failures": [{"issue": "tests skipped", "trials": [2], "criteria": ["J2"]}],
                    "divergences": [{"criterion": "J2", "explanation": "trial 2 ran no tests", "grading_inconsistency": False}],
                    "best_trial": 1, "worst_trial": 2, "confidence": "high"}
        status = self.statuses[self.graded]
        self.graded += 1
        m = re.search(r"Grade \*\*every\*\* leaf marked \"grade this\", and only those: (.*)\. Judge", prompt)
        if m:  # rubric mode
            ids = [i.strip() for i in m.group(1).split(",")]
            return {"grades": [{"id": i, "status": status if i == "R2" else "met", "evidence": ["e"]} for i in ids],
                    **common}
        score = {"met": 100, "partially_met": 50, "not_met": 0}[status]
        return {"user_criteria": [],
                "judge_criteria": [{"id": "J1", "criterion": f"prints output (v{self.graded})", "weight": 4, "status": "met", "score": 100},
                                   {"id": "J2", "criterion": "tests pass", "weight": 2, "status": status, "score": score}],
                "holistic_score": 80, **common}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("EVALFW_WORKTREE_ROOT", str(tmp_path / "wt"))
    r = tmp_path / "repo"
    r.mkdir()
    (r / "a.txt").write_text("one\n")
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "init")
    return r


def _run(tmp_path: Path, repo: Path, judge: _FakeJudge, monkeypatch, *, trials: int, task=None):
    monkeypatch.setattr(runner, "get_harness", lambda name: judge if name == "cursor" else real_get_harness(name))
    prompt = tmp_path / "prompt.md"
    prompt.write_text("# Say hello\n\nPrint hello.\n")
    cfg = runner.EvalConfig(
        prompt_path=task.prompt_path if task else prompt, expected_path=None, harness="replay",
        model=ModelSpec.parse("noop", []), judge_model=ModelSpec.parse("judge", []), workspace=repo,
        out_root=tmp_path / "runs", user_weight=0.7, pass_threshold=None, timeout_s=60, judge_timeout_s=60,
        validate_models=False, trials=trials, task=task,
    )
    code, md = runner.run_eval(cfg)
    return code, md, json.loads((md.parent / "report.json").read_text())


def test_free_mode_trials_freeze_criteria_aggregate_and_synthesize(tmp_path, repo, monkeypatch):
    judge = _FakeJudge(["met", "not_met", "met"])
    code, md, r = _run(tmp_path, repo, judge, monkeypatch, trials=3)
    assert code == runner.EXIT_OK and r["kind"] == "trials" and r["status"] == "completed"
    run_dir = md.parent
    assert sorted(p.name for p in run_dir.glob("trial-*")) == ["trial-1", "trial-2", "trial-3"]

    # trial 1 derived the criteria; trials 2 and 3 were told to grade exactly those
    assert "reused, unchanged" in judge.prompts[0]
    assert all("Criteria (fixed)" in p and "prints output (v1)" in p for p in judge.prompts[1:3])
    assert json.loads((run_dir / "criteria.json").read_text())["frozen_from_trial"] == 1
    t2 = json.loads((run_dir / "trial-2" / "report.json").read_text())
    assert t2["trial"] == {"index": 2, "of": 3, "parent_run_id": r["run_id"], "criteria_frozen": True}
    assert t2["verdict"]["judge_criteria"][0]["criterion"] == "prints output (v1)"  # the judge's rewording is ignored

    agg = r["aggregate"]
    assert agg["scores"] == [100.0, round(4 / 6 * 100, 1), 100.0]
    assert (agg["trials_scored"], agg["passes"], agg["verdict"]) == (3, 2, "PASS")  # 66.7 < 70: trial 2 fails
    rows = {c["id"]: c for c in r["criteria"]}
    assert rows["J1"]["stable"] and rows["J1"]["met_rate"] == 1.0
    assert rows["J2"]["statuses"] == ["met", "not_met", "met"] and not rows["J2"]["stable"]

    assert r["synthesis"]["consistency"] == "medium" and r["synthesis"]["worst_trial"] == 2
    synthesis_prompt = judge.prompts[3]
    assert "| **J2** tests pass | met | NOT met | met |" in synthesis_prompt
    assert "trial-2/judge/verdict.json" in synthesis_prompt
    # the cross-trial judge is as blind as the per-trial judges: no pointer to files naming the executor
    outside_messages = synthesis_prompt.replace("No changes made (replay harness, noop model).", "")  # executor's own words
    assert "replay" not in outside_messages and "noop" not in outside_messages
    assert not re.search(r"trial-\d/(report\.json|report\.md|run\.json)", synthesis_prompt)
    text = md.read_text()
    assert "over 3 trials" in text and "## Cross-trial review" in text and "Criteria with different outcomes across trials: J2" in text
    assert text == render_trials_markdown(r)


def test_single_trial_keeps_the_flat_layout(tmp_path, repo, monkeypatch):
    code, md, r = _run(tmp_path, repo, _FakeJudge(["met"]), monkeypatch, trials=1)
    assert code == runner.EXIT_OK and "kind" not in r and "trial" not in r
    assert not list(md.parent.glob("trial-*")) and r["score"]["final"] == 100.0


def test_rubric_mode_trials(tmp_path, repo, monkeypatch):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "prompt.md").write_text("# Say hello\n\nPrint hello.\n")
    (task_dir / "rubric.json").write_text(json.dumps({
        "schema": "evalfw.rubric/1", "title": "Hello", "pass_threshold": 70,
        "requirements": [{"id": "R1", "criterion": "prints hello", "weight": 1, "type": "behaves"},
                         {"id": "R2", "criterion": "has a test", "weight": 1, "type": "behaves"}],
    }))
    judge = _FakeJudge(["met", "not_met"])
    code, md, r = _run(tmp_path, repo, judge, monkeypatch, trials=2, task=load_task(task_dir))
    assert code == runner.EXIT_OK and r["criteria_frozen_from_trial"] is None
    assert not (md.parent / "criteria.json").exists()
    rows = {c["id"]: c for c in r["criteria"]}
    assert rows["R2"]["statuses"] == ["met", "not_met"] and rows["R1"]["stable"]
    assert r["aggregate"]["passes"] == 1 and r["synthesis"] is not None
