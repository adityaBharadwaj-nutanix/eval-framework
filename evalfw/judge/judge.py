"""Run the judge agent and obtain a validated verdict."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from evalfw.harness.base import Harness, HarnessError, ModelSpec, SessionConfig, ToolCall, TurnResult
from evalfw.judge.prompt import JudgeContext, build_judge_prompt, build_repair_prompt
from evalfw.judge.schema import JudgeOutputError, parse_rubric_verdict, parse_verdict
from evalfw.util import log, short_summary, write_json, write_text

MAX_REPAIR_ATTEMPTS = 2
REPAIR_TIMEOUT_S = 300


@dataclass
class JudgeOutcome:
    ok: bool
    verdict: dict[str, Any] | None = None
    error: str | None = None
    turns: list[TurnResult] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        usage: dict[str, int] = {}
        for t in self.turns:
            for k, v in t.usage.items():
                usage[k] = usage.get(k, 0) + int(v)
        return {
            "ok": self.ok,
            "error": self.error,
            "turns": len(self.turns),
            "statuses": [t.status for t in self.turns],
            "duration_s": round(sum(t.duration_s for t in self.turns), 2),
            "usage": usage,
            "tool_call_count": sum(len(t.tool_calls) for t in self.turns),
        }


def run_judge(
    harness: Harness,
    model: ModelSpec,
    ctx: JudgeContext,
    out_dir: Path,
    timeout_s: float,
    setting_sources: list[str] | None = None,
) -> JudgeOutcome:
    out_dir.mkdir(parents=True, exist_ok=True)
    prompt = build_judge_prompt(ctx)
    write_text(out_dir / "prompt.md", prompt)
    expect_user = bool(ctx.expected_outcomes and ctx.expected_outcomes.strip())
    if ctx.rubric is not None:
        required = [n.id for n in ctx.rubric.judge_leaves()]

        def parse(text: str) -> dict[str, Any]:
            return parse_rubric_verdict(text, required_ids=required)
    else:

        def parse(text: str) -> dict[str, Any]:
            return parse_verdict(text, expect_user_criteria=expect_user, fixed=ctx.fixed_criteria)

    def on_tool(call: ToolCall) -> None:
        if call.kind == "command":
            log(short_summary(call.summary, ctx.worktree_root), tag="judge")

    cfg = SessionConfig(
        role="judge",
        cwd=Path(ctx.workspace),
        model=model,
        transcript_path=out_dir / "transcript.jsonl",
        read_only=True,
        extra_dirs=[Path(ctx.patch_path).parent, Path(ctx.transcript_path).parent],
        setting_sources=setting_sources,
        on_tool_call=on_tool,
    )
    return run_json_session(harness, cfg, prompt, parse, out_dir, timeout_s, label="judge")


def run_json_session(
    harness: Harness,
    cfg: SessionConfig,
    prompt: str,
    parse: Callable[[str], dict[str, Any]],
    out_dir: Path,
    timeout_s: float,
    *,
    label: str,
) -> JudgeOutcome:
    """Send ``prompt``; parse the reply with ``parse``, asking for a corrected JSON up to MAX_REPAIR_ATTEMPTS times."""
    outcome = JudgeOutcome(ok=False)
    try:
        session = harness.open_session(cfg)
    except HarnessError as e:
        outcome.error = str(e)
        return outcome

    deadline = time.monotonic() + timeout_s
    try:
        turn = session.send(prompt, timeout_s)
        outcome.turns.append(turn)
        raw_outputs = [turn.final_text]
        error = None
        for attempt in range(MAX_REPAIR_ATTEMPTS + 1):
            try:
                outcome.verdict = parse(turn.final_text)
                outcome.ok = True
                break
            except JudgeOutputError as e:
                error = str(e)
            if not turn.ok and not turn.final_text:
                break  # the turn itself failed; nothing to repair
            remaining = deadline - time.monotonic()
            if attempt == MAX_REPAIR_ATTEMPTS or remaining < 30:
                break
            log(f"{label} output invalid ({error}); asking for a corrected JSON", tag=label)
            turn = session.send(build_repair_prompt(error), min(REPAIR_TIMEOUT_S, remaining))
            outcome.turns.append(turn)
            raw_outputs.append(turn.final_text)
        if not outcome.ok:
            first = outcome.turns[0]
            outcome.error = (
                f"{label} turn {first.status}: {first.error}" if not first.ok and first.error else f"invalid {label} output: {error}"
            )
        write_text(out_dir / "raw_output.md", "\n\n---\n\n".join(raw_outputs))
        write_json(out_dir / "conversation.json", session.export_conversation())
        write_json(out_dir / "turns.json", [t.to_dict() for t in outcome.turns])
        if outcome.verdict is not None:
            write_json(out_dir / "verdict.json", outcome.verdict)
    finally:
        session.close()
    return outcome
