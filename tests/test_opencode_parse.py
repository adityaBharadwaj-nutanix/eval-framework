import json

from evalfw.harness.opencode import _EventPump, _normalize_tool_call, _parse_models


class _Sink:
    def __init__(self):
        self.events = []

    def write(self, ev):
        self.events.append(ev)


def test_parse_models_skips_banner_and_reads_variants():
    text = "MCP settings use the managed baseline: /x\n  /a/b.json\nAI-CAN/m1\n" + json.dumps(
        {"name": "Model One", "variants": {"high": {}, "low": {}}}, indent=2
    ) + "\nAI-CAN/m2\n" + json.dumps({"name": "m2", "variants": {}}, indent=2) + "\n"
    models = _parse_models(text)
    assert [m["id"] for m in models] == ["AI-CAN/m1", "AI-CAN/m2"]
    assert models[0]["display_name"] == "Model One"
    assert models[0]["params"] == {"variant": ["high", "low"]}
    assert models[1]["params"] == {}


def test_parse_models_plain_list():
    assert [m["id"] for m in _parse_models("AI-CAN/a\nAI-CAN/b\n")] == ["AI-CAN/a", "AI-CAN/b"]


def test_normalize_bash_and_edit():
    bash = _normalize_tool_call({"tool": "bash", "state": {"status": "completed", "input": {"command": "pytest -q"},
                                                           "output": "1 failed", "metadata": {"exit": 1}}})
    assert bash.kind == "command" and bash.exit_code == 1 and bash.status == "error"
    assert bash.summary.startswith("$ pytest -q")
    edit = _normalize_tool_call({"tool": "write", "state": {"status": "completed", "input": {"filePath": "/w/a.py"}}})
    assert edit.kind == "file_edit" and edit.path == "/w/a.py"
    patch = _normalize_tool_call({"tool": "apply_patch", "state": {"status": "completed", "input": {
        "patchText": "*** Begin Patch\n*** Update File: src/x.py\n@@\n*** Add File: y.py\n"}}})
    assert patch.kind == "file_edit" and patch.path == "src/x.py, y.py"


def test_event_pump_usage_final_text_and_errors():
    sink = _Sink()
    pump = _EventPump(None, sink, None)
    evs = [
        {"type": "step_start", "sessionID": "ses_1", "part": {}},
        {"type": "text", "sessionID": "ses_1", "part": {"messageID": "m1", "text": "thinking aloud"}},
        {"type": "tool_use", "sessionID": "ses_1", "part": {"tool": "read", "state": {"status": "completed", "input": {"filePath": "a"}}}},
        {"type": "step_finish", "sessionID": "ses_1", "part": {"tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 3, "write": 0}}, "cost": 0.5}},
        {"type": "text", "sessionID": "ses_1", "part": {"messageID": "m2", "text": "Done."}},
        {"type": "step_finish", "sessionID": "ses_1", "part": {"tokens": {"input": 1, "output": 1, "cache": {"read": 0, "write": 0}}}},
        {"type": "error", "sessionID": "ses_1", "error": {"name": "APIError", "data": {"message": "boom"}}},
    ]
    for ev in evs:
        pump._on_event(ev)
    assert pump.session_id == "ses_1"
    assert pump.final_text() == "Done."
    assert pump.usage == {"input_tokens": 11, "output_tokens": 6, "reasoning_tokens": 0,
                          "cache_read_tokens": 3, "cache_write_tokens": 0}
    assert pump.steps == 2 and pump.cost == 0.5
    assert pump.errors == ["APIError: boom"]
    assert [c.kind for c in pump.tool_calls] == ["file_read"]
