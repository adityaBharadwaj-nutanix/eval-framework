"""OpenCode harness, driven through the ``opencode run --format json`` CLI.

Each ``send`` is one ``opencode run`` process. Follow-up turns continue the same
OpenCode session with ``--session <id>``. The JSON event stream (one object per
line: ``step_start`` / ``tool_use`` / ``text`` / ``reasoning`` / ``step_finish`` /
``error``) is normalized into the evalfw transcript and ``ToolCall`` list.

By default the Nutanix ``nutanix-harness`` launcher is used when it is on PATH:
it validates the gateway key, sets the device id and composes the managed
config before exec'ing the real binary. Calling the raw ``opencode`` binary
directly would bypass that (no credentials). Override with ``EVALFW_OPENCODE_BIN``.

Permissions: ``--auto`` approves everything the active config does not
explicitly deny (nobody can answer prompts in a headless run). Per-role
overrides are merged on top of the user's config via ``OPENCODE_CONFIG_CONTENT``.
Ambient OpenCode config (rules, agents, MCP servers) is always loaded; the
Cursor-only ``--setting-sources`` flag does not apply.

Sandbox: with the launcher, only the real ``opencode`` process (which runs the
agent's tools) goes inside bwrap; the launcher itself runs outside, with its
credentials, and is pointed at a wrapper script through ``OPENCODE_REAL_BIN``.
The harness's state directory (its session database) is bound read-write, its
config directory and install root read-only. MCP servers or plugins that live
elsewhere under ``$HOME`` need ``--sandbox-ro``. Only the launcher's own
variables reach the sandbox (see ``_LAUNCHER_ENV``); MCP credentials from
``mcp.env`` do not.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from evalfw.harness.base import (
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
from evalfw.harness.proc import kill_group as _kill_group
from evalfw.harness.proc import tail as _tail
from evalfw.util import truncate, truncate_value

BIN_ENV = "EVALFW_OPENCODE_BIN"
_WRAPPER = "nutanix-harness"

# Model params accepted via --model-param, mapped to `opencode run` flags.
_PARAM_FLAGS = {"variant": "--variant", "agent": "--agent"}

EXECUTOR_PERMISSION: dict[str, Any] = {"question": "deny"}
# The judge may read and run commands but must not change the workspace.
# bash stays enabled (builds/tests); side effects are detected with git afterwards.
READ_ONLY_PERMISSION: dict[str, Any] = {
    "question": "deny",
    "edit": "deny",
    "write": "deny",
    "task": "deny",
    "bash": {"*": "allow"},
}

_TOOL_KINDS = {
    "bash": "command",
    "edit": "file_edit",
    "write": "file_edit",
    "multiedit": "file_edit",
    "patch": "file_edit",
    "apply_patch": "file_edit",
    "read": "file_read",
    "list": "file_read",
    "glob": "search",
    "grep": "search",
    "codesearch": "search",
}

_MODEL_LINE = re.compile(r"^[\w.-]+/[\w.:@-]+$")
_PATCH_FILE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.M)


def _resolve_bin() -> str | None:
    explicit = os.environ.get(BIN_ENV)
    if explicit:
        return shutil.which(explicit) or (explicit if Path(explicit).is_file() else None)
    for cand in (_WRAPPER, str(Path("~/.local/bin").expanduser() / _WRAPPER), "opencode",
                 str(Path("~/.opencode/bin/opencode").expanduser())):
        found = shutil.which(cand) or (cand if Path(cand).is_file() and os.access(cand, os.X_OK) else None)
        if found:
            return found
    return None


def _run_cli(binary: str, args: list[str], timeout_s: float, cwd: str | None = None) -> subprocess.CompletedProcess:
    """Run an opencode subcommand; stdout is read from a temporary file, not a pipe.

    opencode exits without draining a piped stdout, which cuts large output
    (``export`` of a long session) off after 64-128 KB.
    """
    with tempfile.TemporaryFile() as out:
        cp = subprocess.run([binary, *args], cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.PIPE,
                            timeout=timeout_s)
        out.seek(0)
        cp.stdout = out.read().decode("utf-8", errors="replace")
    cp.stderr = cp.stderr.decode("utf-8", errors="replace")
    return cp


def export_session(binary: str, session_id: str, cwd: Path, timeout_s: float = 120) -> Any:
    """``opencode export <id>`` as JSON (the launcher may print notices before it)."""
    cp = _run_cli(binary, ["export", session_id], timeout_s, cwd=str(cwd))
    return parse_export(cp.stdout, cp.returncode, cp.stderr)


def parse_export(text: str, returncode: int = 0, stderr: str = "") -> Any:
    start = 0 if text.startswith("{") else text.find("\n{") + 1
    if start == 0 and not text.startswith("{"):
        raise ValueError(f"no JSON in export output (exit {returncode}): {_oneline(stderr or text, 300)}")
    return json.JSONDecoder().raw_decode(text, start)[0]


# Environment the real opencode needs inside the sandbox. The launcher sets these; the gateway key
# itself is in OPENCODE_AUTH_FILE (inside the state directory). Credentials the launcher exports
# for MCP servers (mcp.env: JIRA_TOKEN, ...) are not passed: add them with --sandbox-env if a task
# needs such a server.
_LAUNCHER_ENV = ("OPENCODE_*", "OPENCODE_AUTH_FILE", "NUTANIX_HARNESS_FLAVOR", "HARNESS_DEVICE_ID")
# A raw opencode binary reads provider keys from its auth file; a key it takes from the
# environment (e.g. ANTHROPIC_API_KEY) must be added with --sandbox-env.
_RAW_ENV = ("OPENCODE_*",)


def _launcher_sandbox_paths(launcher: str) -> tuple[Path, list[Path], list[Path]]:
    """(real opencode binary, read-write paths, read-only paths) for the nutanix-harness launcher.

    Mirrors the launcher's own defaults and overrides (flavor, state/config dirs).
    """
    home = Path.home()
    env = os.environ
    develop = (env.get("NUTANIX_HARNESS_FLAVOR") or
               ("develop" if Path(launcher).name == f"{_WRAPPER}-develop" else "production")) == "develop"
    sfx = "-develop" if develop else ""
    state = Path(env.get("OPENCODE_HARNESS_STATE_DIR") or home / f".local/share/opencode-harness{sfx}")
    config = Path(env.get("OPENCODE_CONFIG_DIR") or home / f".config/nutanix-harness{sfx}")
    real = Path(env.get("OPENCODE_REAL_BIN") or env.get("OPENCODE_REAL_BINARY")
                or home / f".opencode{sfx}/bin/opencode")
    rw = [state] + [Path(env[k]) for k in ("OPENCODE_DATA_DIR", "OPENCODE_HARNESS_AUDIT_DIR",
                                           "OPENCODE_HARNESS_TMPDIR") if env.get(k)]
    real = Path(os.path.realpath(real))
    return real, rw, [config, real.parent.parent]


def _raw_sandbox_paths(binary: str) -> tuple[list[Path], list[Path]]:
    """(read-write, read-only) paths for a raw ``opencode`` binary (XDG defaults)."""
    home = Path.home()
    real = Path(os.path.realpath(shutil.which(binary) or binary))
    rw = [home / ".local/share/opencode", home / ".local/state/opencode", home / ".cache/opencode"]
    return rw, [home / ".config/opencode", real.parent.parent]


class OpenCodeHarness(Harness):
    name = "opencode"
    sandbox_support = SANDBOX_BWRAP

    def __init__(self, binary: str | None = None) -> None:
        self._bin = binary or _resolve_bin()

    @property
    def is_wrapper(self) -> bool:
        return bool(self._bin) and Path(self._bin).name.startswith(_WRAPPER)

    def preflight(self) -> None:
        if not self._bin:
            raise HarnessError(
                f"opencode not found (looked for {_WRAPPER} and opencode on PATH); "
                f"install it or set {BIN_ENV}"
            )
        if self.is_wrapper:
            try:
                cp = _run_cli(self._bin, ["check-auth"], 120)
            except subprocess.TimeoutExpired as e:
                raise HarnessError(f"{_WRAPPER} check-auth timed out") from e
            if cp.returncode != 0:
                tail = truncate((cp.stderr or cp.stdout).strip(), 800)
                raise HarnessError(f"{_WRAPPER} credentials are not usable: {tail}")

    def list_models(self) -> list[dict[str, Any]]:
        if not self._bin:
            return []
        cp = _run_cli(self._bin, ["models", "--verbose"], 180)
        if cp.returncode != 0:
            raise HarnessError(f"opencode models failed: {truncate(cp.stderr.strip(), 800)}")
        return _parse_models(cp.stdout)

    def open_session(self, cfg: SessionConfig) -> Session:
        if not self._bin:
            raise HarnessError(f"opencode not found; set {BIN_ENV}")
        unknown = sorted(set(cfg.model.params) - set(_PARAM_FLAGS))
        if unknown:
            raise HarnessError(
                f"unsupported opencode model param(s) {', '.join(unknown)}; supported: {', '.join(sorted(_PARAM_FLAGS))}"
            )
        session = _OpenCodeSession(self._bin, cfg)
        if cfg.sandbox is not None:
            if self.is_wrapper:
                real, rw, ro = _launcher_sandbox_paths(self._bin)
                if not real.is_file():
                    raise HarnessError(f"real opencode binary {real} not found (set OPENCODE_REAL_BIN)")
                sb = cfg.sandbox.extended(rw=rw, ro=[*ro, *cfg.extra_dirs], env=_LAUNCHER_ENV)
                session.env_overrides["OPENCODE_REAL_BIN"] = str(sb.write_wrapper("opencode", [str(real)], chdir=cfg.cwd))
            else:
                rw, ro = _raw_sandbox_paths(self._bin)
                sb = cfg.sandbox.extended(rw=rw, ro=[*ro, *cfg.extra_dirs], env=_RAW_ENV)
                session.command_prefix = [str(sb.write_wrapper("opencode-sandbox", [], chdir=cfg.cwd))]
        return session


def _parse_models(text: str) -> list[dict[str, Any]]:
    """Parse ``opencode models --verbose``: an id line followed by a JSON object, repeated.

    Launcher banner lines before the first model are ignored.
    """
    out: list[dict[str, Any]] = []
    decoder = json.JSONDecoder()
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not _MODEL_LINE.match(line):
            continue
        info: dict[str, Any] = {}
        rest = "\n".join(lines[i:]).lstrip()
        if rest.startswith("{"):
            try:
                info, end = decoder.raw_decode(rest)
                i += rest[:end].count("\n") + 1
            except ValueError:
                info = {}
        variants = info.get("variants") if isinstance(info.get("variants"), dict) else {}
        params = {"variant": sorted(variants)} if variants else {}
        out.append({"id": line, "display_name": str(info.get("name") or line.split("/", 1)[1]), "params": params})
    return out


class _OpenCodeSession(Session):
    def __init__(self, binary: str, cfg: SessionConfig) -> None:
        self._bin = binary
        self._cfg = cfg
        self._transcript = TranscriptWriter(cfg.transcript_path)
        self._stderr_path = cfg.transcript_path.with_name(cfg.transcript_path.stem + ".stderr.log")
        self._session_id: str | None = None
        self._conversation: Any = None
        self.command_prefix: list[str] = []  # bwrap prefix (raw opencode in a sandbox)
        self.env_overrides: dict[str, str] = {}  # e.g. OPENCODE_REAL_BIN (launcher in a sandbox)

    def _command(self) -> list[str]:
        cmd = [*self.command_prefix, self._bin, "run", "--format", "json", "--auto", "--thinking", "-m", self._cfg.model.id,
               "--dir", str(self._cfg.cwd), "--title", f"evalfw-{self._cfg.role}"]
        for k, v in sorted(self._cfg.model.params.items()):
            cmd += [_PARAM_FLAGS[k], v]
        if self._session_id:
            cmd += ["--session", self._session_id]
        return cmd

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        perm = READ_ONLY_PERMISSION if self._cfg.read_only else EXECUTOR_PERMISSION
        overlay: dict[str, Any] = {"permission": perm}
        if self._cfg.extra_dirs:
            overlay["permission"] = {
                **perm,
                "external_directory": {str(d) + "/*": "allow" for d in self._cfg.extra_dirs},
            }
        existing = env.get("OPENCODE_CONFIG_CONTENT")
        if existing:
            try:
                base = json.loads(existing)
                base.setdefault("permission", {}).update(overlay["permission"])
                overlay = base
            except ValueError:
                pass
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(overlay)
        env.update(self.env_overrides)
        return env

    def send(self, prompt: str, timeout_s: float) -> TurnResult:
        cmd = self._command()
        self._transcript.write({"type": "user", "text": prompt})
        self._transcript.write({"type": "status", "text": "spawn " + " ".join(cmd[len(self.command_prefix) + 1:])})
        started = time.monotonic()
        stderr_fh = self._stderr_path.open("a", encoding="utf-8")
        try:
            # The prompt goes in argv after "--" so it is never parsed as a flag.
            proc = subprocess.Popen(
                [*cmd, "--", prompt],
                cwd=str(self._cfg.cwd),
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stderr_fh,
                text=True,
                bufsize=1,
                start_new_session=True,  # the launcher forks opencode; kill the whole group
            )
        except OSError as e:
            stderr_fh.close()
            self._transcript.write({"type": "error", "text": str(e)})
            return TurnResult(status=STARTUP_ERROR, error=f"could not start opencode: {e}")

        pump = _EventPump(proc, self._transcript, self._cfg.on_tool_call)
        thread = threading.Thread(target=pump.run, name=f"evalfw-{self._cfg.role}-events", daemon=True)
        thread.start()
        thread.join(timeout_s)
        timed_out = thread.is_alive()
        if timed_out:
            self._transcript.write({"type": "status", "text": f"timeout after {timeout_s:.0f}s; terminating"})
            _kill_group(proc)
            thread.join(30)
        try:
            returncode = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _kill_group(proc, sig=signal.SIGKILL)
            returncode = proc.wait()
        stderr_fh.close()
        pump.flush()
        duration = time.monotonic() - started

        if pump.session_id:
            self._session_id = pump.session_id
        stderr_tail = _tail(self._stderr_path, 1500)

        status, error = FINISHED, None
        if timed_out:
            status, error = TIMEOUT, f"turn exceeded {timeout_s:.0f}s and was terminated"
        elif not pump.saw_event:
            status = STARTUP_ERROR
            error = f"opencode exited with code {returncode} before starting a session" + (
                f": {stderr_tail}" if stderr_tail else ""
            )
        elif pump.errors:
            status, error = ERROR, "; ".join(pump.errors)
        elif returncode != 0:
            status, error = ERROR, f"opencode exited with code {returncode}" + (f": {stderr_tail}" if stderr_tail else "")

        self._export()
        self._transcript.write({"type": "result", "status": status, "error": error, "usage": pump.usage})
        return TurnResult(
            status=status,
            final_text=pump.final_text(),
            duration_s=duration,
            usage=pump.usage,
            error=error,
            tool_calls=pump.tool_calls,
            meta={"session_id": self._session_id, "exit_code": returncode, "steps": pump.steps,
                  "cost": round(pump.cost, 6)},
        )

    def _export(self) -> None:
        if not self._session_id:
            return
        try:
            self._conversation = export_session(self._bin, self._session_id, self._cfg.cwd)
        except Exception as e:  # noqa: BLE001 - conversation export is best effort
            self._transcript.write({"type": "status", "text": f"export failed: {e}"})

    def export_conversation(self) -> Any:
        return self._conversation

    def close(self) -> None:
        pass


class _EventPump:
    """Reads the JSON event stream from stdout and writes the evalfw transcript."""

    def __init__(self, proc: subprocess.Popen, transcript: TranscriptWriter, on_tool_call: Any) -> None:
        self._proc = proc
        self._transcript = transcript
        self._on_tool_call = on_tool_call
        self._texts: list[tuple[str, str]] = []  # (messageID, text) in order
        self.tool_calls: list[ToolCall] = []
        self.usage: dict[str, int] = {}
        self.cost = 0.0
        self.steps = 0
        self.errors: list[str] = []
        self.session_id: str | None = None
        self.saw_event = False

    def run(self) -> None:
        assert self._proc.stdout is not None
        try:
            for raw in self._proc.stdout:
                line = raw.strip()
                if not line.startswith("{"):
                    continue  # launcher banner lines
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    self._on_event(ev)
        except Exception as e:  # noqa: BLE001 - surfaced via TurnResult
            self.errors.append(f"event stream: {e}")
            self._transcript.write({"type": "error", "text": f"event stream: {e}"})

    def flush(self) -> None:
        pass  # events are written as they arrive

    def final_text(self) -> str:
        if not self._texts:
            return ""
        last_msg = self._texts[-1][0]
        text = "".join(t for m, t in self._texts if m == last_msg)
        # Some gateway models leak their reasoning delimiter into the text part.
        if "</think>" in text:
            text = text.rsplit("</think>", 1)[1]
        return text.strip()

    def _on_event(self, ev: dict[str, Any]) -> None:
        self.saw_event = True
        self.session_id = ev.get("sessionID") or self.session_id
        etype = ev.get("type")
        part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
        if etype == "text":
            text = str(part.get("text") or "")
            if text:
                self._texts.append((str(part.get("messageID") or ""), text))
                self._transcript.write({"type": "assistant", "text": text})
        elif etype == "reasoning":
            text = str(part.get("text") or "")
            if text.strip():
                self._transcript.write({"type": "thinking", "text": text})
        elif etype == "tool_use":
            self._on_tool(part)
        elif etype == "step_finish":
            self.steps += 1
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            for key, val in (("input_tokens", tokens.get("input")), ("output_tokens", tokens.get("output")),
                             ("reasoning_tokens", tokens.get("reasoning")), ("cache_read_tokens", cache.get("read")),
                             ("cache_write_tokens", cache.get("write"))):
                if isinstance(val, int):
                    self.usage[key] = self.usage.get(key, 0) + val
            if isinstance(part.get("cost"), (int, float)):
                self.cost += float(part["cost"])
        elif etype == "error":
            msg = _error_message(ev.get("error"))
            self.errors.append(msg)
            self._transcript.write({"type": "error", "text": msg})
        elif etype != "step_start":
            self._transcript.write({"type": str(etype or "unknown"), "text": truncate(json.dumps(ev, default=str), 2000)})

    def _on_tool(self, part: dict[str, Any]) -> None:
        state = part.get("state") if isinstance(part.get("state"), dict) else {}
        status = str(state.get("status") or "")
        if status not in ("completed", "error"):
            return
        call = _normalize_tool_call(part)
        self.tool_calls.append(call)
        self._transcript.write(
            {
                "type": "tool_call",
                "name": call.name,
                "status": call.status,
                "args": truncate_value(state.get("input")),
                "result": truncate_value(state.get("output") if status == "completed" else state.get("error")),
            }
        )
        if self._on_tool_call:
            try:
                self._on_tool_call(call)
            except Exception:  # noqa: BLE001 - progress output must not kill the run
                pass


def _error_message(err: Any) -> str:
    if isinstance(err, dict):
        data = err.get("data") if isinstance(err.get("data"), dict) else {}
        msg = data.get("message") or err.get("message")
        name = err.get("name")
        if msg:
            return f"{name}: {msg}" if name else str(msg)
        return truncate(json.dumps(err, default=str), 1000)
    return str(err or "unknown error")


def _normalize_tool_call(part: dict[str, Any]) -> ToolCall:
    name = str(part.get("tool") or "tool")
    state = part.get("state") or {}
    status = "completed" if state.get("status") == "completed" else "error"
    args = state.get("input") if isinstance(state.get("input"), dict) else {}
    meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
    kind = _TOOL_KINDS.get(name, "other")

    if kind == "command":
        command = str(args.get("command", ""))
        exit_code = meta.get("exit")
        out = state.get("output") if status == "completed" else state.get("error")
        out = out if isinstance(out, str) else (meta.get("output") or "")
        if isinstance(exit_code, int) and exit_code != 0:
            status = "error"
        return ToolCall(
            name=name,
            kind=kind,
            status=status,
            summary=f"$ {_oneline(command)}" + (f"  (exit {exit_code})" if isinstance(exit_code, int) else ""),
            command=command,
            exit_code=exit_code if isinstance(exit_code, int) else None,
            output_excerpt=truncate(out, 1500) or None,
        )
    path = args.get("filePath") or args.get("path") or meta.get("filepath")
    if name in ("patch", "apply_patch") and not path:
        files = _PATCH_FILE.findall(str(args.get("patchText") or args.get("patch") or ""))
        path = ", ".join(f.strip() for f in files) or None
    if kind in ("file_edit", "file_read") and path:
        return ToolCall(name=name, kind=kind, status=status, summary=f"{name} {path}", path=str(path))
    if kind == "search":
        q = args.get("pattern") or args.get("query") or ""
        return ToolCall(name=name, kind=kind, status=status, summary=f"{name} {_oneline(str(q), 120)}")
    return ToolCall(name=name, kind=kind, status=status, summary=name)


def _oneline(text: str, limit: int = 160) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"
