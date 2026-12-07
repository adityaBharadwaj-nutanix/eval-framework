import json
import subprocess
from pathlib import Path

import pytest

from evalfw.harness.base import HarnessError, ModelSpec, TranscriptWriter
from evalfw.harness.niva import EventPump, build_run_config, leak_signals, normalize_tool_call, parse_mcp_logs, write_attempts
from evalfw.judge.prompt import JudgeContext, build_judge_prompt
from evalfw.rubric import parse_rubric


def _ev(type_, **payload):
    return json.dumps({"type": type_, "payload": payload})


EVENTS = [
    _ev("TurnStarted", Turn=0),
    _ev("LLMResponded", Msg={"Blocks": [{"Text": "Need to list clusters.", "Source": "reasoning_field"},
                                        {"ID": "w1", "Name": "tool", "Input": {"action": "call"}}],
                              "Usage": {"PromptTokens": 100, "CompletionTokens": 10, "CacheReadTokens": 5}}),
    # deferred-tool wrapper, then the nested real call
    _ev("ToolCalled", Call={"ID": "w1", "Name": "tool", "Input": {"action": "call", "name": "mcp__nutanix-v4__clustermgmt_execute",
                                                                  "arguments": {"operation": "listClusters"}}}, Stakes="destructive"),
    _ev("ToolCalled", Call={"ID": "n1", "Name": "mcp__nutanix-v4__clustermgmt_execute",
                            "Input": {"operation": "listClusters", "_select": "name"}}, Stakes="destructive"),
    _ev("ToolResulted", Result={"ToolUseID": "n1", "IsError": False, "Preview": '{\n  "error": null,\n  "ok": true,\n  "payload": {}}'}),
    _ev("ToolResulted", Result={"ToolUseID": "w1", "IsError": False, "Preview": '{"ok": true}'}),
    # MCP-level failure (HTTP 400 wrapped as ok:false) and a write rejected by the read-only guard
    _ev("ToolCalled", Call={"ID": "n2", "Name": "mcp__nutanix-v4__monitoring_execute", "Input": {"operation": "manageAlert"}}),
    _ev("ToolResulted", Result={"ToolUseID": "n2", "IsError": False,
                                "Preview": '{"ok": false, "error": {"code": "read_only_mode"}, "payload": null}'}),
    # a tool the model made up: rejected before dispatch, no ToolCalled event
    _ev("ToolResulted", Result={"ToolUseID": "x9", "IsError": True, "Preview": '<tool_error tool="self" category="tool_not_found">'}),
    _ev("LLMResponded", Msg={"Blocks": [{"Text": "There are 2 clusters."}], "Usage": {"PromptTokens": 50, "CompletionTokens": 5}}),
    _ev("Terminated", Terminal={"Reason": "answer", "Err": None, "Messages": [{"Blocks": []}],
                                "Final": {"Blocks": [{"Text": "We can answer now.", "Source": "reasoning_field"},
                                                     {"Text": "There are **2 clusters**.", "Provenance": None}]}}),
]


def test_event_pump(tmp_path):
    pump = EventPump(TranscriptWriter(tmp_path / "t.jsonl"))
    pump.consume(["banner line\n", *[e + "\n" for e in EVENTS]])
    assert pump.final_text() == "There are **2 clusters**."
    assert pump.terminal_reason == "answer"
    assert pump.llm_calls == 2
    assert pump.usage == {"input_tokens": 150, "output_tokens": 15, "cache_read_tokens": 5}
    calls = [(c.kind, c.status, c.summary) for c in pump.tool_calls]
    assert calls == [
        ("api_call", "completed", "clustermgmt_execute listClusters _select=name"),
        ("api_call", "error", "monitoring_execute manageAlert"),
        ("other", "error", "self"),
    ]
    assert pump.read_only_rejections == 1
    kinds = [json.loads(line)["type"] for line in (tmp_path / "t.jsonl").read_text().splitlines()]
    assert kinds.count("thinking") == 1 and kinds.count("tool_call") == 3 and kinds[-1] == "final"


AGENT_YAML = {
    "providers": [{"name": "nai", "protocol": "openai_chat_completions", "api_key": "${NAI_KEY_T}", "model": "m1",
                   "base_url": "https://gw/v1"}],
    "permission": {"mode": "default"},
    "tools": {"builtins": ["data", "fs", "shell", "fetch"], "fs_root": ".", "shell_workdir": ".", "artifact_dir": ".axon/a"},
    "mcp": {"servers": [{"namespace": "nutanix-v4", "transport": "stdio", "command": "./dist/bin/mcp", "args": ["serve-stdio"],
                         "env": {"PC_HOST": "${PC_HOST}", "LOG_DIR": "./logs", "READ_ONLY_MODE": "true"}}]},
    "skills": {"enabled": True, "roots": ["./skills"]},
    "run": {"system_prompt": "Be read-only.\n"},
}


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("NAI_KEY_T", "k")
    agent, source, out = tmp_path / "wt", tmp_path / "src", tmp_path / "out"
    (agent / "skills").mkdir(parents=True)
    (source / "dist" / "bin").mkdir(parents=True)
    (source / "dist" / "bin" / "mcp").write_text("#!/bin/sh\n")
    out.mkdir()
    return agent, source, out


def _build(dirs, raw=None, **kw):
    agent, source, out = dirs
    return build_run_config(json.loads(json.dumps(raw or AGENT_YAML)), agent_dir=agent, source_dir=source,
                            out_dir=out, **{"model": "default", **kw})


def test_run_config_matches_round3(dirs):
    agent, source, out = dirs
    cfg, info = _build(dirs)
    assert cfg["permission"]["mode"] == "bypassPermissions"
    assert cfg["tools"]["builtins"] == ["data", "fetch"]
    assert cfg["tools"]["fs_root"] == str(agent)
    assert cfg["tools"]["artifact_dir"] == str(out / "axon-artifacts")
    srv = cfg["mcp"]["servers"][0]
    assert srv["command"] == str((source / "dist/bin/mcp").resolve())  # git-ignored build output: from the source
    assert srv["env"]["LOG_DIR"] == str(out / "mcp-logs" / "nutanix-v4")
    assert srv["env"]["PC_HOST"] == "${PC_HOST}"  # credentials stay as references, never expanded into the file
    assert cfg["skills"]["roots"] == [str((agent / "skills").resolve())]  # skills from the worktree
    assert info["model"] == "m1" and cfg["providers"][0]["model"] == "m1"
    assert cfg["run"]["system_prompt"] == "Be read-only.\n"


def test_run_config_model_override(dirs):
    cfg, info = _build(dirs, model="other")
    assert cfg["providers"][0]["model"] == "other"
    assert info["configured_model"] == "m1" and info["model"] == "other"


def test_run_config_requires_llm_key(dirs, monkeypatch):
    monkeypatch.delenv("NAI_KEY_T")
    with pytest.raises(HarnessError, match="NAI_KEY_T"):
        _build(dirs)


def test_run_config_read_only_guard(dirs):
    raw = json.loads(json.dumps(AGENT_YAML))
    raw["mcp"]["servers"][0]["env"]["READ_ONLY_MODE"] = "false"
    with pytest.raises(HarnessError, match="READ_ONLY_MODE"):
        _build(dirs, raw)
    cfg, _ = _build(dirs, raw, allow_writes=True)
    assert cfg["mcp"]["servers"][0]["env"]["READ_ONLY_MODE"] == "false"
    del raw["mcp"]["servers"][0]["env"]["READ_ONLY_MODE"]
    cfg, info = _build(dirs, raw)
    assert cfg["mcp"]["servers"][0]["env"]["READ_ONLY_MODE"] == "true"
    assert any("READ_ONLY_MODE" in c for c in info["changes"])


def test_run_config_missing_mcp_binary(dirs):
    raw = json.loads(json.dumps(AGENT_YAML))
    raw["mcp"]["servers"][0]["command"] = "./dist/bin/nope"
    with pytest.raises(HarnessError, match="make mcp"):
        _build(dirs, raw)


def test_parse_mcp_logs(tmp_path):
    d = tmp_path / "mcp-logs" / "nutanix-v4"
    d.mkdir(parents=True)
    (d / "x.log").write_text(
        'time=2026-12-07T18:00:46.472Z level=INFO msg="event=api_call" method=GET path=/clustermgmt/v4.5/config/clusters status=200 request_id=a\n'
        "time=2026-12-07T18:00:47Z level=INFO msg=other\n"
        'time=2026-12-07T18:00:48Z level=WARN msg="event=api_call" method=POST path=/monitoring/v4.4/x status=400 request_id=b\n'
    )
    assert parse_mcp_logs(tmp_path / "mcp-logs") == [
        {"time": "2026-12-07T18:00:46.472Z", "method": "GET", "path": "/clustermgmt/v4.5/config/clusters", "status": 200},
        {"time": "2026-12-07T18:00:48Z", "method": "POST", "path": "/monitoring/v4.4/x", "status": 400},
    ]
    assert parse_mcp_logs(tmp_path / "missing") == []


def test_leak_signals():
    assert leak_signals("Called monitoring_execute with $filter=severity") == ["tool name", "filter syntax"]
    assert leak_signals("There are 3 critical alerts.") == []


def test_answer_rubric_house_standards():
    r = parse_rubric({"kind": "answer", "requirements": [{"id": "R1", "criterion": "x"}], "house_exclude": ["H5"]})
    assert r.kind == "answer" and [h.id for h in r.house] == ["H1", "H2", "H3", "H4"]
    assert "Read-only" in r.house[1].criterion
    assert parse_rubric({"requirements": [{"id": "R1", "criterion": "x"}]}).kind == "code"


def _answer_ctx(**kw):
    base = dict(task_prompt="How many clusters?", expected_outcomes=None, workspace="/w", worktree_root="/w",
                baseline_commit="b", result_commit=None, executor_harness="niva-agent", executor_model="secret-model",
                executor_status="finished", executor_error=None, executor_final_message="There are 2 clusters.",
                output_kind="answer", asked_at="2026-12-07T18:00:37Z", answered_at="2026-12-07T18:01:00Z",
                pc_host="10.0.0.1", pc_command="/py -m evalfw.pc",
                tool_calls=[{"status": "completed", "summary": "clustermgmt_execute listClusters"}],
                metrics={"pc_api_calls": 1, "pc_api_status": {"200": 1}, "write_attempts": ["manageAlert"]})
    base.update(kw)
    return JudgeContext(**base)


@pytest.mark.parametrize("rubric", [None, {"kind": "answer", "requirements": [{"id": "R1", "criterion": "Says 2"}]}])
def test_answer_judge_prompt(rubric):
    ctx = _answer_ctx(rubric=parse_rubric(rubric) if rubric else None)
    p = build_judge_prompt(ctx)
    assert "secret-model" not in p and "niva-agent" not in p
    assert "/py -m evalfw.pc get" in p and "2026-12-07T18:00:37Z" in p and "10.0.0.1" in p
    assert "<question>\nHow many clusters?\n</question>" in p and "There are 2 clusters." in p
    assert "manageAlert" in p and "clustermgmt_execute listClusters" in p
    assert "mergeab" not in p.lower() and "git diff" not in p


def test_runner_refuses_kind_mismatch(tmp_path, monkeypatch):
    from evalfw.runner import EXIT_CONFIG, EvalConfig, run_eval
    from evalfw.task import load_task

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q",
                    "--allow-empty", "-m", "init"], check=True)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "prompt.md").write_text("Fix the bug.\n")
    (task_dir / "rubric.json").write_text(json.dumps({"requirements": [{"id": "R1", "criterion": "fixed"}]}))
    task = load_task(task_dir)
    cfg = EvalConfig(prompt_path=task.prompt_path, expected_path=None, harness="niva-agent",
                     model=ModelSpec("default"), judge_model=ModelSpec("j"), workspace=repo, out_root=tmp_path / "runs",
                     user_weight=0.7, pass_threshold=None, timeout_s=60, judge_timeout_s=60, task=task)
    code, report = run_eval(cfg)
    assert code == EXIT_CONFIG and report is None
    assert not (tmp_path / "runs").exists()


def test_verifier_footer_is_split_from_answer():
    from evalfw.harness.niva import split_verifier_footer

    text = ('I found **2 critical alerts**.\n\n<verifier_footer stage="turn_footer" severity="warn" items="3">\n'
            '  • tool_call_failed: [fetch] ...\n</verifier_footer>')
    answer, footer = split_verifier_footer(text)
    assert answer == "I found **2 critical alerts**."
    assert footer.startswith("<verifier_footer") and footer.endswith("</verifier_footer>")
    assert split_verifier_footer("plain answer") == ("plain answer", "")
    # an unterminated footer (truncated output) is still removed
    assert split_verifier_footer("ok\n<verifier_footer items=\"1\">\n • x")[0] == "ok"


def test_write_attempts_ignore_schema_lookups():
    calls = [
        normalize_tool_call("mcp__nutanix-v4__getOperationSchema", {"operation": "manageAlert"}, False, '{"ok": true}'),
        normalize_tool_call("mcp__nutanix-v4__listOperations", {}, False, '{"ok": true}'),
        normalize_tool_call("mcp__nutanix-v4__monitoring_execute", {"operation": "listAlerts"}, False, '{"ok": true}'),
    ]
    assert write_attempts(calls) == []
    calls.append(normalize_tool_call("mcp__nutanix-v4__monitoring_execute", {"operation": "manageAlert"}, True,
                                     '{"ok": false, "error": {"code": "read_only_mode"}}'))
    assert write_attempts(calls) == ["manageAlert"]
