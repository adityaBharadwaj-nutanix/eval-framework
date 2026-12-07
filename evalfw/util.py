"""Small shared helpers: logging to stderr, JSON IO, truncation, slugs."""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_QUIET = False


def set_quiet(quiet: bool) -> None:
    global _QUIET
    _QUIET = quiet


def log(msg: str, *, tag: str = "evalfw", force: bool = False) -> None:
    """Progress line on stderr (stdout is reserved for the final summary)."""
    if _QUIET and not force:
        return
    stamp = time.strftime("%H:%M:%S")
    try:
        print(f"{stamp} [{tag}] {msg}", file=sys.stderr, flush=True)
    except OSError:
        pass  # stderr is gone (its terminal closed: SIGHUP); progress lines must not stop the report


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str, ensure_ascii=False) + "\n", encoding="utf-8")


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def truncate(text: str | None, limit: int) -> str:
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


def truncate_value(value: Any, limit: int = 4000) -> Any:
    """Cap large tool args/results before they land in transcripts."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return truncate(value, limit)
    try:
        blob = json.dumps(value, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return truncate(str(value), limit)
    if len(blob) <= limit:
        return value
    return truncate(blob, limit)


def slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return (slug[:max_len].rstrip("-")) or "task"


def task_title(prompt_text: str, fallback: str) -> str:
    """First markdown heading of the prompt, else the file stem."""
    for line in prompt_text.splitlines():
        m = re.match(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$", line)
        if m:
            return m.group(1)
    return fallback


def short_summary(summary: str, root: Path | str) -> str:
    """Progress display: drop the noisy `cd <worktree> &&` prefix and absolute worktree paths."""
    r = str(root)
    for prefix in (f"$ cd {r} && ", f"$ cd {r}; "):
        if summary.startswith(prefix):
            summary = "$ " + summary[len(prefix):]
    return summary.replace(r + "/", "").replace(r, ".")
