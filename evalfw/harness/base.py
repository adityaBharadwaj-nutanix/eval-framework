"""Harness contract: the seam between evalfw and a specific agent system.

A harness opens a *session* (one agent, one working directory) and sends it
prompts. Each ``send`` runs one turn to completion (or timeout) and returns a
``TurnResult`` with the final message, token usage and a normalized list of
tool calls. The executor uses a single turn; the judge may use follow-up
turns (e.g. to repair malformed JSON output).

Adding a harness (e.g. OpenCode): implement ``Harness`` + ``Session`` in a new
module and register it in ``evalfw.harness.__init__``. Normalize tool calls
with ``ToolCall`` so evidence extraction and reports stay harness-agnostic.

``Harness.output_kind`` says what the executor produces:

- ``workspace`` (coding agents): the result is the change in the git worktree.
- ``answer`` (conversational agents, e.g. niva-agent): the result is the final
  message, an answer to a user's question. The workspace holds the agent under
  test (its config, skills) and is not expected to change.
"""

from __future__ import annotations

import abc
import json
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from evalfw.sandbox import Sandbox
from evalfw.util import utc_now_iso

# Terminal statuses for one turn.
FINISHED = "finished"
ERROR = "error"
CANCELLED = "cancelled"
TIMEOUT = "timeout"
STARTUP_ERROR = "startup_error"


class HarnessError(Exception):
    """The harness could not start (bad credentials, unknown model, ...)."""


@dataclass
class ModelSpec:
    id: str
    params: dict[str, str] = field(default_factory=dict)

    @classmethod
    def parse(cls, model_id: str, raw_params: list[str] | None) -> "ModelSpec":
        params: dict[str, str] = {}
        for item in raw_params or []:
            if "=" not in item:
                raise ValueError(f"model param {item!r} must look like key=value")
            k, v = item.split("=", 1)
            params[k.strip()] = v.strip()
        return cls(id=model_id, params=params)

    def label(self) -> str:
        if not self.params:
            return self.id
        inner = ",".join(f"{k}={v}" for k, v in sorted(self.params.items()))
        return f"{self.id}[{inner}]"


@dataclass
class ToolCall:
    """Harness-agnostic view of one completed tool call."""

    name: str  # raw tool name from the harness
    kind: str  # command | file_edit | file_delete | file_read | search | api_call | other
    status: str  # completed | error
    summary: str
    command: str | None = None
    exit_code: int | None = None
    path: str | None = None
    output_excerpt: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class SessionConfig:
    role: str  # "executor" | "judge"
    cwd: Path
    model: ModelSpec
    transcript_path: Path
    read_only: bool = False  # block file-modifying tools where the harness supports it
    extra_dirs: list[Path] = field(default_factory=list)
    setting_sources: list[str] | None = None
    on_tool_call: Callable[[ToolCall], None] | None = None
    sandbox: Sandbox | None = None  # run the agent's tools inside this filesystem sandbox


@dataclass
class TurnResult:
    status: str
    final_text: str = ""
    duration_s: float = 0.0
    usage: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == FINISHED

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "final_text": self.final_text,
            "duration_s": round(self.duration_s, 2),
            "usage": self.usage,
            "error": self.error,
            "tool_call_count": len(self.tool_calls),
            "tool_calls": [t.to_dict() for t in self.tool_calls],
            "meta": self.meta,
        }


class Session(abc.ABC):
    @abc.abstractmethod
    def send(self, prompt: str, timeout_s: float) -> TurnResult: ...

    def export_conversation(self) -> Any:
        """Full harness-native conversation, if available (saved as evidence)."""
        return None

    @abc.abstractmethod
    def close(self) -> None: ...

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


OUTPUT_WORKSPACE = "workspace"
OUTPUT_ANSWER = "answer"


SANDBOX_BWRAP = "bwrap"  # open_session honours SessionConfig.sandbox
SANDBOX_NOT_NEEDED = "not_needed"  # the agent has no shell or file tools (or is not an agent)
SANDBOX_UNSUPPORTED = "unsupported"


class Harness(abc.ABC):
    name: str = "base"
    output_kind: str = OUTPUT_WORKSPACE
    sandbox_support: str = SANDBOX_UNSUPPORTED

    def bind_workspace(self, path: Path) -> None:
        """Called with the user's workspace before ``preflight``/``list_models``.

        Harnesses whose models or settings come from files in the workspace
        (niva-agent reads ``agent.yaml``) use this; the rest ignore it.
        """

    def preflight(self) -> None:
        """Raise HarnessError if the harness cannot run (missing SDK, creds...)."""

    def list_models(self) -> list[dict[str, Any]]:
        return []

    @abc.abstractmethod
    def open_session(self, cfg: SessionConfig) -> Session:
        """Start an agent. Raise HarnessError if it cannot start."""


class TranscriptWriter:
    """Append-only JSONL transcript, safe to call from a worker thread."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, event: dict[str, Any]) -> None:
        line = json.dumps({"ts": utc_now_iso(), **event}, default=str, ensure_ascii=False)
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
