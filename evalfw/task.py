"""Task directories: everything that defines one eval task.

    my-task/
      prompt.md          required  the task given to the executor
      rubric.json        required  frozen rubric (see evalfw.rubric); judge + checks grade against it
      expected.md        optional  notes for the judge (never shown to the executor)
      verify/            optional  hidden verification files; copied in only after the executor finishes
                                   and exposed to checks as $EVALFW_VERIFY_DIR
      reference.patch    optional  a known-good solution (paths relative to the workspace directory);
                                   used by `evalfw task validate` and `--harness replay --model reference`
      task.json          optional  pins the task to a base commit (below)
      setup.patch        optional  pinned tasks only: applied on top of the base before the agent starts
                                   (build settings, pinned versions); paths relative to the repo root
      REVIEW.md          optional  written by `evalfw task from-change`: what a person must still review

A pinned task (``task.json``) starts at its base commit, whatever the state of the
repository it is run from: ``--workspace`` only has to name a clone that contains
the commit. Uncommitted changes there are ignored, and the agent starts in the
task's ``workdir`` (default: the repository root)::

    {
      "schema": "evalfw.task/1",
      "source": {
        "base": "<full commit id the agent starts from>",          # required
        "change": "<commit the task was built from>",              # optional, for reference
        "commits": ["<id>", ...],                                  # optional: every commit of the change
        "repo": "<remote URL of the source repository>",           # optional, for reference
        "jira": "ENG-12345"                                        # optional
      },
      "workdir": "<directory in the repo the agent starts in>",    # optional, default: the repo root
      "environment": "<per-repo environment profile name>"         # optional: see evalfw.environment
    }

A task without ``task.json`` runs in whatever the workspace holds (HEAD plus,
unless ``--clean``, uncommitted changes).

Keep task directories outside the repository being evaluated: an executor
that can read them can see the rubric and hidden tests.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evalfw.environment import Environment, ProfileError, load_environment
from evalfw.rubric import Rubric, RubricError, load_rubric
from evalfw.workspace import Pin

PROMPT = "prompt.md"
RUBRIC = "rubric.json"
EXPECTED = "expected.md"
VERIFY = "verify"
REFERENCE = "reference.patch"
TASK_JSON = "task.json"
SETUP_PATCH = "setup.patch"
REVIEW = "REVIEW.md"
TASK_SCHEMA = "evalfw.task/1"
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_SOURCE_KEYS = {"base", "change", "commits", "repo", "jira", "gerrit"}
_TOP_KEYS = {"schema", "source", "workdir", "environment"}


class TaskError(ValueError):
    pass


@dataclass
class Task:
    dir: Path
    prompt_path: Path
    rubric: Rubric
    expected_path: Path | None
    verify_dir: Path | None
    reference_patch: Path | None
    meta: dict[str, Any] = field(default_factory=dict)  # task.json, if any
    setup_patch: Path | None = None
    environment: Environment | None = None  # the profile task.json names

    @property
    def name(self) -> str:
        return self.dir.name

    @property
    def pin(self) -> Pin | None:
        """Where the task starts, for a pinned task (task.json); None otherwise."""
        if not self.meta:
            return None
        patches = [p for p in (self.environment.setup_patch if self.environment else None, self.setup_patch) if p]
        return Pin(base=self.meta["source"]["base"], workdir=self.meta.get("workdir", ""), setup_patches=patches)

    def to_dict(self) -> dict:
        return {
            "dir": str(self.dir),
            "name": self.name,
            "rubric_hash": self.rubric.hash,
            "has_expected": self.expected_path is not None,
            "has_verify": self.verify_dir is not None,
            "has_reference": self.reference_patch is not None,
            **({"pinned_base": self.meta["source"]["base"], "has_setup_patch": self.setup_patch is not None}
               if self.meta else {}),
            **({"environment": self.environment.to_dict()} if self.environment else {}),
        }


def parse_task_json(raw: Any) -> dict[str, Any]:
    """Validate a task.json object; return it unchanged or raise TaskError listing every problem."""
    if not isinstance(raw, dict):
        raise TaskError("must be a JSON object")
    errors = []
    if raw.get("schema") != TASK_SCHEMA:
        errors.append(f"schema must be {TASK_SCHEMA!r}")
    errors += [f"unknown key {k!r}" for k in raw if k not in _TOP_KEYS]
    src = raw.get("source")
    if not isinstance(src, dict):
        errors.append("source must be an object with at least 'base'")
    else:
        errors += [f"unknown key source.{k}" for k in src if k not in _SOURCE_KEYS]
        base = src.get("base")
        if not isinstance(base, str) or not _SHA_RE.match(base):
            errors.append("source.base must be a commit id (7-64 lowercase hex digits)")
        if "change" in src and not (isinstance(src["change"], str) and _SHA_RE.match(src["change"])):
            errors.append("source.change must be a commit id")
        commits = src.get("commits", [])
        if not isinstance(commits, list) or not all(isinstance(c, str) and _SHA_RE.match(c) for c in commits):
            errors.append("source.commits must be a list of commit ids")
        for k in ("repo", "jira", "gerrit"):
            if k in src and not isinstance(src[k], str):
                errors.append(f"source.{k} must be a string")
    wd = raw.get("workdir", "")
    if not isinstance(wd, str) or Path(wd).is_absolute() or ".." in Path(wd).parts:
        errors.append("workdir must be a relative path inside the repository")
    if "environment" in raw and not isinstance(raw["environment"], str):
        errors.append("environment must be a string")
    if errors:
        raise TaskError("; ".join(errors))
    return raw


def load_task(task_dir: Path) -> Task:
    d = task_dir.expanduser().resolve()
    if not d.is_dir():
        raise TaskError(f"task directory not found: {d}")
    prompt = d / PROMPT
    if not prompt.is_file() or not prompt.read_text(encoding="utf-8").strip():
        raise TaskError(f"{d} has no (non-empty) {PROMPT}")
    try:
        rubric = load_rubric(d / RUBRIC)
    except RubricError as e:
        raise TaskError(f"{d / RUBRIC}: {e}") from None
    expected = d / EXPECTED
    verify = d / VERIFY
    ref = d / REFERENCE
    meta: dict[str, Any] = {}
    if (d / TASK_JSON).is_file():
        try:
            meta = parse_task_json(json.loads((d / TASK_JSON).read_text(encoding="utf-8")))
        except json.JSONDecodeError as e:
            raise TaskError(f"{d / TASK_JSON}: invalid JSON: {e}") from None
        except TaskError as e:
            raise TaskError(f"{d / TASK_JSON}: {e}") from None
    setup = d / SETUP_PATCH
    if setup.is_file() and not meta:
        raise TaskError(f"{setup} needs a {TASK_JSON} with the base commit it applies to")
    environment = None
    if meta.get("environment"):
        try:
            environment = load_environment(meta["environment"])
        except ProfileError as e:
            raise TaskError(f"{d / TASK_JSON}: {e}") from None
    return Task(
        dir=d,
        prompt_path=prompt,
        rubric=rubric,
        expected_path=expected if expected.is_file() and expected.read_text(encoding="utf-8").strip() else None,
        verify_dir=verify if verify.is_dir() else None,
        reference_patch=ref if ref.is_file() and ref.stat().st_size > 0 else None,
        meta=meta,
        setup_patch=setup if setup.is_file() and setup.stat().st_size > 0 else None,
        environment=environment,
    )


def visibility_warning(task: Task, repo_root: Path) -> str | None:
    """Warn when the executor could read the task's rubric / hidden tests from the repo."""
    try:
        task.dir.relative_to(repo_root.resolve())
    except ValueError:
        return None
    return (
        f"task directory {task.dir} is inside the evaluated repository {repo_root}; the executor can read the "
        "rubric and hidden verification files. Keep task directories outside the workspace repo."
    )
