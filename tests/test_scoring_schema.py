import json

import pytest

from evalfw.judge.schema import JudgeOutputError, extract_json, parse_verdict
from evalfw.report import render_markdown
from evalfw.scoring import compute_score, normalize_user_weight


def _crit(cid, score, weight=3, status="met"):
    return {"id": cid, "criterion": f"c {cid}", "weight": weight, "status": status, "score": score, "evidence": ["e"], "reasoning": "r"}


def _verdict(user, judge):
    return {"user_criteria": user, "judge_criteria": judge, "summary": "s", "holistic_score": 80, "confidence": "high"}


def test_extract_json_prefers_last_fenced_block():
    text = 'thinking {"a": 1}\n```json\n{"a": 2}\n```\nmore\n```json\n{"a": 3}\n```'
    assert extract_json(text) == {"a": 3}


def test_extract_json_falls_back_to_braces():
    assert extract_json('Result: {"x": [1, 2]} done') == {"x": [1, 2]}


def test_extract_json_errors_on_garbage():
    with pytest.raises(JudgeOutputError):
        extract_json("no json here")


def test_parse_verdict_normalizes_and_clamps():
    raw = _verdict([_crit("U1", 150, weight=9, status="Partial")], [_crit("J1", -5, status="weird")])
    v = parse_verdict("```json\n" + json.dumps(raw) + "\n```", expect_user_criteria=True)
    u, j = v["user_criteria"][0], v["judge_criteria"][0]
    assert (u["score"], u["weight"], u["status"], u["source"]) == (100, 5, "partially_met", "user")
    assert (j["score"], j["status"], j["source"]) == (0, "unverifiable", "judge")


def test_parse_verdict_requires_user_criteria_when_expected_given():
    raw = _verdict([], [_crit("J1", 50)])
    with pytest.raises(JudgeOutputError):
        parse_verdict(json.dumps(raw), expect_user_criteria=True)


def test_parse_verdict_moves_user_criteria_when_none_expected():
    raw = _verdict([_crit("U1", 50)], [_crit("J1", 70)])
    v = parse_verdict(json.dumps(raw), expect_user_criteria=False)
    assert v["user_criteria"] == []
    assert [c["source"] for c in v["judge_criteria"]] == ["judge", "judge"]


def test_compute_score_weighted_split():
    v = parse_verdict(json.dumps(_verdict([_crit("U1", 100, 1), _crit("U2", 50, 3)], [_crit("J1", 40)])), expect_user_criteria=True)
    s = compute_score(v, user_weight=0.7)
    # user group = (100*1 + 50*3)/4 = 62.5 ; final = 0.7*62.5 + 0.3*40 = 55.75
    assert s["user_score"] == 62.5
    assert s["final"] == pytest.approx(55.8, abs=0.06)
    assert s["verdict"] == "FAIL"


def test_compute_score_judge_only():
    v = parse_verdict(json.dumps(_verdict([], [_crit("J1", 90), _crit("J2", 80)])), expect_user_criteria=False)
    s = compute_score(v, user_weight=0.7)
    assert s["weights_applied"] == {"user": 0.0, "judge": 1.0}
    assert s["final"] == 85.0 and s["verdict"] == "PASS"


def test_normalize_user_weight():
    assert normalize_user_weight(70) == 0.7
    assert normalize_user_weight(0.5) == 0.5
    with pytest.raises(ValueError):
        normalize_user_weight(-1)


def test_render_markdown_without_score():
    report = {
        "run_id": "r", "status": "judge_failed", "error": "boom", "warnings": ["w"],
        "task": {"title": "T", "expected_provided": False},
        "config": {"harness": "cursor", "model": "m", "judge_harness": "cursor", "judge_model": "j"},
        "score": None, "verdict": None, "judge": {},
        "executor": {"status": "finished", "duration_s": 1, "usage": {}, "tool_call_count": 0, "final_message": "hi"},
        "changes": {}, "workspace": {}, "artifacts": {},
    }
    md = render_markdown(report)
    assert "not available" in md and "boom" in md
