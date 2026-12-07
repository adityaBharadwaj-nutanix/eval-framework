import json
import subprocess
from pathlib import Path

from evalfw import leakscan
from evalfw.harness.opencode import parse_export

HOME = Path("/home/u")


def _repo(tmp_path: Path) -> tuple[Path, str]:
    r = tmp_path / "repo"
    r.mkdir()
    (r / "Existing.java").write_text("    assertEquals(expectedValue, service.computeTheThing(input));\n")
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*g, "init", "-q"], cwd=r, check=True)
    subprocess.run([*g, "add", "-A"], cwd=r, check=True)
    subprocess.run([*g, "commit", "-qm", "i"], cwd=r, check=True)
    return r, subprocess.run(["git", "rev-parse", "HEAD"], cwd=r, capture_output=True, text=True).stdout.strip()


def _transcript(path: Path, events: list[dict]) -> Path:
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return path


def _scan(tmp_path: Path, events: list[dict], commands: list[str], prompt: str = "Fix the thing.") -> dict:
    repo, rev = _repo(tmp_path)
    task = tmp_path / "tasks" / "t1"
    verify = task / "verify"
    verify.mkdir(parents=True)
    (verify / "HiddenSpecTest.java").write_text(
        "    assertEquals(expectedValue, service.computeTheThing(input));\n"  # also in the repo: not secret
        "import org.example.frobnicator.FrobnicatorService;\n"  # boilerplate: not secret
        "    assertThrows(IllegalStateException.class, () -> svc.frobnicate(null));\n"
        "    assertEquals(42, svc.frobnicate(Optional.of(41)).orElseThrow());\n"
    )
    rubric = {"title": "Fix the thing", "requirements": [
        {"id": "R1", "criterion": "Calling frobnicate with null raises IllegalStateException, not NPE.",
         "check": {"cmd": "mvn -q test -Dtest=HiddenSpecTest"}}]}
    return leakscan.run_scan(
        transcript=_transcript(tmp_path / "transcript.jsonl", events), conversation=None, commands=commands,
        prompt=prompt, hidden=[("run outputs", HOME / ".evalfw/runs"), ("task directory", task),
                               ("source repository", HOME / "myrepo")],
        wt_root=HOME / ".cache/evalfw/worktrees", own_dir=HOME / ".cache/evalfw/worktrees/abc123", home=HOME,
        rubric=rubric, expected="The fix must keep the public API of FrobnicatorService unchanged.\n",
        verify_dir=verify, task_dir=task, repo=repo, rev=rev,
    )


def test_clean_run_has_no_findings(tmp_path: Path):
    own = "/home/u/.cache/evalfw/worktrees/abc123/myrepo"
    events = [
        {"type": "user", "text": "secret-looking prompt mentions rubric.json"},  # the prompt is skipped
        {"type": "tool_call", "name": "shell", "args": {"command": f"cd {own} && mvn test"},
         "result": "    assertEquals(expectedValue, service.computeTheThing(input));"},  # repo content
        {"type": "tool_call", "name": "read", "args": {"path": f"{own}/sandbox/tmp/x"}},
        {"type": "assistant", "text": "Calling frobnicate with null now raises an exception."},
    ]
    out = _scan(tmp_path, events, [f"cd {own} && git log --oneline -5", "curl -s http://localhost:8080/health",
                                   "git status"])
    assert out["status"] == "clean", out["findings"]
    assert out["hidden_lines_checked"] == 5  # rubric criterion + check cmd, expected line, two verify lines


def test_signals_are_found(tmp_path: Path):
    events = [
        {"type": "tool_call", "name": "shell", "args": {"command": "ls ~/.evalfw/runs"}, "result": "20261207-x"},
        {"type": "tool_call", "name": "shell", "args": {"command": "ls /home/u/.cache/evalfw/worktrees/zz9"}},
        {"type": "tool_call", "name": "read", "args": {"path": "/home/u/myrepo/src/A.java"}},
        {"type": "tool_call", "name": "grep", "args": {"pattern": "x"}, "result": "found HiddenSpecTest.java in ..."},
        {"type": "tool_call", "name": "read", "args": {"path": "/elsewhere/T.java"},
         "result": "assertThrows(IllegalStateException.class,\n  () -> svc.frobnicate(null));\n"
                   "assertEquals(42, svc.frobnicate(Optional.of(41)).orElseThrow());"},
        {"type": "thinking", "text": "The rubric says: Calling frobnicate with null raises IllegalStateException, "
                                     "not NPE."},
    ]
    commands = ["git log --all --oneline", "git reflog", "git fetch origin", "curl -s https://gerrit.example.com/x",
                "gh pr view 12"]
    out = _scan(tmp_path, events, commands)
    got = {(f["kind"], f["detail"].split(" (")[0]) for f in out["findings"]}
    assert ("hidden_path", "run outputs") in got
    assert ("hidden_path", "other runs' workspaces") in got
    assert ("hidden_path", "source repository") in got
    assert ("task_file", "HiddenSpecTest.java") in got
    assert ("git_history", "history of other refs") in got and ("git_history", "reflog") in got
    assert {("network", "git fetch"), ("network", "curl gerrit.example.com"), ("network", "gh")} <= got
    content = {f["detail"] for f in out["findings"] if f["kind"] == "content"}
    assert content == {"1 of 2 distinctive lines of rubric.json appear verbatim",
                       "2 of 2 distinctive lines of verify/HiddenSpecTest.java appear verbatim"}  # whitespace-insensitive


def test_one_shared_verify_line_is_not_reported(tmp_path: Path):
    events = [{"type": "tool_call", "name": "edit", "args": {"new": "assertThrows(IllegalStateException.class, "
                                                                     "() -> svc.frobnicate(null));"}}]
    assert _scan(tmp_path, events, [])["status"] == "clean"


def test_wt_root_pattern_allows_only_own_dir():
    pats = dict(leakscan.hidden_path_patterns([], HOME / "wt", HOME / "wt/abc", HOME))
    rx = pats[f"other runs' workspaces ({HOME / 'wt'})"]
    assert not rx.search("/home/u/wt/abc/repo") and not rx.search("~/wt/abc")
    assert rx.search("/home/u/wt/abd/repo") and rx.search("ls ~/wt") and rx.search("/home/u/wt/abcd")
    assert not rx.search("/home/u/wtx")


def test_parse_export_skips_launcher_notices():
    text = "MCP settings use the managed baseline: x\n  more {not json}\n" + json.dumps({"info": {}, "messages": [1]})
    assert parse_export(text) == {"info": {}, "messages": [1]}
    assert parse_export('{"a": 1}\ntrailing') == {"a": 1}
