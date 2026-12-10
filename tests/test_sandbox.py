import subprocess
from pathlib import Path

import pytest

from evalfw import sandbox as sb
from evalfw import workspace as ws


def test_path_tool_roots_binds_install_roots_but_never_home_or_dot_local(tmp_path: Path):
    home = tmp_path / "home"
    for d in ("tools/maven/bin", ".local/bin", "bin", "scripts"):
        (home / d).mkdir(parents=True)
    path = ":".join([str(home / "tools/maven/bin"), str(home / ".local/bin"), str(home / "bin"),
                     str(home / "scripts"), "/usr/bin", str(home / "missing/bin"), ""])
    roots = sb.path_tool_roots(home, path)
    assert roots == [home / "tools/maven", home / ".local/bin", home / "bin", home / "scripts"]


def test_build_drops_missing_paths_and_binds_that_would_expose_hidden_ones(tmp_path: Path):
    home, runs, repo = tmp_path / "home", tmp_path / "data/runs", tmp_path / "repo"
    for d in (home, runs, repo):
        d.mkdir(parents=True)
    box = sb.Sandbox.build(scratch=tmp_path / "scratch", rw=[repo, tmp_path / "nope"], ro=[tmp_path / "data", home],
                           hide=[runs], home=home)
    assert box.rw == (repo,)
    assert box.ro == ()
    assert any("data" in s for s in box.skipped) and any("home directory" in s for s in box.skipped)
    # extended() applies the same checks
    more = box.extended(ro=[tmp_path / "data"], rw=[repo])
    assert more.rw == (repo,) and more.ro == ()


def test_argv_masks_before_binding_and_binds_parents_first(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    outside = Path("/var/lib")  # an existing dir outside $HOME and /tmp
    secret_file = Path("/etc/hostname")
    home.mkdir()
    (home / "a/b").mkdir(parents=True)
    box = sb.Sandbox(scratch=tmp_path / "s", rw=(home / "a/b",), ro=(home / "a",), hide=(outside, secret_file, home / "x"),
                     home=home)
    argv = box.argv(chdir=home / "a/b", env={"TMPDIR": "/x"})
    s = " ".join(argv)
    assert f"--tmpfs {home}" in s and f"--tmpfs {outside}" in s
    assert f"--ro-bind /dev/null {secret_file}" in s
    assert f"--tmpfs {home / 'x'}" not in s  # already masked by the $HOME tmpfs
    assert s.index(f"--tmpfs {outside}") < s.index(f"--ro-bind {home / 'a'}") < s.index(f"--bind {home / 'a/b'}")
    assert argv[-5:] == ["--chdir", str(home / "a/b"), "--setenv", "TMPDIR", "/x"]
    assert "--die-with-parent" in argv and "--unshare-pid" in argv and "--" not in argv


def _bwrap_or_skip() -> str:
    try:
        return sb.check_available()
    except sb.SandboxError as e:
        pytest.skip(str(e))


def test_real_bwrap_hides_everything_not_bound(tmp_path: Path):
    bwrap = _bwrap_or_skip()
    home = tmp_path / "home"
    (home / ".evalfw/runs/r1/inputs").mkdir(parents=True)
    (home / ".evalfw/runs/r1/inputs/rubric.json").write_text("{}")
    repo = home / "wt/repo"
    repo.mkdir(parents=True)
    (repo / "a.txt").write_text("hi\n")
    tools = home / "tool"
    tools.mkdir()
    (tools / "t.txt").write_text("tool\n")
    box = sb.Sandbox.build(scratch=home / "wt/sandbox", rw=[repo], ro=[tools], hide=[home / ".evalfw/runs"],
                           home=home, bwrap=bwrap)
    script = (
        f"cat {repo}/a.txt; cat {tools}/t.txt; echo new > {repo}/b.txt; "
        f"(echo x > {tools}/w.txt) 2>/dev/null || echo ro-ok; "
        f"ls {home}/.evalfw 2>/dev/null || echo hidden-ok; ls -A {home}; echo $TMPDIR"
    )
    cp = subprocess.run([*box.argv(chdir=repo, env={"TMPDIR": str(box.tmpdir)}), "--", "sh", "-c", script],
                        capture_output=True, text=True, timeout=60)
    assert cp.returncode == 0, cp.stderr
    lines = cp.stdout.split()
    assert lines[:4] == ["hi", "tool", "ro-ok", "hidden-ok"]
    assert ".evalfw" not in lines
    assert lines[-1] == str(box.tmpdir)
    assert (repo / "b.txt").read_text() == "new\n"  # writes reach the host
    assert not (tools / "w.txt").exists()

    wrapper = box.write_wrapper("probe", ["sh", "-c", 'echo "$0:$1"', "probe"], chdir=repo)
    cp = subprocess.run([str(wrapper), "arg one"], capture_output=True, text=True, timeout=60)
    assert cp.stdout.strip() == "probe:arg one", cp.stderr


def test_env_allowlist_rules():
    keep = sb.check_env_names([*sb.DEFAULT_ENV, "OPENCODE_*", "OPENCODE_AUTH_FILE", "CURSOR_SDK_*"])
    assert sb.env_allowed("PATH", keep) and sb.env_allowed("LC_ALL", keep) and sb.env_allowed("OPENCODE_DATA_DIR", keep)
    assert sb.env_allowed("OPENCODE_AUTH_FILE", keep)  # credential-like, but named exactly
    for name in ("GIT_TOKEN", "SSHPASS", "PC_PASSWORD", "OPENCODE_SERVER_PASSWORD", "CURSOR_SDK_TOOL_CALLBACK_TOKEN",
                 "CURSOR_API_KEY", "JIRA_TOKEN", "OAUTH_CLIENT_SECRET", "AWS_SECRET_ACCESS_KEY", "LC_SESSION_x"):
        assert not sb.env_allowed(name, keep), name
    with pytest.raises(sb.SandboxError):
        sb.check_env_names(["OK", "BAD-NAME"])


def test_real_wrapper_filters_the_environment(tmp_path: Path, monkeypatch):
    bwrap = _bwrap_or_skip()
    home = tmp_path / "home"
    repo = home / "wt/repo"
    repo.mkdir(parents=True)
    box = sb.Sandbox.build(scratch=home / "wt/sandbox", rw=[repo], home=home, bwrap=bwrap,
                           env=["OPENCODE_*", "OPENCODE_AUTH_FILE", "MY_EXTRA"])
    planted = {"GIT_TOKEN": "t0k", "SSHPASS": "pw", "OPENCODE_SERVER_PASSWORD": "pw2", "OPENCODE_DATA_DIR": "/d",
               "OPENCODE_AUTH_FILE": "/d/auth.json", "MY_EXTRA": "x y", "LC_ALL": "C", "UNLISTED": "u",
               "SHELLOPTS": "braceexpand"}
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), **planted}
    wrapper = box.write_wrapper("probe", ["env"], chdir=repo)
    assert "t0k" not in wrapper.read_text()  # values never baked into the script or argv
    cp = subprocess.run([str(wrapper)], capture_output=True, text=True, timeout=60, env=env)
    assert cp.returncode == 0, cp.stderr
    seen = dict(line.split("=", 1) for line in cp.stdout.splitlines() if "=" in line)
    assert {k: seen.get(k) for k in ("OPENCODE_DATA_DIR", "OPENCODE_AUTH_FILE", "MY_EXTRA", "LC_ALL", "PATH")} == {
        "OPENCODE_DATA_DIR": "/d", "OPENCODE_AUTH_FILE": "/d/auth.json", "MY_EXTRA": "x y", "LC_ALL": "C",
        "PATH": "/usr/bin:/bin"}
    for name in ("GIT_TOKEN", "SSHPASS", "OPENCODE_SERVER_PASSWORD", "UNLISTED"):
        assert name not in seen, name
    assert not [k for k in seen if k.startswith("__evalfw")]
    # the shell filter and env_allowed agree
    # SHELLOPTS is read-only in bash and survives; it holds shell options, not secrets
    assert {k for k in planted if k in seen} - {"SHELLOPTS"} == {k for k in planted if sb.env_allowed(k, box.env)}


def _repo(tmp_path: Path) -> Path:
    r = tmp_path / "myrepo"
    r.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=r, check=True)
    (r / "f.txt").write_text("x")
    subprocess.run(["git", "add", "-A"], cwd=r, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"], cwd=r, check=True)
    return r


def test_worktree_dest_is_random_and_away_from_runs(tmp_path: Path):
    repo, root = _repo(tmp_path), tmp_path / "wtroot"
    a, b = ws.new_worktree_dest(repo, root), ws.new_worktree_dest(repo, root)
    assert a.name == b.name == "myrepo" and a.parent != b.parent and a.parent.parent == root
    assert oct(a.parent.stat().st_mode & 0o777) == "0o700"
    w = ws.prepare(repo, a, carry_uncommitted=False)
    assert (w.path / ".git").is_dir()  # self-contained: no gitdir file pointing at the source
    ws.cleanup(w)
    ws.remove_worktree_parent(a, root)
    assert not a.parent.exists() and b.parent.exists()
    ws.remove_worktree_parent(tmp_path / "elsewhere/x/repo", root)  # not ours: ignored


def _g(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def test_clone_holds_only_head_history(tmp_path: Path):
    repo = _repo(tmp_path)
    for i in range(3):
        (repo / "f.txt").write_text(f"v{i}")
        _g(repo, "commit", "-qam", f"c{i}")
    head = _g(repo, "rev-parse", "HEAD")
    # a "solution" on another branch, in a tag and in a stash, plus an uncommitted edit
    _g(repo, "checkout", "-qb", "fix")
    (repo / "answer.txt").write_text("SECRET")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "the fix")
    fix = _g(repo, "rev-parse", "HEAD")
    _g(repo, "tag", "v-fix")
    _g(repo, "checkout", "-q", head)
    (repo / "f.txt").write_text("stashed")
    _g(repo, "stash", "-q")
    stash = _g(repo, "rev-parse", "stash@{0}")
    (repo / "f.txt").write_text("local edit")
    refs_before = _g(repo, "for-each-ref")

    w = ws.prepare(repo, tmp_path / "clone" / "myrepo", history_depth=2)
    try:
        assert (w.path / "f.txt").read_text() == "local edit"  # carried
        assert _g(w.path, "rev-parse", "HEAD~1") == head  # baseline on top of the source HEAD
        assert _g(w.path, "rev-list", "--count", head) == "2"  # depth limit
        assert _g(w.path, "for-each-ref") == ""  # no branches, tags, stash or remotes
        assert _g(w.path, "remote") == ""
        for sha in (fix, stash):
            assert subprocess.run(["git", "cat-file", "-e", sha], cwd=w.path).returncode != 0
        objects = _g(w.path, "cat-file", "--batch-all-objects", "--batch-check")
        assert "SECRET" not in _g(w.path, "log", "--all", "-p") and len(objects.splitlines()) < 20
        assert w.to_dict()["history_depth"] == 2
    finally:
        ws.cleanup(w)
    assert not w.path.exists()
    assert _g(repo, "for-each-ref") == refs_before  # source untouched
    assert _g(repo, "worktree", "list").count("\n") == 0

    full = ws.prepare(repo, tmp_path / "full" / "myrepo", carry_uncommitted=False, history_depth=None)
    assert _g(full.path, "rev-list", "--count", head) == "4"
    ws.cleanup(full)
