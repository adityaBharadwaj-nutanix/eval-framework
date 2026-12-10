"""Cursor harness, backed by the ``cursor-sdk`` Python package (local agents).

Adapted from the multi-agent-orchestrator's ``cursor_sdk`` runtime, reduced to
what an eval needs: create a local agent rooted at a directory, send a prompt,
stream events to a transcript, enforce a timeout, and return the result.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from evalfw.harness.base import (
    CANCELLED,
    ERROR,
    FINISHED,
    STARTUP_ERROR,
    TIMEOUT,
    SANDBOX_BWRAP,
    Harness,
    HarnessError,
    Session,
    SessionConfig,
    ToolCall,
    TranscriptWriter,
    TurnResult,
)
from evalfw.util import truncate, truncate_value

API_KEY_ENV = "CURSOR_API_KEY"

# Nobody is around to answer questions in a headless run.
EXECUTOR_BLOCKED_TOOLS = ["askQuestion"]

# The judge may read and run commands but must not change the workspace.
# ``shell`` stays enabled (needed to run builds/tests); any side effects are
# detected afterwards with git and reported.
JUDGE_BLOCKED_TOOLS = [
    "askQuestion",
    "edit",
    "delete",
    "applyAgentDiff",
    "writeCanvas",
    "writeShellStdin",
    "generateImage",
    "generateVideo",
    "computerUse",
    "prManagement",
    "editPrLabels",
    "setActiveBranch",
    "createAgent",
    "sendToAgent",
    "task",
]

# User-level Cursor settings bound read-only into the sandbox when
# --setting-sources asks for them. Not the rest of ~/.cursor: projects/, plans/
# and sdk-agent-store/ hold earlier conversations, including judge runs.
_USER_SETTING_PATHS = ("rules", "commands", "skills", "agents", "plugins", "mcp.json")

_TOOL_KINDS = {
    "shell": "command",
    "edit": "file_edit",
    "applyAgentDiff": "file_edit",
    "delete": "file_delete",
    "read": "file_read",
    "ls": "file_read",
    "glob": "search",
    "grep": "search",
    "semSearch": "search",
}


class CursorHarness(Harness):
    name = "cursor"
    sandbox_support = SANDBOX_BWRAP

    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = api_key or os.environ.get(API_KEY_ENV)

    def preflight(self) -> None:
        try:
            import cursor_sdk  # noqa: F401
        except ImportError as e:
            raise HarnessError("cursor-sdk is not installed (pip install cursor-sdk)") from e
        if not self._api_key:
            raise HarnessError(f"{API_KEY_ENV} is not set (export it or put it in ~/.config/evalfw/env)")

    def list_models(self) -> list[dict[str, Any]]:
        from cursor_sdk import Cursor

        out = []
        for m in Cursor.models.list(api_key=self._api_key):
            params: dict[str, set[str]] = {}
            for v in m.variants:
                for p in v.params:
                    params.setdefault(p.id, set()).add(p.value)
            out.append(
                {
                    "id": m.id,
                    "display_name": m.display_name,
                    "params": {k: sorted(vs) for k, vs in params.items()},
                }
            )
        return out

    def open_session(self, cfg: SessionConfig) -> Session:
        from cursor_sdk import (
            Agent,
            AgentOptions,
            CursorSDKError,
            LocalAgentOptions,
            ModelParameterValue,
            ModelSelection,
        )

        model = ModelSelection(
            id=cfg.model.id,
            params=tuple(ModelParameterValue(id=k, value=v) for k, v in cfg.model.params.items()),
        )
        local_kwargs: dict[str, Any] = {"cwd": str(cfg.cwd)}
        if cfg.extra_dirs:
            local_kwargs["dirs"] = [str(cfg.cwd), *(str(d) for d in cfg.extra_dirs)]
        if cfg.setting_sources:
            local_kwargs["setting_sources"] = cfg.setting_sources
        options = AgentOptions(
            api_key=self._api_key,
            model=model,
            name=f"evalfw-{cfg.role}",
            local=LocalAgentOptions(**local_kwargs),
            disallowed_tools=JUDGE_BLOCKED_TOOLS if cfg.read_only else EXECUTOR_BLOCKED_TOOLS,
        )
        client = None
        try:
            if cfg.sandbox is not None:
                client = _sandboxed_client(cfg)
            agent = Agent.create(options, client=client)
        except CursorSDKError as e:
            if client is not None:
                client.close()
            raise HarnessError(f"cursor agent failed to start: {e}") from e
        return _CursorSession(agent, cfg, client)


_BRIDGE_ENV = ("CURSOR_SDK_*",)


def _sandboxed_client(cfg: SessionConfig) -> Any:
    """A Cursor client whose bridge (and so every tool the agent runs) is inside ``cfg.sandbox``.

    The default client's bridge is shared by the whole process (the judge
    uses it), so the executor gets its own.
    """
    from cursor_sdk import Client
    from cursor_sdk._vendor import resolve_bridge_path

    bridge = Path(os.path.realpath(resolve_bridge_path()))
    ro = [bridge.parent.parent, *cfg.extra_dirs]  # the bridge's bundle (launcher, node, dist/)
    sources = set(cfg.setting_sources or ())
    if sources & {"user", "all"}:
        ro += [Path("~/.cursor").expanduser() / name for name in _USER_SETTING_PATHS]
    # The SDK sends the API key with each request; the bridge needs only its own CURSOR_SDK_* settings.
    sb = cfg.sandbox.extended(ro=ro, env=_BRIDGE_ENV)
    # The bridge hands its auth token to the SDK through a file in TMPDIR, so
    # TMPDIR must be the same directory on both sides.
    wrapper = sb.write_wrapper("cursor-sdk-bridge", [str(bridge)], chdir=cfg.cwd, env={"TMPDIR": str(sb.tmpdir)})
    return Client.launch_bridge(command=[str(wrapper)], workspace=str(cfg.cwd))


class _CursorSession(Session):
    def __init__(self, agent: Any, cfg: SessionConfig, client: Any = None) -> None:
        self._agent = agent
        self._client = client  # owned bridge (sandboxed executor), else None
        self._cfg = cfg
        self._transcript = TranscriptWriter(cfg.transcript_path)
        self._conversations: list[Any] = []

    # -- public -----------------------------------------------------------

    def send(self, prompt: str, timeout_s: float) -> TurnResult:
        from cursor_sdk import CursorSDKError

        self._transcript.write({"type": "user", "text": prompt})
        started = time.monotonic()
        try:
            run = self._agent.send(prompt)
        except CursorSDKError as e:
            self._transcript.write({"type": "error", "text": str(e)})
            return TurnResult(status=STARTUP_ERROR, error=str(e))

        pump = _EventPump(run, self._transcript, self._cfg.on_tool_call)
        thread = threading.Thread(target=pump.run, name=f"evalfw-{self._cfg.role}-events", daemon=True)
        thread.start()
        thread.join(timeout_s)

        timed_out = thread.is_alive()
        if timed_out:
            self._transcript.write({"type": "status", "text": f"timeout after {timeout_s:.0f}s; cancelling"})
            try:
                run.cancel()
            except Exception as e:  # noqa: BLE001 - best effort
                self._transcript.write({"type": "error", "text": f"cancel failed: {e}"})
            thread.join(60)

        result = _wait_with_timeout(run, 60 if timed_out or not pump.done else 30)
        pump.flush()
        duration = time.monotonic() - started

        try:
            self._conversations.append(json.loads(run.conversation_json()))
        except Exception:  # noqa: BLE001 - conversation export is best effort
            pass

        status, final_text, error = FINISHED, "", None
        usage: dict[str, int] = {}
        meta: dict[str, Any] = {"agent_id": getattr(self._agent, "agent_id", None)}
        if result is not None:
            status = _map_status(str(result.status))
            final_text = result.result or ""
            error = result.error_message or None
            if result.usage is not None:
                usage = {k: v for k, v in asdict(result.usage).items() if v is not None}
            meta["run_id"] = result.id
            if result.error_code:
                meta["error_code"] = result.error_code
        else:
            status = ERROR
            error = "could not obtain run result"
        if pump.error is not None and status == FINISHED:
            status, error = ERROR, f"event stream failed: {pump.error}"
        if timed_out:
            status = TIMEOUT
            error = f"turn exceeded {timeout_s:.0f}s and was cancelled"
        if not final_text:
            final_text = pump.last_assistant_text

        self._transcript.write({"type": "result", "status": status, "error": error, "usage": usage})
        return TurnResult(
            status=status,
            final_text=final_text,
            duration_s=duration,
            usage=usage,
            error=error,
            tool_calls=pump.tool_calls,
            meta=meta,
        )

    def export_conversation(self) -> Any:
        return self._conversations

    def close(self) -> None:
        try:
            self._agent.close()
        except Exception:  # noqa: BLE001
            pass
        if self._client is not None:
            try:
                self._client.close()  # stops the sandboxed bridge
            except Exception:  # noqa: BLE001
                pass


def _wait_with_timeout(run: Any, timeout_s: float) -> Any:
    box: dict[str, Any] = {}

    def _wait() -> None:
        try:
            box["result"] = run.wait()
        except Exception as e:  # noqa: BLE001
            box["error"] = e

    t = threading.Thread(target=_wait, daemon=True)
    t.start()
    t.join(timeout_s)
    return box.get("result")


def _map_status(raw: str) -> str:
    raw = raw.lower()
    if "finished" in raw:
        return FINISHED
    if "cancel" in raw:
        return CANCELLED
    if "expired" in raw:
        return TIMEOUT
    return ERROR


class _EventPump:
    """Consumes ``run.events()`` on a worker thread and writes the transcript.

    Assistant/thinking text arrives in many small chunks; consecutive chunks of
    the same kind are merged into one transcript entry.
    """

    def __init__(self, run: Any, transcript: TranscriptWriter, on_tool_call: Any) -> None:
        self._run = run
        self._transcript = transcript
        self._on_tool_call = on_tool_call
        self._buf_kind: str | None = None
        self._buf: list[str] = []
        self.tool_calls: list[ToolCall] = []
        self.last_assistant_text = ""
        self.error: Exception | None = None
        self.done = False

    def run(self) -> None:
        try:
            for ev in self._run.events():
                if ev.kind == "sdk_message" and ev.sdk_message is not None:
                    self._on_message(ev.sdk_message)
        except Exception as e:  # noqa: BLE001 - surfaced via TurnResult
            self.error = e
            self._transcript.write({"type": "error", "text": f"event stream: {e}"})
        finally:
            self.flush()
            self.done = True

    def flush(self) -> None:
        if self._buf_kind and self._buf:
            text = "".join(self._buf)
            if self._buf_kind == "assistant" and text.strip():
                self.last_assistant_text = text
            self._transcript.write({"type": self._buf_kind, "text": text})
        self._buf_kind, self._buf = None, []

    def _append(self, kind: str, text: str) -> None:
        if self._buf_kind != kind:
            self.flush()
            self._buf_kind = kind
        self._buf.append(text)

    def _on_message(self, msg: Any) -> None:
        mtype = str(getattr(msg, "type", "") or "")
        if mtype == "assistant":
            content = getattr(getattr(msg, "message", None), "content", None) or []
            for block in content:
                if getattr(block, "type", None) == "text" and getattr(block, "text", None):
                    self._append("assistant", block.text)
            return
        if mtype == "thinking":
            if getattr(msg, "text", None):
                self._append("thinking", msg.text)
            return
        if mtype == "tool_call":
            status = str(getattr(msg, "status", ""))
            if status not in ("completed", "error"):
                return  # "running" duplicates the completed event
            self.flush()
            call = _normalize_tool_call(msg)
            self.tool_calls.append(call)
            self._transcript.write(
                {
                    "type": "tool_call",
                    "name": msg.name,
                    "status": status,
                    "args": truncate_value(msg.args),
                    "result": truncate_value(msg.result),
                }
            )
            if self._on_tool_call:
                try:
                    self._on_tool_call(call)
                except Exception:  # noqa: BLE001 - progress output must not kill the run
                    pass
            return
        if mtype == "status":
            self.flush()
            self._transcript.write({"type": "status", "text": f"{msg.status} {msg.message or ''}".strip()})
            return
        if mtype in ("usage", "user", "request"):
            return
        self.flush()
        self._transcript.write({"type": mtype or "unknown", "text": truncate(str(msg), 2000)})


def _normalize_tool_call(msg: Any) -> ToolCall:
    name = str(getattr(msg, "name", "") or "tool")
    status = str(getattr(msg, "status", ""))
    args = getattr(msg, "args", None) or {}
    result = getattr(msg, "result", None) or {}
    args = args if isinstance(args, dict) else {}
    result = result if isinstance(result, dict) else {}
    value = result.get("value") if isinstance(result.get("value"), dict) else {}
    kind = _TOOL_KINDS.get(name, "other")
    if result.get("status") not in (None, "success"):
        status = "error"

    if kind == "command":
        command = str(args.get("command", ""))
        exit_code = value.get("exitCode")
        out = (value.get("stdout") or "") + (("\n[stderr]\n" + value["stderr"]) if value.get("stderr") else "")
        return ToolCall(
            name=name,
            kind=kind,
            status=status,
            summary=f"$ {_oneline(command)}" + (f"  (exit {exit_code})" if exit_code is not None else ""),
            command=command,
            exit_code=exit_code if isinstance(exit_code, int) else None,
            output_excerpt=truncate(out, 1500) or None,
        )
    path = args.get("path") or args.get("targetFile") or args.get("file")
    if kind in ("file_edit", "file_delete", "file_read") and path:
        return ToolCall(name=name, kind=kind, status=status, summary=f"{name} {path}", path=str(path))
    if kind == "search":
        q = args.get("pattern") or args.get("query") or args.get("globPattern") or ""
        return ToolCall(name=name, kind=kind, status=status, summary=f"{name} {_oneline(str(q), 120)}")
    return ToolCall(name=name, kind=kind, status=status, summary=name)


def _oneline(text: str, limit: int = 160) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"
