"""Deterministic checks for rubric leaves (run after the executor, before the judge).

Two kinds:

- ``{"cmd": "...", "timeout_s": 300}``: a bash command run in the executor's
  working directory. Exit 0 means met, any other exit code means not met.
  Exit codes 126/127 (command not executable / not found) and a failure to
  start mean the *environment* is broken, so the leaf is ``unverifiable``.
  The hidden verification files are available via ``$EVALFW_VERIFY_DIR``,
  which lives outside the worktree, so the executor never sees them. The
  executor's final message is at ``$EVALFW_FINAL_MESSAGE`` and its other
  records (e.g. ``api_calls.json``, ``result.json``) under ``$EVALFW_EXECUTOR_DIR``.
- ``{"unchanged": ["tests/**", "setup.cfg"]}``: no pre-existing file matching
  a glob may be modified, deleted or renamed by the executor (new files are
  allowed). This catches "fix the test instead of the code".

Commands run with your user's permissions, like the executor itself.
"""

from __future__ import annotations

import fnmatch
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from evalfw.rubric import Node
from evalfw.util import truncate, write_text

DEFAULT_CHECK_TIMEOUT_S = 600
ENV_ERROR_CODES = (126, 127)
OUTPUT_EXCERPT_CHARS = 2000


@dataclass
class CheckResult:
    id: str
    kind: str  # cmd | unchanged
    status: str  # met | not_met | unverifiable
    detail: str
    command: str | None = None
    exit_code: int | None = None
    duration_s: float = 0.0
    output_excerpt: str = ""
    log_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


def glob_match(path: str, pattern: str) -> bool:
    """Gitignore-flavoured glob: ``dir/**`` matches everything below dir; ``*`` may cross '/'."""
    path = path.removeprefix("./")
    if pattern.endswith("/**"):
        base = pattern[:-3].rstrip("/")
        return path == base or path.startswith(base + "/")
    return fnmatch.fnmatch(path, pattern)


def changed_existing_files(name_status: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """(status, path) for pre-existing files the executor modified, deleted or renamed away."""
    out = []
    for status, path in name_status:
        code = status[:1]
        if code == "A":
            continue
        # renames are reported as "old -> new"; the old path is the pre-existing one
        old = path.split(" -> ")[0]
        out.append((status, old))
    return out


def run_unchanged(node: Node, name_status: list[tuple[str, str]], relative_to: str = "") -> CheckResult:
    patterns = node.check["unchanged"]
    prefix = relative_to.strip("/")
    hits = []
    for status, path in changed_existing_files(name_status):
        if prefix and not path.startswith(prefix + "/"):
            continue  # outside the task's workspace directory; patterns are relative to it
        rel = path[len(prefix) + 1:] if prefix else path
        if any(glob_match(rel, p) for p in patterns):
            hits.append(f"{status} {rel}")
    if hits:
        return CheckResult(node.id, "unchanged", "not_met", "protected files were changed: " + ", ".join(hits))
    return CheckResult(node.id, "unchanged", "met", "no protected file was changed (" + ", ".join(patterns) + ")")


def run_command(node: Node, cwd: Path, env: dict[str, str], log_dir: Path) -> CheckResult:
    cmd = node.check["cmd"]
    timeout = float(node.check.get("timeout_s") or DEFAULT_CHECK_TIMEOUT_S)
    log_path = log_dir / f"{node.id}.log"
    started = time.monotonic()
    try:
        proc = subprocess.run(
            ["bash", "-c", cmd], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as e:
        out = _decode(e.stdout) + _decode(e.stderr)
        write_text(log_path, f"$ {cmd}\n[timed out after {timeout:.0f}s]\n{out}")
        return CheckResult(node.id, "cmd", "not_met", f"timed out after {timeout:.0f}s", cmd, None,
                           time.monotonic() - started, truncate(out[-OUTPUT_EXCERPT_CHARS:], OUTPUT_EXCERPT_CHARS), str(log_path))
    except OSError as e:
        write_text(log_path, f"$ {cmd}\n[could not start: {e}]\n")
        return CheckResult(node.id, "cmd", "unverifiable", f"could not start: {e}", cmd, None,
                           time.monotonic() - started, "", str(log_path))
    duration = time.monotonic() - started
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    write_text(log_path, f"$ {cmd}\n[exit {proc.returncode} after {duration:.1f}s]\n{out}")
    excerpt = out[-OUTPUT_EXCERPT_CHARS:] if len(out) > OUTPUT_EXCERPT_CHARS else out
    if proc.returncode == 0:
        status, detail = "met", "exit 0"
    elif proc.returncode in ENV_ERROR_CODES:
        status, detail = "unverifiable", f"exit {proc.returncode}: command not found or not executable (environment problem)"
    else:
        status, detail = "not_met", f"exit {proc.returncode}"
    return CheckResult(node.id, "cmd", status, detail, cmd, proc.returncode, duration, excerpt, str(log_path))


def _decode(b: Any) -> str:
    if b is None:
        return ""
    return b.decode(errors="replace") if isinstance(b, bytes) else str(b)


def check_env(*, verify_dir: Path | None, workspace: Path, worktree: Path, baseline: str,
              run_dir: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    if run_dir is not None:
        # The executor's output: what answer-kind checks (conversational agents) grade.
        env.update({
            "EVALFW_RUN_DIR": str(run_dir),
            "EVALFW_EXECUTOR_DIR": str(run_dir / "executor"),
            "EVALFW_FINAL_MESSAGE": str(run_dir / "executor" / "final_message.md"),
        })
    env.update(
        {
            "EVALFW_VERIFY_DIR": str(verify_dir) if verify_dir else "",
            "EVALFW_WORKSPACE": str(workspace),
            "EVALFW_WORKTREE": str(worktree),
            "EVALFW_BASELINE": baseline,
            "EVALFW_PYTHON": sys.executable,  # has evalfw installed (e.g. for `-m evalfw.pc`)
            # keep tools from writing caches into the worktree where we can
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


def run_checks(
    nodes: list[Node],
    *,
    cwd: Path,
    env: dict[str, str],
    name_status: list[tuple[str, str]],
    subdir: str,
    log_dir: Path,
    on_result: Any = None,
) -> list[CheckResult]:
    results = []
    for node in nodes:
        if "unchanged" in node.check:
            res = run_unchanged(node, name_status, subdir)
        else:
            res = run_command(node, cwd, env, log_dir)
        results.append(res)
        if on_result:
            on_result(res)
    return results
