"""A run killed with SIGTERM/SIGHUP still writes its report, like Ctrl-C."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# Runs in a child process: the replay executor, and a judge that hangs in the last trial until signalled.
SCRIPT = r'''
import json, sys, time
from pathlib import Path
from evalfw import runner
from evalfw.harness import get_harness as real_get_harness
from evalfw.harness.base import FINISHED, Harness, ModelSpec, SANDBOX_NOT_NEEDED, Session, TurnResult

tmp, trials = Path(sys.argv[1]), int(sys.argv[2])
VERDICT = {"user_criteria": [], "judge_criteria": [{"id": "J1", "criterion": "c", "weight": 1, "status": "met",
           "score": 100}], "summary": "s", "confidence": "high"}

class HangingSession(Session):
    def __init__(self, harness):
        self.harness = harness
    def send(self, prompt, timeout_s):
        self.harness.calls += 1
        if self.harness.calls == trials:
            (tmp / "hanging").write_text("")
            time.sleep(120)
        return TurnResult(status=FINISHED, final_text="```json\n" + json.dumps(VERDICT) + "\n```")
    def close(self):
        pass

class Judge(Harness):
    name, sandbox_support, calls = "cursor", SANDBOX_NOT_NEEDED, 0
    def open_session(self, cfg):
        return HangingSession(self)

judge = Judge()
runner.get_harness = lambda name: judge if name == "cursor" else real_get_harness(name)
(tmp / "prompt.md").write_text("# Say hello\n\nPrint hello.\n")
cfg = runner.EvalConfig(
    prompt_path=tmp / "prompt.md", expected_path=None, harness="replay", model=ModelSpec.parse("noop", []),
    judge_model=ModelSpec.parse("judge", []), workspace=tmp / "repo", out_root=tmp / "runs", user_weight=0.7,
    pass_threshold=None, timeout_s=60, judge_timeout_s=60, validate_models=False, trials=trials,
)
runner.install_signal_handlers()
code, md = runner.run_eval(cfg)
print(json.dumps({"code": code, "report": str(md)}))
'''


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


def _run_and_signal(tmp_path: Path, trials: int, signum: int) -> tuple[int, dict]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("one\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "EVALFW_WORKTREE_ROOT": str(tmp_path / "wt")}
    proc = subprocess.Popen([sys.executable, "-c", SCRIPT, str(tmp_path), str(trials)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 60
        while not (tmp_path / "hanging").exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                raise AssertionError(f"the run never reached the judge:\n{proc.communicate()[1]}")
            time.sleep(0.1)
        proc.send_signal(signum)
        out, err = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, err  # the script itself exits normally after run_eval returns
    result = json.loads(out.strip().splitlines()[-1])
    report = json.loads((Path(result["report"]).parent / "report.json").read_text())
    assert not any((tmp_path / "wt").glob("*/*")), "the run's clone was not removed"
    return result["code"], report


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_signal_writes_a_partial_report(tmp_path, signum):
    code, report = _run_and_signal(tmp_path, trials=1, signum=signum)
    assert code == 130
    assert (report["status"], report["error"]) == ("interrupted", f"terminated by {signal.Signals(signum).name}")
    assert report["executor"]["status"] == "finished"  # evidence gathered before the kill is kept


def test_sigterm_in_a_multi_trial_run_writes_the_aggregate(tmp_path):
    code, report = _run_and_signal(tmp_path, trials=2, signum=signal.SIGTERM)
    assert code == 130 and report["kind"] == "trials"
    assert (report["status"], report["error"]) == ("interrupted", "terminated by SIGTERM")
    assert [t["status"] for t in report["trials"]] == ["completed", "interrupted"]
    assert report["aggregate"]["trials_scored"] == 1 and report["synthesis"] is None
    assert "Run stopped early** (terminated by SIGTERM) after 2 of 2 trials" in (
        Path(report["artifacts"]["run directory"]) / "report.md").read_text()
