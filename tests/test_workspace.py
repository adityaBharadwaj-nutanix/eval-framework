import subprocess
from pathlib import Path

import pytest

from evalfw import workspace as ws


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    (r / "pkg").mkdir(parents=True)
    (r / "a.txt").write_text("one\n")
    (r / "pkg" / "b.txt").write_text("bee\n")
    (r / ".gitignore").write_text("ignored/\n")
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "init")
    return r


def test_non_git_dir_is_rejected(tmp_path: Path):
    with pytest.raises(ws.WorkspaceError, match="not inside a git repository"):
        ws.resolve_repo(tmp_path)


def test_repo_without_commits_is_rejected(tmp_path: Path):
    _git(tmp_path, "init", "-q")
    with pytest.raises(ws.WorkspaceError, match="no commits"):
        ws.resolve_repo(tmp_path)


def test_prepare_carries_uncommitted_and_captures_only_agent_changes(repo: Path, tmp_path: Path):
    (repo / "a.txt").write_text("one\nlocal edit\n")  # tracked, uncommitted
    (repo / "new.txt").write_text("untracked\n")  # untracked
    (repo / "ignored").mkdir()
    (repo / "ignored" / "x").write_text("x")  # ignored -> not carried

    w = ws.prepare(repo, tmp_path / "runs" / "wt", carry_uncommitted=True)
    try:
        assert (w.path / "a.txt").read_text() == "one\nlocal edit\n"
        assert (w.path / "new.txt").exists()
        assert not (w.path / "ignored").exists()
        assert w.carried_tracked_changes and w.carried_untracked_files == 1

        # simulate the agent
        (w.path / "pkg" / "b.txt").write_text("bee\nchanged\n")
        (w.path / "c.txt").write_text("created\n")
        ch = ws.capture_changes(w, tmp_path / "evidence")
        paths = sorted(p for _, p in ch.name_status)
        assert paths == ["c.txt", "pkg/b.txt"]  # local edits are NOT attributed to the agent
        assert ch.insertions == 2 and ch.patch_path.read_bytes()

        assert ws.check_untouched(w, tmp_path / "evidence") == {"modified": False}
        (w.path / "judge_was_here").write_text("oops")
        side = ws.check_untouched(w, tmp_path / "evidence")
        assert side["modified"] and side["files"] == ["judge_was_here"]
    finally:
        ws.cleanup(w)
    assert not w.path.exists()
    assert "wt" not in _git(repo, "worktree", "list")
    # the user's working tree is untouched
    assert (repo / "a.txt").read_text() == "one\nlocal edit\n"
    assert not (repo / "c.txt").exists()


def test_clean_mode_and_subdirectory(repo: Path, tmp_path: Path):
    (repo / "a.txt").write_text("dirty\n")
    w = ws.prepare(repo / "pkg", tmp_path / "wt", carry_uncommitted=False)
    try:
        assert (w.path / "a.txt").read_text() == "one\n"
        assert w.agent_cwd == w.path / "pkg"
        ch = ws.capture_changes(w, tmp_path / "ev")
        assert ch.empty
    finally:
        ws.cleanup(w)
