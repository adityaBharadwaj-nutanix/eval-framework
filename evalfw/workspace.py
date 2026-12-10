"""Isolated per-run workspaces: a fresh, self-contained clone of the source repo.

Flow:
1. ``prepare``: the source directory must be inside a git repo with at least
   one commit. We make a new repository, fetch only the source HEAD commit and
   its history (up to a depth), check it out detached, optionally carry over
   uncommitted + untracked changes, and record a *baseline* commit inside it. Everything the agent does is measured against that baseline,
   so your pre-existing local changes are never attributed to the agent.
2. ``capture_changes``: after the executor, stage everything and record a
   *result* commit; write the patch / stat / name-status as evidence.
3. ``check_untouched``: after the judge, verify the clone still matches the
   result commit; anything else is a judge side effect and is reported.
4. ``cleanup``: remove the clone (unless kept).

A *pinned* task (``task.json``, see ``evalfw.task``) names its base commit, so the
clone starts there instead of at the source HEAD. The source repo then only has to
contain that commit: its HEAD, branch and uncommitted changes are ignored, and the
agent's directory is the task's ``workdir``, not the one ``--workspace`` points at.
The setup patches (the environment profile's, then the task's own ``setup.patch``:
build settings, pinned versions) are applied on top of the base and become part of
the baseline.

Why a clone and not ``git worktree``: a worktree shares the source repo's
object store and refs, so ``git log --all`` (other branches, stashes, reflogs,
remote-tracking refs) could show the agent a later fix. The clone holds only
HEAD's ancestry, has no remotes, and nothing in it points back at the source.
It is fetched over ``file://`` (a new pack, never hard links to the source's
objects). Its history is shallow by default (``DEFAULT_HISTORY_DEPTH``
commits): a full clone of a large repo takes minutes and gigabytes per run.

The source repo is only read; nothing is written to it.

Commits are made with a fixed identity, hooks disabled and no signing, so the
user's git config never interferes.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_GIT_ISOLATION = [
    "-c", "user.name=evalfw",
    "-c", "user.email=evalfw@localhost",
    "-c", "commit.gpgsign=false",
    "-c", "core.hooksPath=/dev/null",
]


# Commits of history fetched into a run's clone; None means all of HEAD's ancestry.
DEFAULT_HISTORY_DEPTH = 100

# Worktrees live away from run outputs (rubric, verify/, earlier runs): an agent
# that looks at `..` from its worktree must not find them.
WORKTREE_ROOT_ENV = "EVALFW_WORKTREE_ROOT"
DEFAULT_WORKTREE_ROOT = "~/.cache/evalfw/worktrees"


class WorkspaceError(Exception):
    pass


@dataclass
class Pin:
    """Where a pinned task starts: a base commit, the agent's directory in it and an optional setup patch."""

    base: str  # a commit id, full or abbreviated
    workdir: str = ""  # directory the agent starts in, relative to the repo root; "" is the root
    setup_patches: list[Path] = field(default_factory=list)  # applied in order at the repo root, on top of the base


def worktree_root() -> Path:
    return Path(os.environ.get(WORKTREE_ROOT_ENV) or DEFAULT_WORKTREE_ROOT).expanduser().resolve()


def new_worktree_dest(source: Path, root: Path | None = None) -> Path:
    """A fresh location for a run's worktree: ``<root>/<random>/<repo name>``.

    The random parent (mode 0700) holds nothing else but evalfw's sandbox
    scratch files; remove it with ``remove_worktree_parent`` after ``cleanup``.
    """
    top, *_ = resolve_repo(source)
    root = (root or worktree_root()).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="", dir=root)) / top.name


def remove_worktree_parent(dest: Path, root: Path) -> None:
    """Delete the random parent made by ``new_worktree_dest`` (after ``cleanup``)."""
    parent = dest.parent
    if parent.parent == root.expanduser().resolve():
        shutil.rmtree(parent, ignore_errors=True)


def git(
    args: list[str],
    cwd: Path,
    *,
    input: bytes | None = None,
    check: bool = True,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *_GIT_ISOLATION, *args],
        cwd=str(cwd),
        input=input,
        capture_output=True,
        text=not binary and input is None,
    )
    if check and proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
        raise WorkspaceError(f"git {' '.join(args)} failed in {cwd}: {err.strip()}")
    return proc


def _out(args: list[str], cwd: Path) -> str:
    return git(args, cwd).stdout.strip()


@dataclass
class Workspace:
    source_root: Path  # top level of the user's repo
    source_subdir: str  # where the command was pointed, relative to source_root
    source_head: str
    source_branch: str | None
    path: Path  # root of the run's clone
    agent_cwd: Path  # path / source_subdir
    baseline: str
    carried_tracked_changes: bool = False
    carried_untracked_files: int = 0
    history_depth: int | None = None  # None: full history
    result_commit: str | None = None
    removed: bool = False
    pinned: bool = False  # started at a task's base commit (source_head is that commit)
    setup_patches: list[str] = field(default_factory=list)  # applied on top of the base, in order

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_root": str(self.source_root),
            "source_subdir": self.source_subdir,
            "source_head": self.source_head,
            "source_branch": self.source_branch,
            "worktree": str(self.path),
            "agent_cwd": str(self.agent_cwd),
            "baseline_commit": self.baseline,
            "result_commit": self.result_commit,
            "carried_tracked_changes": self.carried_tracked_changes,
            "carried_untracked_files": self.carried_untracked_files,
            "method": "clone",
            "history_depth": self.history_depth or "full",
            "worktree_removed": self.removed,
            "pinned": self.pinned,
            **({"setup_patches": self.setup_patches} if self.setup_patches else {}),
        }


@dataclass
class Changes:
    patch_path: Path
    text_patch: str  # non-binary diff for prompts
    stat: str
    name_status: list[tuple[str, str]] = field(default_factory=list)
    files_changed: int = 0
    insertions: int = 0
    deletions: int = 0
    warning: str | None = None

    @property
    def empty(self) -> bool:
        return self.files_changed == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "patch_path": str(self.patch_path),
            "files_changed": self.files_changed,
            "insertions": self.insertions,
            "deletions": self.deletions,
            "name_status": [{"status": s, "path": p} for s, p in self.name_status],
            "stat": self.stat,
            "warning": self.warning,
        }


def resolve_repo(source: Path) -> tuple[Path, str, str, str | None]:
    """Return (top_level, subdir, head_sha, branch) or raise WorkspaceError."""
    src = source.expanduser().resolve()
    if not src.is_dir():
        raise WorkspaceError(f"workspace {src} is not a directory")
    probe = git(["rev-parse", "--show-toplevel"], src, check=False)
    if probe.returncode != 0:
        raise WorkspaceError(
            f"{src} is not inside a git repository.\n"
            "evalfw uses git to isolate each run and to capture what the agent changed.\n"
            f"  Fix:  cd {src} && git init && git add -A && git commit -m 'initial'\n"
            "  or pass --workspace <path-to-a-git-repo>"
        )
    top = Path(probe.stdout.strip()).resolve()
    head = git(["rev-parse", "--verify", "HEAD"], top, check=False)
    if head.returncode != 0:
        raise WorkspaceError(f"git repository {top} has no commits yet; commit once and retry.")
    branch = git(["symbolic-ref", "--short", "-q", "HEAD"], top, check=False).stdout.strip() or None
    return top, str(src.relative_to(top)), head.stdout.strip(), branch


def resolve_pin(source: Path, pin: Pin) -> str:
    """The full id of a pinned task's base commit in the repo at ``source``; raise if it is not there."""
    top = resolve_repo(source)[0]
    proc = git(["rev-parse", "-q", "--verify", f"{pin.base}^{{commit}}"], top, check=False)
    if proc.returncode != 0:
        raise WorkspaceError(
            f"the task is pinned to base commit {pin.base[:12]}, which is not in {top}.\n"
            "  Run from (or pass --workspace) a clone of the task's repository that has this commit, or fetch it:\n"
            f"  git -C {top} fetch <remote> {pin.base}"
        )
    return proc.stdout.strip()


def _check_workdir(workdir: str) -> str:
    wd = workdir.strip().strip("/")
    if wd in ("", "."):
        return ""
    if Path(wd).is_absolute() or ".." in Path(wd).parts:
        raise WorkspaceError(f"workdir {workdir!r} must be a path inside the repository")
    return wd


def prepare(source: Path, dest: Path, *, carry_uncommitted: bool = True,
            history_depth: int | None = DEFAULT_HISTORY_DEPTH, pin: Pin | None = None) -> Workspace:
    """Clone ``source`` into ``dest``. With ``pin``, start at its base commit (uncommitted changes are never carried)."""
    top, subdir, head, branch = resolve_repo(source)
    if pin is not None:
        head, subdir, branch = resolve_pin(top, pin), _check_workdir(pin.workdir), None
        carry_uncommitted = False
    if dest.exists():
        raise WorkspaceError(f"workspace destination {dest} already exists")
    if history_depth is not None and history_depth < 1:
        raise WorkspaceError(f"history depth must be at least 1 (got {history_depth})")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        _clone_head(top, head, dest, history_depth)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise

    ws = Workspace(
        source_root=top,
        source_subdir=subdir,
        source_head=head,
        source_branch=branch,
        path=dest,
        agent_cwd=(dest / subdir) if subdir not in ("", ".") else dest,
        baseline=head,
        history_depth=history_depth,
        pinned=pin is not None,
    )
    try:
        if carry_uncommitted:
            _carry_changes(ws)
        for patch in pin.setup_patches if pin is not None else []:
            _apply_setup_patch(ws, patch)
        git(["add", "-A"], dest)
        if pin is not None:
            msg = "evalfw: baseline" + (" (task base + setup patches)" if ws.setup_patches else "")
        else:
            msg = "evalfw: baseline" + (" (source HEAD + uncommitted changes)" if carry_uncommitted else "")
        git(["commit", "-q", "--no-verify", "--allow-empty", "-m", msg], dest)
        ws.baseline = _out(["rev-parse", "HEAD"], dest)
        ws.agent_cwd.mkdir(parents=True, exist_ok=True)
    except Exception:
        cleanup(ws)
        raise
    return ws


def _clone_head(top: Path, head: str, dest: Path, history_depth: int | None) -> None:
    """A new repo at ``dest`` holding ``head`` and its history only: no other refs, no remote."""
    git(["init", "-q", str(dest)], top)
    depth = [f"--depth={history_depth}"] if history_depth else []
    # file:// makes git pack only what is reachable from `head` instead of hard-linking every object.
    git(["-c", "protocol.version=2", "fetch", "-q", "--no-tags", "--no-write-fetch-head", *depth,
         top.as_uri(), head], dest)
    git(["checkout", "-q", "--detach", head], dest)
    git(["reflog", "expire", "--expire=all", "--all"], dest, check=False)


def _apply_setup_patch(ws: Workspace, patch: Path) -> None:
    proc = git(["apply", "--binary", "--whitespace=nowarn", str(patch.resolve())], ws.path, check=False)
    if proc.returncode != 0:
        raise WorkspaceError(f"the setup patch {patch} does not apply to the task's base commit: {proc.stderr.strip()}")
    ws.setup_patches.append(str(patch))


def _carry_changes(ws: Workspace) -> None:
    patch = git(["diff", "HEAD", "--binary"], ws.source_root, binary=True).stdout
    if patch:
        applied = git(["apply", "--binary", "--whitespace=nowarn", "-"], ws.path, input=patch, check=False)
        if applied.returncode != 0:
            raise WorkspaceError(
                "could not carry uncommitted changes into the workspace clone "
                f"({applied.stderr.decode(errors='replace').strip()}); commit/stash them or use --clean"
            )
        ws.carried_tracked_changes = True
    listing = git(["ls-files", "--others", "--exclude-standard", "-z"], ws.source_root).stdout
    for rel in filter(None, listing.split("\0")):
        src, dst = ws.source_root / rel, ws.path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            dst.symlink_to(src.readlink())
        elif src.is_file():
            shutil.copy2(src, dst)
        else:
            continue
        ws.carried_untracked_files += 1


def capture_changes(ws: Workspace, evidence_dir: Path) -> Changes:
    """Snapshot the executor's work as a commit and write diff evidence."""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    warning = None
    git(["add", "-A"], ws.path)
    commit = git(["commit", "-q", "--no-verify", "--allow-empty", "-m", "evalfw: executor result"], ws.path, check=False)
    if commit.returncode == 0:
        ws.result_commit = _out(["rev-parse", "HEAD"], ws.path)
        rng = [ws.baseline, ws.result_commit]
    else:
        # e.g. the agent left a merge/rebase in progress; diff the index instead.
        warning = f"could not record result commit: {commit.stderr.strip()}"
        rng = ["--cached", ws.baseline]

    patch_path = evidence_dir / "changes.patch"
    patch_path.write_bytes(git(["diff", "--binary", *rng], ws.path, binary=True).stdout)
    text_patch = git(["diff", *rng], ws.path).stdout
    stat = git(["diff", "--stat", *rng], ws.path).stdout.rstrip()
    name_status = []
    for line in git(["diff", "--name-status", "-M", *rng], ws.path).stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            name_status.append((parts[0], " -> ".join(parts[1:])))
    ins = dels = 0
    for line in git(["diff", "--numstat", *rng], ws.path).stdout.splitlines():
        a, d, *_ = line.split("\t")
        ins += int(a) if a.isdigit() else 0
        dels += int(d) if d.isdigit() else 0
    (evidence_dir / "diffstat.txt").write_text(stat + "\n", encoding="utf-8")
    return Changes(
        patch_path=patch_path,
        text_patch=text_patch,
        stat=stat,
        name_status=name_status,
        files_changed=len(name_status),
        insertions=ins,
        deletions=dels,
        warning=warning,
    )


def check_untouched(ws: Workspace, evidence_dir: Path) -> dict[str, Any]:
    """After the judge: did anything change relative to the result snapshot?"""
    head = _out(["rev-parse", "HEAD"], ws.path)
    status = git(["status", "--porcelain", "--untracked-files=all"], ws.path).stdout
    expected_head = ws.result_commit or ws.baseline
    if head == expected_head and not status.strip():
        return {"modified": False}
    git(["add", "-A"], ws.path)
    patch = git(["diff", "--cached", "--binary", expected_head], ws.path, binary=True).stdout
    files = git(["diff", "--cached", "--name-only", expected_head], ws.path).stdout.split()
    path = evidence_dir / "judge_side_effects.patch"
    path.write_bytes(patch)
    return {
        "modified": True,
        "head_moved": head != expected_head,
        "files": files,
        "patch_path": str(path),
    }


def restore_result(ws: Workspace) -> list[str]:
    """Undo anything changed since the result snapshot (e.g. by verification checks).

    Returns the paths that had changed. Ignored files (build output, caches) are kept.
    Only possible when a result commit exists.
    """
    status = git(["status", "--porcelain", "--untracked-files=all"], ws.path).stdout
    files = [line[3:] for line in status.splitlines() if line.strip()]
    if files and ws.result_commit is not None:
        git(["reset", "-q", "--hard", ws.result_commit], ws.path)
        git(["clean", "-fdq"], ws.path)
    return files


def apply_patch(repo_dir: Path, patch: Path) -> list[str]:
    """Apply a patch (paths relative to ``repo_dir``) inside a git work tree; return touched paths."""
    top = Path(_out(["rev-parse", "--show-toplevel"], repo_dir))
    prefix = _out(["rev-parse", "--show-prefix"], repo_dir).rstrip("/")
    args = ["apply", "--whitespace=nowarn"] + ([f"--directory={prefix}"] if prefix else [])
    proc = git([*args, "--numstat", str(patch)], top, check=False)
    if proc.returncode != 0:
        raise WorkspaceError(f"cannot read patch {patch}: {proc.stderr.strip()}")
    touched = [line.split("\t")[-1] for line in proc.stdout.splitlines() if line.strip()]
    proc = git([*args, str(patch)], top, check=False)
    if proc.returncode != 0:
        raise WorkspaceError(f"patch {patch} does not apply: {proc.stderr.strip()}")
    return touched


def cleanup(ws: Workspace) -> None:
    if ws.removed:
        return
    shutil.rmtree(ws.path, ignore_errors=True)
    ws.removed = True
