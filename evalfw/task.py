"""Task directories: everything that defines one eval task.

    my-task/
      prompt.md          required  the task given to the executor
      rubric.json        required  frozen rubric (see evalfw.rubric); judge + checks grade against it
      expected.md        optional  notes for the judge (never shown to the executor)
      verify/            optional  hidden verification files; copied in only after the executor finishes
                                   and exposed to checks as $EVALFW_VERIFY_DIR
      reference.patch    optional  a known-good solution (paths relative to the workspace directory);
                                   used by `evalfw task validate` and `--harness replay --model reference`

Keep task directories outside the repository being evaluated: an executor
that can read them can see the rubric and hidden tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from evalfw.rubric import Rubric, RubricError, load_rubric

PROMPT = "prompt.md"
RUBRIC = "rubric.json"
EXPECTED = "expected.md"
VERIFY = "verify"
REFERENCE = "reference.patch"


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

    @property
    def name(self) -> str:
        return self.dir.name

    def to_dict(self) -> dict:
        return {
            "dir": str(self.dir),
            "name": self.name,
            "rubric_hash": self.rubric.hash,
            "has_expected": self.expected_path is not None,
            "has_verify": self.verify_dir is not None,
            "has_reference": self.reference_patch is not None,
        }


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
    return Task(
        dir=d,
        prompt_path=prompt,
        rubric=rubric,
        expected_path=expected if expected.is_file() and expected.read_text(encoding="utf-8").strip() else None,
        verify_dir=verify if verify.is_dir() else None,
        reference_patch=ref if ref.is_file() and ref.stat().st_size > 0 else None,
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
