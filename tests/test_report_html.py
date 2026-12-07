import json
from html.parser import HTMLParser

from evalfw.report_html import main, md, render_html

_VOID = {"meta", "br", "hr", "img", "input", "link", "circle", "line"}


class _Balance(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.errors = [], []

    def handle_starttag(self, tag, attrs):
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        else:
            self.errors.append((tag, self.stack[-3:]))


def _assert_well_formed(page: str) -> None:
    p = _Balance()
    p.feed(page)
    assert not p.errors and p.stack == [], (p.errors, p.stack)


def _base(**over):
    r = {
        "schema_version": 2, "run_id": "20261207-000000-t", "created_at": "2026-12-07T10:00:00+00:00",
        "finished_at": "2026-12-07T10:05:00+00:00", "wall_time_s": 300, "status": "completed", "error": None,
        "warnings": [], "task": {"title": "T <script>alert(1)</script>", "expected_provided": False},
        "config": {"harness": "cursor", "model": "m", "judge_harness": "cursor", "judge_model": "j", "output_kind": "workspace"},
        "score": None, "verdict": None, "judge": {}, "checks": [], "rubric": None,
        "executor": {"status": "finished", "duration_s": 12, "usage": {"input_tokens": 1500, "output_tokens": 20},
                     "tool_call_count": 1, "tool_calls_by_kind": {"command": 1},
                     "commands": [{"command": "ls -la", "exit_code": 0, "output_excerpt": "total 0"}],
                     "final_message": "Done. See `a.py`."},
        "changes": {"files_changed": 1, "insertions": 3, "deletions": 0, "stat": " a.py | 3 +++",
                    "name_status": [{"status": "A", "path": "a.py"}]},
        "workspace": {"source_root": "/repo", "source_head": "abcdef1234567890"},
        "artifacts": {"run directory": "/runs/x"},
    }
    r.update(over)
    return r


def _crit(cid, status, score):
    return {"id": cid, "criterion": f"criterion {cid}", "weight": 2, "status": status, "score": score,
            "evidence": ["seen in `a.py`"], "reasoning": "**ok**", "rationale": "because"}


def test_no_score_page_shows_status_and_escapes_title():
    page = render_html(_base(status="judge_failed", error="boom <b>"))
    _assert_well_formed(page)
    assert "Score not available" in page and "judge_failed" in page
    assert "boom &lt;b&gt;" in page
    assert "<script>alert(1)</script>" not in page


def test_free_mode_page():
    score = {"mode": "free", "final": 75.0, "user_score": None, "judge_score": 75.0, "verdict": "PASS",
             "weights_applied": {"user": 0.0, "judge": 1.0}, "pass_threshold": 70, "holistic_score": 80,
             "status_counts": {"met": 1, "partially_met": 1, "not_met": 0, "unverifiable": 0}}
    verdict = {"user_criteria": [], "judge_criteria": [_crit("J1", "met", 100), _crit("J2", "partially_met", 50)],
               "summary": "Good *enough*.", "confidence": "high", "strengths": ["s"], "weaknesses": ["w"],
               "unrelated_or_risky_changes": [], "executor_claims": {"accurate": False, "discrepancies": ["d"]},
               "commands_run": [{"command": "pytest", "exit_code": 1, "purpose": "run tests", "output_excerpt": "1 failed"}]}
    page = render_html(_base(score=score, verdict=verdict))
    _assert_well_formed(page)
    assert "75.0" in page and "v-pass" in page
    assert 'id="c-J1"' in page and "<em>enough</em>" in page
    # Met criteria start collapsed, the rest start open.
    assert '<details class="crit" id="c-J1">' in page and '<details class="crit" id="c-J2" open>' in page
    assert "inaccurate" in page and "exit-bad" in page


def test_rubric_answer_mode_page():
    rubric = {"title": "R", "kind": "answer", "hash": "h1",
              "requirements": [{"id": "R1", "criterion": "count", "weight": 3, "gate": True, "check": {"cmd": "x"}},
                               {"id": "R2", "criterion": "parent", "weight": 2,
                                "children": [{"id": "R2.a", "criterion": "child", "weight": 1}]}],
              "house": [{"id": "H1", "criterion": "accurate", "weight": 3}], "preferences": []}
    score = {"mode": "rubric", "final": 20.0, "requirements_score": 40.0, "house_score": 0.0, "house_share": 0.25,
             "house_penalty": 25.0, "pass_threshold": 70, "verdict": "FAIL", "gates_failed": ["R1"], "unverifiable": [],
             "rubric_hash": "h1", "status_counts": {"met": 1, "not_met": 2},
             "nodes": {"R1": {"status": "not_met", "score": 0}, "R2": {"status": "met", "score": 100},
                       "R2.a": {"status": "met", "score": 100}, "H1": {"status": "not_met", "score": 0}}}
    verdict = {"mode": "rubric", "summary": "s", "confidence": "low", "strengths": [], "weaknesses": [],
               "unrelated_or_risky_changes": [], "executor_claims": {}, "commands_run": [],
               "grades": {"R2.a": {"status": "met", "reasoning": "r"}, "H1": {"status": "not_met", "reasoning": "r"}}}
    checks = [{"id": "R1", "status": "not_met", "detail": "exit 1", "command": "check.py", "output_excerpt": "FAIL"}]
    cfg = {"harness": "niva-agent", "model": "default", "judge_harness": "cursor", "judge_model": "j",
           "output_kind": "answer", "pc_host": "10.0.0.1"}
    ex = dict(_base()["executor"], final_message="| a | b |\n|---|---|\n| 1 | 2 |", commands=[],
              tool_calls=[{"kind": "api_call", "summary": "GET /alerts", "status": "error"}],
              meta={"llm_calls": 3, "pc_api_calls": 2, "model": "m1"})
    page = render_html(_base(rubric=rubric, score=score, verdict=verdict, checks=checks, config=cfg, executor=ex,
                             question="How many alerts?", changes={"files_changed": 0},
                             task={"title": "Q", "dir": {"dir": "/tasks/q", "rubric_hash": "h1"}}))
    _assert_well_formed(page)
    assert "Gate failed" in page and "v-fail" in page
    assert 'id="question"' in page and 'id="answer"' in page and 'id="agent-metrics"' in page
    assert "<table class=\"md-table\">" in page  # the answer's Markdown table is rendered
    assert 'id="changes"' not in page  # no changes expected of an answer
    assert "GET /alerts" in page and "10.0.0.1" in page


def test_leak_scan_and_side_effects_sections():
    page = render_html(_base(
        leak_scan={"status": "signals", "findings": [{"kind": "hidden_path", "detail": "runs", "where": "t:4",
                                                      "excerpt": "ls ~/.evalfw", "count": 2}]},
        isolation={"mode": "bwrap", "read_write": ["/w"], "read_only": []},
        judge={"side_effects": {"modified": True, "files": ["build/x"]}}))
    _assert_well_formed(page)
    assert 'id="leak-scan"' in page and "Hidden location" in page and "bwrap" in page
    assert 'id="judge-side-effects"' in page and "build/x" in page


def test_markdown_is_escaped_and_links_are_filtered():
    out = md("<img src=x onerror=alert(1)> [ok](https://x.y) [bad](javascript:alert(1))")
    assert "<img" not in out and "&lt;img" in out
    assert '<a href="https://x.y">ok</a>' in out
    assert "javascript:" in out and 'href="javascript' not in out


def test_markdown_blocks():
    out = md("# Title\n\n- a\n  - b\n1. one\n\n```py\nx = 1 < 2\n```\n> quoted\n\nsnake_case and __pycache__ stay")
    assert '<h3 class="md-h">Title</h3>' in out
    assert "<ul>" in out and 'class=sub' in out and "<ol>" in out
    assert '<code class="lang-py">x = 1 &lt; 2</code>' in out
    assert "<blockquote>" in out
    assert "snake_case and __pycache__ stay" in out


def test_main_writes_html_next_to_report_json(tmp_path, capsys):
    (tmp_path / "report.json").write_text(json.dumps(_base()), encoding="utf-8")
    assert main([str(tmp_path)]) == 0
    assert (tmp_path / "report.html").read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
    assert str(tmp_path / "report.html") in capsys.readouterr().out
