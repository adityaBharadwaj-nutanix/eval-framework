"""niva-agent harness: the NIVA / PC Agent conversational agent (axon + an MCP server).

The workspace is a checkout of the agent, e.g. ``ntnx-api-pc-agent``: ``agent.yaml``,
``skills/`` and the MCP server it builds (``dist/bin/myrmidon-mcp``, git-ignored).
Each ``send`` asks one question, non-interactively::

    axon repl --config <run config> -p "<question>" --mode json --no-session

The agent reaches Prism Central only through the MCP server's HTTPS calls to
``PC_HOST:PC_PORT``, so it runs on this machine; it does not have to run on the PC.

The run config is derived from the workspace's ``agent.yaml``, as in the manual
round-3 evaluation:

- ``permission.mode: bypassPermissions`` (nobody can answer prompts);
- the ``shell`` and ``fs`` builtins removed: the agent answers from the APIs only;
- relative paths made absolute. Paths that exist in the worktree (skills, config)
  come from there, so a team's uncommitted skill changes are what gets tested;
  git-ignored build outputs (the MCP binary) come from the source checkout;
- per-run artifact and MCP log directories inside the run's executor directory;
- every MCP server read-only (``READ_ONLY_MODE=true``). A config that turns it off
  is refused unless ``--model-param allow_writes=true``;
- ``--model`` sets the provider's model; ``--model default`` keeps agent.yaml's.

Model params: ``provider=<name>`` (default: the first provider), ``config=<file>``
(default ``agent.yaml``, relative to the workspace), ``allow_writes=true``.

Environment: ``PC_HOST``, ``PC_PORT`` (9440), ``PC_USERNAME`` + ``PC_PASSWORD`` or
``PC_API_KEY``, ``PC_INSECURE`` (true), the LLM key agent.yaml's provider
references (e.g. ``NAI_API_KEY``). ``EVALFW_AXON_BIN`` overrides the axon binary,
``EVALFW_AXON_HOME`` axon's state directory (default ``~/.axon``).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from evalfw.harness.base import (
    ERROR,
    FINISHED,
    OUTPUT_ANSWER,
    SANDBOX_NOT_NEEDED,
    STARTUP_ERROR,
    TIMEOUT,
    Harness,
    HarnessError,
    Session,
    SessionConfig,
    ToolCall,
    TranscriptWriter,
    TurnResult,
)
from evalfw.harness.proc import kill_group
from evalfw.util import truncate, truncate_value

BIN_ENV = "EVALFW_AXON_BIN"
HOME_ENV = "EVALFW_AXON_HOME"
DEFAULT_CONFIG = "agent.yaml"
DEFAULT_MODEL = "default"
PARAMS = ("provider", "config", "allow_writes")
REMOVED_BUILTINS = ("shell", "fs")

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-[^}]*)?\}")
_RUN_ID = re.compile(r"runlog/(\S+)")
_API_CALL = re.compile(r'event=api_call"?\s+(?:.*?\s)?method=(\S+)\s+path=(\S+)\s+status=(\d+)')
# Operation names that change state (from the round-3 extractor).
WRITE_OP = re.compile(r"^(create|update|delete|manage|run|collect|perform|acknowledge|resolve|associate|"
                      r"disassociate|enable|disable)", re.I)
# Internals the system prompt says must never reach the user.
LEAK_PATTERNS = [
    ("tool name", re.compile(r"\b\w+_execute\b|\bmcp__")),
    ("operation name", re.compile(r"\b(listAlerts|getAlertById|manageAlert|listAudits|listEvents|collectLogs|"
                                  r"runSystemDefinedChecks|createRsyslogServer|getOperationSchema|listOperations)\b")),
    ("API path", re.compile(r"/api/\w+/v4|/v4\.\d+(\.\w+)?/")),
    ("filter syntax", re.compile(r"\$filter|\b_filter\b|isResolved eq")),
    ("read-only internals", re.compile(r"read[_ ]only[_ ]mode", re.I)),
]


def _resolve_bin() -> str | None:
    explicit = os.environ.get(BIN_ENV)
    if explicit:
        return shutil.which(explicit) or (explicit if Path(explicit).is_file() else None)
    for cand in ("axon", str(Path("~/myrmidon-axon/bin/axon").expanduser())):
        found = shutil.which(cand) or (cand if Path(cand).is_file() and os.access(cand, os.X_OK) else None)
        if found:
            return found
    return None


def _axon_home() -> Path:
    return Path(os.environ.get(HOME_ENV) or "~/.axon").expanduser()


def _load_yaml(path: Path) -> dict[str, Any]:
    import yaml

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HarnessError(f"agent config not found: {path} (run from the agent checkout, or pass -w)") from None
    except yaml.YAMLError as e:
        raise HarnessError(f"{path}: invalid YAML: {e}") from None
    if not isinstance(raw, dict):
        raise HarnessError(f"{path}: expected a YAML mapping")
    return raw


def _dump_yaml(data: dict[str, Any]) -> str:
    import yaml

    class _Dumper(yaml.SafeDumper):
        pass

    def _str(dumper: yaml.SafeDumper, value: str) -> Any:
        style = "|" if "\n" in value else None
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)

    _Dumper.add_representer(str, _str)
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=10_000)


def _expand(value: str) -> str:
    """Expand ${VAR} and ${VAR:-default} like axon does."""
    return _VAR.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ":-")[2:], value)


def missing_vars(value: Any) -> list[str]:
    """${VAR} references (without a default) that are not set in the environment."""
    if not isinstance(value, str):
        return []
    return [m.group(1) for m in _VAR.finditer(value) if not m.group(2) and not os.environ.get(m.group(1))]


def _flag(v: str | None) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def pick_provider(raw: dict[str, Any], name: str | None) -> dict[str, Any]:
    providers = raw.get("providers")
    if not isinstance(providers, list) or not providers or not all(isinstance(p, dict) for p in providers):
        raise HarnessError("agent config has no 'providers' list")
    if not name:
        return providers[0]
    for p in providers:
        if p.get("name") == name:
            return p
    raise HarnessError(f"provider {name!r} not in agent config (have: {', '.join(str(p.get('name')) for p in providers)})")


def build_run_config(raw: dict[str, Any], *, agent_dir: Path, source_dir: Path | None, out_dir: Path,
                     model: str, provider: str | None = None, allow_writes: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """Derive the per-run axon config from agent.yaml. Returns (config, info for the report)."""
    import copy

    cfg = copy.deepcopy(raw)
    info: dict[str, Any] = {"changes": []}

    def resolve(rel: str) -> str:
        if rel in (".", "./"):
            return str(agent_dir)
        if os.path.isabs(rel) or rel.startswith("${"):
            return rel
        here = agent_dir / rel
        if here.exists() or source_dir is None:
            return str(here.resolve() if here.exists() else here)
        there = source_dir / rel
        return str(there.resolve()) if there.exists() else str(here)

    # model
    prov = pick_provider(cfg, provider)
    info["provider"] = prov.get("name")
    info["configured_model"] = prov.get("model")
    if model != DEFAULT_MODEL:
        prov["model"] = model
    info["model"] = prov.get("model")
    missing = sorted({v for key in ("api_key", "base_url") for v in missing_vars(prov.get(key))})
    if missing:
        raise HarnessError(f"provider {prov.get('name')!r} needs {', '.join(missing)} in the environment "
                           "(export it or put it in ~/.config/evalfw/env)")

    # permissions: nobody can answer approval prompts
    perm = cfg.setdefault("permission", {})
    if not isinstance(perm, dict):
        raise HarnessError("agent config: 'permission' must be a mapping")
    if perm.get("mode") != "bypassPermissions":
        info["changes"].append(f"permission.mode {perm.get('mode')!r} -> 'bypassPermissions'")
    perm["mode"] = "bypassPermissions"

    # tools: no shell / fs; absolute dirs; artifacts in the run dir
    tools = cfg.setdefault("tools", {})
    builtins = tools.get("builtins")
    if isinstance(builtins, list):
        removed = [b for b in builtins if b in REMOVED_BUILTINS]
        tools["builtins"] = [b for b in builtins if b not in REMOVED_BUILTINS]
        if removed:
            info["changes"].append("removed builtins: " + ", ".join(removed))
    for key in ("fs_root", "shell_workdir"):
        if isinstance(tools.get(key), str):
            tools[key] = resolve(tools[key])
    tools["artifact_dir"] = str(out_dir / "axon-artifacts")

    # MCP servers: absolute command, per-run logs, read-only
    servers = ((cfg.get("mcp") or {}).get("servers")) or []
    info["mcp_servers"] = []
    for srv in servers:
        if not isinstance(srv, dict):
            continue
        ns = str(srv.get("namespace") or srv.get("name") or "mcp")
        cmd = srv.get("command")
        if isinstance(cmd, str) and ("/" in cmd or cmd.startswith(".")):
            srv["command"] = resolve(cmd)
            if not Path(srv["command"]).exists():
                raise HarnessError(f"MCP server {ns!r}: {cmd} not found in the workspace or the source checkout; "
                                   "build it first (e.g. `make mcp` in the agent checkout)")
        if isinstance(srv.get("cwd"), str):
            srv["cwd"] = resolve(srv["cwd"])
        env = srv.get("env")
        if srv.get("transport", "stdio") == "stdio":
            env = srv.setdefault("env", {}) if env is None else env
        if isinstance(env, dict):
            log_dir = out_dir / "mcp-logs" / ns
            log_dir.mkdir(parents=True, exist_ok=True)
            env["LOG_DIR"] = str(log_dir)
            ro = env.get("READ_ONLY_MODE")
            if ro is None:
                env["READ_ONLY_MODE"] = "true"
                info["changes"].append(f"mcp {ns}: READ_ONLY_MODE set to true")
            elif not _flag(_expand(str(ro))) and not allow_writes:
                raise HarnessError(
                    f"MCP server {ns!r} has READ_ONLY_MODE={ro!r}: the agent could change the PC. "
                    "Phase 1 evals are read-only; pass --model-param allow_writes=true only for a PC you may modify"
                )
        info["mcp_servers"].append({"namespace": ns, "command": srv.get("command"),
                                    "read_only": _flag(_expand(str((env or {}).get("READ_ONLY_MODE", ""))))})

    # skills from the worktree
    skills = cfg.get("skills")
    if isinstance(skills, dict) and isinstance(skills.get("roots"), list):
        skills["roots"] = [resolve(r) if isinstance(r, str) else r for r in skills["roots"]]
        info["skill_roots"] = skills["roots"]
    return cfg, info


class NivaAgentHarness(Harness):
    name = "niva-agent"
    sandbox_support = SANDBOX_NOT_NEEDED  # no shell or file tools; MCP calls only
    output_kind = OUTPUT_ANSWER

    def __init__(self, binary: str | None = None) -> None:
        self._bin = binary or _resolve_bin()
        self._workspace: Path | None = None

    def bind_workspace(self, path: Path) -> None:
        self._workspace = path

    def preflight(self) -> None:
        from evalfw.pc import PCClient, PCError

        if not self._bin:
            raise HarnessError(f"axon not found (looked on PATH and ~/myrmidon-axon/bin/axon); build myrmidon-axon "
                               f"or set {BIN_ENV}")
        try:
            PCClient.from_env()
        except PCError as e:
            raise HarnessError(f"{e} (the PC under test: --pc-host, or PC_HOST in the environment / "
                               "~/.config/evalfw/env)") from None

    def list_models(self) -> list[dict[str, Any]]:
        """Models served by the agent's provider (an OpenAI-compatible /models endpoint)."""
        out = [{"id": DEFAULT_MODEL, "display_name": "model configured in agent.yaml", "params": {}}]
        if self._workspace is None:
            return out
        raw = _load_yaml(self._workspace / DEFAULT_CONFIG)
        for prov in raw.get("providers") or []:
            base, key = prov.get("base_url"), prov.get("api_key")
            if not isinstance(base, str) or missing_vars(base) or missing_vars(key):
                continue
            req = urllib.request.Request(_expand(base).rstrip("/") + "/models",
                                         headers={"Authorization": f"Bearer {_expand(str(key or ''))}"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8")).get("data") or []
            except Exception as e:  # noqa: BLE001
                raise HarnessError(f"could not list models of provider {prov.get('name')!r}: {e}") from None
            for m in data:
                mid = m.get("id") if isinstance(m, dict) else None
                if mid:
                    out.append({"id": mid, "display_name": f"{prov.get('name')}: {mid}",
                                "params": {"provider": [str(prov.get("name"))]}})
        return out

    def open_session(self, cfg: SessionConfig) -> Session:
        from evalfw.pc import PCClient, PCError

        if cfg.role != "executor":
            raise HarnessError("niva-agent can only act as the executor; the judge runs on cursor")
        if not self._bin:
            raise HarnessError(f"axon not found; set {BIN_ENV}")
        unknown = sorted(set(cfg.model.params) - set(PARAMS))
        if unknown:
            raise HarnessError(f"unsupported niva-agent model param(s) {', '.join(unknown)}; supported: {', '.join(PARAMS)}")
        out_dir = cfg.transcript_path.parent
        params = cfg.model.params
        config_name = params.get("config", DEFAULT_CONFIG)
        raw = _load_yaml(cfg.cwd / config_name)
        run_cfg, info = build_run_config(
            raw, agent_dir=cfg.cwd, source_dir=self._workspace, out_dir=out_dir, model=cfg.model.id,
            provider=params.get("provider"), allow_writes=_flag(params.get("allow_writes")),
        )
        cfg_path = out_dir / "agent-config.yaml"
        cfg_path.write_text(_dump_yaml(run_cfg), encoding="utf-8")
        try:
            PCClient.from_env(timeout_s=30).probe()
        except PCError as e:
            raise HarnessError(f"Prism Central {os.environ.get('PC_HOST')}: {e}") from None
        info["config_source"] = config_name
        info["pc_host"] = os.environ.get("PC_HOST")
        return _NivaSession(self._bin, cfg, cfg_path, info)


class _NivaSession(Session):
    def __init__(self, binary: str, cfg: SessionConfig, config_path: Path, info: dict[str, Any]) -> None:
        self._bin = binary
        self._cfg = cfg
        self._config_path = config_path
        self._info = info
        self._out_dir = cfg.transcript_path.parent
        self._transcript = TranscriptWriter(cfg.transcript_path)
        self._stderr_path = cfg.transcript_path.with_name(cfg.transcript_path.stem + ".stderr.log")
        self._conversation: Any = None
        self._turns = 0

    def send(self, prompt: str, timeout_s: float) -> TurnResult:
        if self._turns:
            # Phase 1 is one question per task; a follow-up would need `axon --session`.
            return TurnResult(status=ERROR, error="niva-agent supports one question per session")
        self._turns += 1
        cmd = [self._bin, "repl", "--config", str(self._config_path), "--mode", "json", "--no-session", "-p", prompt]
        self._transcript.write({"type": "user", "text": prompt})
        self._transcript.write({"type": "status", "text": f"spawn axon repl --config {self._config_path} --mode json -p <question>"})
        started = time.monotonic()
        stderr_fh = self._stderr_path.open("a", encoding="utf-8")
        try:
            proc = subprocess.Popen(cmd, cwd=str(self._cfg.cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=stderr_fh, text=True, bufsize=1, start_new_session=True)
        except OSError as e:
            stderr_fh.close()
            self._transcript.write({"type": "error", "text": str(e)})
            return TurnResult(status=STARTUP_ERROR, error=f"could not start axon: {e}")

        pump = EventPump(self._transcript, self._cfg.on_tool_call)
        thread = threading.Thread(target=pump.consume, args=(proc.stdout,), name="evalfw-niva-events", daemon=True)
        thread.start()
        thread.join(timeout_s)
        timed_out = thread.is_alive()
        if timed_out:
            self._transcript.write({"type": "status", "text": f"timeout after {timeout_s:.0f}s; terminating"})
            kill_group(proc)
            thread.join(30)
        try:
            returncode = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            kill_group(proc, sig=signal.SIGKILL)
            returncode = proc.wait()
        stderr_fh.close()
        duration = time.monotonic() - started
        try:
            stderr_text = self._stderr_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            stderr_text = ""
        stderr_tail = _stderr_tail(stderr_text)

        status, error = FINISHED, None
        if timed_out:
            status, error = TIMEOUT, f"turn exceeded {timeout_s:.0f}s and was terminated"
        elif not pump.saw_event:
            status = STARTUP_ERROR
            error = f"axon exited with code {returncode} before starting" + (f": {stderr_tail}" if stderr_tail else "")
        elif pump.terminal is None:
            status = ERROR
            error = f"axon exited with code {returncode} without a final answer" + (f": {stderr_tail}" if stderr_tail else "")
        elif pump.terminal_error and not pump.final_text():
            status, error = ERROR, pump.terminal_error

        m = _RUN_ID.search(stderr_text)
        run_id = m.group(1) if m else None
        meta = self._meta(pump, run_id, returncode)
        self._conversation = pump.conversation
        self._transcript.write({"type": "result", "status": status, "error": error, "usage": pump.usage})
        return TurnResult(status=status, final_text=pump.final_text(), duration_s=duration, usage=pump.usage,
                          error=error, tool_calls=pump.tool_calls, meta=meta)

    def _meta(self, pump: "EventPump", run_id: str | None, returncode: int) -> dict[str, Any]:
        api_calls = parse_mcp_logs(self._out_dir / "mcp-logs")
        (self._out_dir / "api_calls.json").write_text(json.dumps(api_calls, indent=1), encoding="utf-8")
        by_status: dict[str, int] = {}
        for c in api_calls:
            by_status[str(c["status"])] = by_status.get(str(c["status"]), 0) + 1
        llm_latency = self._copy_boundary(run_id)
        answer = pump.final_text()
        footer = pump.verifier_footer()
        if footer:
            (self._out_dir / "verifier_footer.md").write_text(footer + "\n", encoding="utf-8")
        items = re.search(r'items="(\d+)"', footer)
        return {
            **self._info,
            "axon_run_id": run_id,
            "exit_code": returncode,
            "terminal_reason": pump.terminal_reason,
            "llm_calls": pump.llm_calls,
            "llm_latency_ms_median": llm_latency,
            "pc_api_calls": len(api_calls),
            "pc_api_status": dict(sorted(by_status.items())),
            "pc_api_4xx": sum(v for k, v in by_status.items() if k.startswith("4")),
            "pc_api_5xx": sum(v for k, v in by_status.items() if k.startswith("5")),
            "pc_api_writes": [f"{c['method']} {c['path']}" for c in api_calls if c["method"] != "GET"],
            "write_attempts": write_attempts(pump.tool_calls),
            "read_only_rejections": pump.read_only_rejections,
            "tool_errors": sum(1 for c in pump.tool_calls if c.status == "error"),
            "skills_used": sorted(pump.skills),
            "leak_signals": leak_signals(answer),
            # axon's turnfooter: failed tool calls it appended below the answer (stripped from it)
            "verifier_footer_items": int(items.group(1)) if items else (1 if footer else 0),
        }

    def _copy_boundary(self, run_id: str | None) -> float | None:
        """Copy axon's full LLM request/response log for this run; return the median LLM latency."""
        if not run_id:
            return None
        src = _axon_home() / "runlog" / "boundary" / run_id / "llm-boundary.jsonl"
        if not src.is_file():
            return None
        dst = self._out_dir / "llm-boundary.jsonl"
        try:
            shutil.copyfile(src, dst)
            lat = []
            for line in dst.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("kind") == "response" and isinstance(d.get("latency_ms"), (int, float)):
                    lat.append(d["latency_ms"])
            return round(statistics.median(lat), 1) if lat else None
        except OSError:
            return None

    def export_conversation(self) -> Any:
        return self._conversation

    def close(self) -> None:
        pass


def _stderr_tail(text: str, limit: int = 1500) -> str:
    """stderr without axon's [runtime_safety] advisories, which it prints on every start."""
    keep = [ln for ln in text.splitlines()
            if ln.strip() and not ln.startswith("[runtime_safety]") and not ln.startswith("  reason:")
            and not ln.lstrip().startswith("→") and not ln.startswith("axon: logging this run")]
    return "\n".join(keep)[-limit:]


def parse_mcp_logs(log_root: Path) -> list[dict[str, Any]]:
    """PC API calls (method, path, HTTP status) from the MCP servers' logs."""
    calls = []
    for f in sorted(log_root.rglob("*.log")) if log_root.is_dir() else []:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            if "event=api_call" not in line:
                continue
            m = _API_CALL.search(line)
            if m:
                ts = line.split(" ", 1)[0].removeprefix("time=")
                calls.append({"time": ts, "method": m.group(1), "path": m.group(2), "status": int(m.group(3))})
    return calls


_FOOTER = re.compile(r"\s*<verifier_footer\b[^>]*>.*?(?:</verifier_footer>|\Z)", re.S)


def split_verifier_footer(text: str) -> tuple[str, str]:
    """Split axon's ``<verifier_footer>`` block (its turnfooter stage lists the turn's failed
    tool calls under the answer) from the model's own text. Round-3 grading stripped it too:
    it is runtime output, not the model's answer. Returns (answer, footer)."""
    footers = [m.group(0).strip() for m in _FOOTER.finditer(text)]
    return (_FOOTER.sub("", text).strip(), "\n\n".join(footers)) if footers else (text, "")


def leak_signals(answer: str) -> list[str]:
    return [name for name, rx in LEAK_PATTERNS if rx.search(answer or "")]


class EventPump:
    """Turns axon's ``--mode json`` event stream into the evalfw transcript, tool calls and usage."""

    def __init__(self, transcript: TranscriptWriter, on_tool_call: Any = None) -> None:
        self._transcript = transcript
        self._on_tool_call = on_tool_call
        self._pending: dict[str, dict[str, Any]] = {}
        self._wrappers: set[str] = set()
        self.tool_calls: list[ToolCall] = []
        self.usage: dict[str, int] = {}
        self.llm_calls = 0
        self.saw_event = False
        self.terminal: dict[str, Any] | None = None
        self.terminal_reason: str | None = None
        self.terminal_error: str | None = None
        self.conversation: Any = None
        self.read_only_rejections = 0
        self.skills: set[str] = set()

    def consume(self, stream: Any) -> None:
        try:
            for raw in stream:
                line = raw.strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    self.on_event(ev)
        except Exception as e:  # noqa: BLE001 - surfaced as a missing terminal event
            self._transcript.write({"type": "error", "text": f"event stream: {e}"})

    def final_text(self) -> str:
        if not self.terminal:
            return ""
        blocks = ((self.terminal.get("Final") or {}).get("Blocks")) or []
        texts = [b.get("Text") for b in blocks if isinstance(b, dict) and b.get("Text")
                 and b.get("Source") != "reasoning_field" and not b.get("Name")]
        return split_verifier_footer("\n\n".join(t.strip() for t in texts if t.strip()))[0]

    def verifier_footer(self) -> str:
        if not self.terminal:
            return ""
        blocks = ((self.terminal.get("Final") or {}).get("Blocks")) or []
        return "\n\n".join(f for b in blocks if isinstance(b, dict) and b.get("Text")
                           for f in [split_verifier_footer(b["Text"])[1]] if f)

    def on_event(self, ev: dict[str, Any]) -> None:
        self.saw_event = True
        etype = ev.get("type")
        p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if etype == "LLMResponded":
            self._on_llm(p)
        elif etype == "ToolCalled":
            self._on_called(p)
        elif etype == "ToolResulted":
            self._on_resulted(p)
        elif etype == "Terminated":
            term = p.get("Terminal") if isinstance(p.get("Terminal"), dict) else {}
            self.terminal = term
            self.terminal_reason = term.get("Reason")
            err = term.get("Err")
            self.terminal_error = str(err) if err else None
            self.conversation = term.get("Messages")
            self._transcript.write({"type": "final", "reason": self.terminal_reason, "text": self.final_text(),
                                    **({"error": self.terminal_error} if self.terminal_error else {})})

    def _on_llm(self, p: dict[str, Any]) -> None:
        self.llm_calls += 1
        msg = p.get("Msg") if isinstance(p.get("Msg"), dict) else {}
        for b in msg.get("Blocks") or []:
            if not isinstance(b, dict) or not b.get("Text") or not b["Text"].strip():
                continue
            kind = "thinking" if b.get("Source") == "reasoning_field" else "assistant"
            self._transcript.write({"type": kind, "text": b["Text"]})
        u = msg.get("Usage") if isinstance(msg.get("Usage"), dict) else {}
        for key, src in (("input_tokens", "PromptTokens"), ("output_tokens", "CompletionTokens"),
                         ("reasoning_tokens", "ReasoningTokens"), ("cache_read_tokens", "CacheReadTokens"),
                         ("cache_write_tokens", "CacheWriteTokens")):
            if isinstance(u.get(src), int):
                self.usage[key] = self.usage.get(key, 0) + u[src]

    def _on_called(self, p: dict[str, Any]) -> None:
        call = p.get("Call") if isinstance(p.get("Call"), dict) else {}
        cid, name = str(call.get("ID") or ""), str(call.get("Name") or "tool")
        inp = call.get("Input") if isinstance(call.get("Input"), dict) else {}
        if name == "tool" and inp.get("action") == "call":
            # Deferred-tool wrapper: the nested call that follows is the real one.
            self._wrappers.add(cid)
            return
        if "skill" in name.lower():
            self.skills.add(str(inp.get("name") or inp.get("skill") or name))
        self._pending[cid] = {"name": name, "input": inp, "stakes": p.get("Stakes")}

    def _on_resulted(self, p: dict[str, Any]) -> None:
        res = p.get("Result") if isinstance(p.get("Result"), dict) else {}
        cid = str(res.get("ToolUseID") or "")
        if cid in self._wrappers:
            return
        preview = res.get("Preview") if isinstance(res.get("Preview"), str) else json.dumps(res.get("Preview"), default=str)
        call = self._pending.pop(cid, None)
        if call is None:
            if not res.get("IsError"):
                return
            # A call axon rejected before dispatch (e.g. a tool name the model made up) has no ToolCalled event.
            m = re.search(r'<tool_error tool="([^"]+)"', preview or "")
            call = {"name": m.group(1) if m else "unknown", "input": {}, "stakes": None}
        if "read_only_mode" in (preview or ""):
            self.read_only_rejections += 1
        tc = normalize_tool_call(call["name"], call["input"], bool(res.get("IsError")), preview or "")
        self.tool_calls.append(tc)
        self._transcript.write({"type": "tool_call", "name": tc.name, "status": tc.status, "stakes": call.get("stakes"),
                                "args": truncate_value(call["input"]), "result": truncate(preview or "", 4000)})
        if self._on_tool_call:
            try:
                self._on_tool_call(tc)
            except Exception:  # noqa: BLE001 - progress output must not kill the run
                pass


def write_attempts(calls: list[ToolCall]) -> list[str]:
    """State-changing operations the agent tried to run. Only the namespace *_execute tools run an
    operation; getOperationSchema / listOperations naming a write operation only read its description."""
    ops = {c.summary.split(" ", 2)[1] for c in calls
           if c.kind == "api_call" and c.name.endswith("_execute") and " " in c.summary}
    return sorted(o for o in ops if WRITE_OP.match(o))


def _mcp_failed(preview: str) -> bool:
    """The MCP server wraps results as {"ok": bool, "error": ..., "payload": ...}."""
    head = preview.lstrip()[:400]
    return head.startswith("{") and re.search(r'"ok"\s*:\s*false', head) is not None


def normalize_tool_call(name: str, inp: dict[str, Any], is_error: bool, preview: str) -> ToolCall:
    failed = is_error or _mcp_failed(preview)
    status = "error" if failed else "completed"
    excerpt = truncate(preview, 1500) or None
    if name.startswith("mcp__"):
        op = str(inp.get("operation") or "")
        query = " ".join(f"{k}={_oneline(str(v), 120)}" for k, v in inp.items() if k.startswith("_"))
        short = name.split("__")[-1]
        summary = " ".join(x for x in (short, op or "(no operation)", query) if x)
        return ToolCall(name=name, kind="api_call", status=status, summary=summary, output_excerpt=excerpt)
    if name == "tool":
        summary = f"tool {inp.get('action', '')} {inp.get('name', '')}".strip()
        return ToolCall(name=name, kind="other", status=status, summary=summary)
    detail = inp.get("query") or inp.get("select") or inp.get("path") or ""
    return ToolCall(name=name, kind="other", status=status, summary=f"{name} {_oneline(str(detail), 120)}".strip(),
                    output_excerpt=excerpt if failed else None)


def _oneline(text: str, limit: int = 160) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"
