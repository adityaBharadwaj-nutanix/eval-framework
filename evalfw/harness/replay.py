"""Replay harness: a fake executor for calibrating rubrics and the judge.

- ``--model noop``: changes nothing. A sound rubric + judge should score this near 0.
- ``--model reference``: applies a known-good patch (the task's ``reference.patch``,
  or ``--model-param patch=/path/to.patch``). It should score near 100.

No model or API is involved, so these runs are cheap except for the judge.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from evalfw.harness.base import ERROR, FINISHED, SANDBOX_NOT_NEEDED, Harness, HarnessError, Session, SessionConfig, ToolCall, TranscriptWriter, TurnResult

MODELS = [
    {"id": "noop", "display_name": "No changes", "params": {}},
    {"id": "reference", "display_name": "Apply reference patch", "params": {"patch": ["<path>"]}},
]


class ReplayHarness(Harness):
    name = "replay"
    sandbox_support = SANDBOX_NOT_NEEDED  # applies a patch; no agent

    def list_models(self) -> list[dict[str, Any]]:
        return MODELS

    def open_session(self, cfg: SessionConfig) -> Session:
        if cfg.role != "executor":
            raise HarnessError("the replay harness can only act as the executor")
        if cfg.model.id == "reference" and not cfg.model.params.get("patch"):
            raise HarnessError("replay model 'reference' needs a patch: use --task with a reference.patch, or --model-param patch=<path>")
        if cfg.model.id not in ("noop", "reference"):
            raise HarnessError(f"unknown replay model {cfg.model.id!r}; use 'noop' or 'reference'")
        return ReplaySession(cfg)


class ReplaySession(Session):
    def __init__(self, cfg: SessionConfig) -> None:
        self.cfg = cfg
        self.transcript = TranscriptWriter(cfg.transcript_path)

    def send(self, prompt: str, timeout_s: float) -> TurnResult:
        from evalfw.workspace import WorkspaceError, apply_patch

        started = time.monotonic()
        self.transcript.write({"type": "prompt", "text": prompt})
        if self.cfg.model.id == "noop":
            text = "No changes made (replay harness, noop model)."
            self.transcript.write({"type": "final", "text": text})
            return TurnResult(status=FINISHED, final_text=text, duration_s=time.monotonic() - started)

        patch = Path(self.cfg.model.params["patch"]).expanduser().resolve()
        call = ToolCall(name="apply_patch", kind="file_edit", status="completed", summary=f"apply {patch.name}", path=str(patch))
        try:
            touched = apply_patch(self.cfg.cwd, patch)
        except (WorkspaceError, OSError) as e:
            call.status = "error"
            self.transcript.write({"type": "error", "text": str(e)})
            return TurnResult(status=ERROR, error=str(e), duration_s=time.monotonic() - started, tool_calls=[call])
        if self.cfg.on_tool_call:
            self.cfg.on_tool_call(call)
        text = f"Applied the reference patch {patch.name}, changing: " + ", ".join(touched) + "."
        self.transcript.write({"type": "final", "text": text, "files": touched})
        return TurnResult(status=FINISHED, final_text=text, duration_s=time.monotonic() - started, tool_calls=[call])

    def close(self) -> None:
        pass
