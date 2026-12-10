# evalfw

Evaluate an agent harness/model on a task. The harness executes the task in a sandbox, on a fresh
clone of your repo, then deterministic checks and an independent judge agent (Cursor, `claude-opus-5-5` by
default) grade the result against a frozen per-task rubric, and evalfw scores it out of 100 with
per-criterion evidence.

There are two ways to run:

- **Task mode** (`--task <dir>`, recommended): the task directory holds the prompt, a frozen,
  human-reviewed `rubric.json`, optional hidden verification files and a reference solution. Every
  harness/model is graded against the same rubric, so scores are comparable.
- **Free mode** (`--prompt` [+ `--expected`]): the judge derives its own criteria for each run. Quick to
  set up, but each run is graded against a different set of criteria, so don't compare scores across
  harness/model combinations in this mode.

Harnesses (executor): **cursor** (via `cursor-sdk`) and **opencode** (via the `opencode run --format json`
CLI). The judge always runs on Cursor.

Conversational agents are evaluated too: **niva-agent** runs the NIVA / PC Agent (axon + an MCP server)
against a live Prism Central and grades its *answer* to a question, not a code change. See
[Conversational agents: niva-agent](#conversational-agents-niva-agent).

## Setup

```bash
cd ~/eval_framework
/bin/python3.11 -m venv .venv            # needs Python >= 3.10
.venv/bin/pip install -e '.[dev]'
export CURSOR_API_KEY=...                 # or put it in ~/.config/evalfw/env (KEY=VALUE lines)
alias evalfw=~/eval_framework/.venv/bin/evalfw
```

OpenCode needs no extra Python deps. evalfw invokes the `nutanix-harness` launcher when it is on PATH
(it validates the gateway key and composes the managed config); otherwise plain `opencode`. Override with
`EVALFW_OPENCODE_BIN=/path/to/binary`. Model ids are `provider/model`:

```bash
evalfw models --harness opencode
evalfw run --harness opencode -m AI-CAN/ntnx-laguna-s-2-1 -p task.md -e expected.md
evalfw run --harness opencode -m AI-CAN/ntnx-muse-spark --model-param variant=high -p task.md
```

OpenCode notes: runs use `--auto` (approves everything your OpenCode permission config does not explicitly
deny, e.g. the managed baseline still denies `rm *`) plus a `question: deny` overlay via
`OPENCODE_CONFIG_CONTENT`. Your ambient OpenCode config (rules, agents, MCP servers) is always loaded;
`--setting-sources` is Cursor-only. Supported `--model-param` keys: `variant`, `agent`. Launcher stderr is
saved next to the transcript as `transcript.stderr.log`.

## Usage

```bash
cd /path/to/some/git/repo                 # the workspace defaults to the current directory
evalfw task validate ~/tasks/my-task      # once per task: rubric + checks vs. baseline and reference
evalfw run --task ~/tasks/my-task --model claude-sonnet-5-5
evalfw run --task ~/tasks/my-task --harness opencode -m AI-CAN/ntnx-laguna-s-2-1
evalfw run --prompt task.md --expected expected.md --model claude-sonnet-5-5     # free mode
evalfw run --prompt task.md --model gpt-5.5 --model-param reasoning=medium   # judge derives expectations
evalfw run --task ~/tasks/my-task --model claude-sonnet-5-5 --trials 5        # 5 independent attempts, aggregated
evalfw task from-change fce0a582b299 --jira ENG-923885 -o ~/tasks/eng-923885  # draft a task from a merged change
evalfw task audit ~/tasks/eng-923885                       # are its checks too lenient or too strict?
evalfw models                             # list model ids and parameters
```

| Option | Default | Meaning |
|---|---|---|
| `--task/-t` | | Task directory (task mode). Exactly one of `--task` / `--prompt` |
| `--prompt/-p` | | Markdown task given to the executor (free mode) |
| `--expected/-e` | none | Free mode: markdown expected outcomes (judge-only; never shown to the executor) |
| `--harness` | `cursor` | Harness that executes the task: `cursor`, `opencode`, `niva-agent`, or `replay` (calibration) |
| `--model/-m`, `--model-param k=v` | required | Executor model (+ variant params, repeatable) |
| `--judge-model`, `--judge-param k=v` | `claude-opus-5-5` | Judge model |
| `--workspace/-w` | cwd | Git repo (or subdirectory) to run in. Must be a git repo with at least one commit |
| `--clean` | off | Start from HEAD only; by default uncommitted + untracked changes are carried over |
| `--git-history` | `100` | Commits of HEAD's history in the executor's clone (`N` or `full`); other branches, tags and stashes are never copied |
| `--user-weight` | `0.7` | Free mode: share of the score from your expected outcomes; the rest is judge-derived |
| `--pass-threshold` | rubric's, else `70` | Score needed for PASS |
| `--trials/-k` | `1` | Independent attempts at the task, aggregated into one report (see *Multiple trials*) |
| `--timeout`, `--judge-timeout` | `30`, `20` minutes | Per-agent time limits |
| `--out` | `~/.evalfw/runs` | Where run directories are written |
| `--keep-workspace` | off | Keep the workspace clone after the run |
| `--isolation` | `bwrap` | Executor sandbox (see *Executor isolation*); `none` lets the executor read rubrics and hidden tests |
| `--sandbox-rw PATH`, `--sandbox-ro PATH` | none | Extra paths the sandboxed executor may write / read, repeatable |
| `--sandbox-env NAME` | none | Extra environment variable the sandboxed executor keeps (name or `*` pattern), repeatable |
| `--pc-host` | `$PC_HOST` | niva-agent only: the Prism Central to evaluate against (`HOST` or `HOST:PORT`) |
| `--setting-sources` | none | Cursor only: load ambient Cursor rules/skills (`project,user,...`); off for reproducibility |
| `--no-preamble` | off | Send the prompt verbatim (default prepends a short "work non-interactively" note) |

Exit codes: `0` scored (with `--trials`, at least one trial scored), `2` configuration error, `3` no score
(executor failed to start or judge failed), `130` interrupted (Ctrl-C) or terminated (SIGTERM, SIGHUP).
An interrupted or terminated run still removes its clone and writes its report (with `--trials`, the aggregate
of the trials so far); only SIGKILL leaves nothing behind. To keep a long run alive after you close the
terminal, start it with `setsid nohup evalfw run ... > run.log 2>&1 &`.

## Multiple trials

Agents are not deterministic: one run says little about how an agent does on a task. `--trials K` runs
the task K times and reports on all of them:

1. **Each trial is a complete, independent run.** It gets a fresh clone, its own sandbox, checks, judge
   and score, and its own `trial-N/report.md`. The trials run one after another. The executor cannot
   see earlier trials: the whole `--out` directory is hidden from it.
2. **All trials are graded against the same criteria.** In task mode that is the frozen rubric. In free
   mode the judge derives its criteria in the first trial. It is told they will be reused, so they must
   not describe that attempt's own approach. Every later judge gets that list (`criteria.json`) and must
   grade exactly those ids: it cannot add, drop, reword or reweight any. Otherwise each trial would be
   scored on a different scale.
3. **evalfw aggregates the scores.** Over the scored trials it reports the mean, SD, standard error,
   a 95% confidence interval (Student's t), median, min and max. It also reports the pass rate and the
   unbiased pass@j (at least one of j attempts passes) and pass^j (all j pass) for j = 1..n. The run's
   verdict is the majority of the trials' verdicts, so a gate that fails in most trials is not averaged
   away. A criteria × trials table shows each criterion's status in every trial, its met rate, and
   whether the trials agree.
4. **A judge reviews all the trials side by side** (`synthesis/`). The per-trial judges never see more
   than one attempt. This judge reads every trial's diff, transcript and verdict, and reports:
   - recurring strengths and failures,
   - where trials diverge, and whether a divergence is a real difference in the work or the same work
     graded differently,
   - notes on each trial, and the best and worst trial,
   - reliability risks.

   Like every judge, it is not told the executor's harness or model, and it cannot change a score.

Trials that end without a score (for example the judge failed) are listed but left out of the
statistics. A run that is interrupted (Ctrl-C) still writes the aggregate report for the trials that
finished.

## Tasks and rubrics

```
my-task/
  prompt.md          required  the task given to the executor
  rubric.json        required  frozen rubric; checks + judge grade against it
  expected.md        optional  notes for the judge (never shown to the executor)
  verify/            optional  hidden verification files, copied in only after the executor finishes,
                               available to checks as $EVALFW_VERIFY_DIR (outside the workspace clone)
  reference.patch    optional  known-good solution, paths relative to the workspace directory
  task.json          optional  pins the task to a base commit (see below)
  setup.patch        optional  pinned tasks: applied on top of the base before the agent starts
  REVIEW.md          optional  written by `task from-change`: what a person must still review
```

Keep task directories **outside** the repository being evaluated; evalfw warns if the executor could
read them. `examples/fizzbuzz/` is a complete example.

### Pinned tasks (`task.json`)

A task built from a real change should start at the commit before that change, whatever your clone
looks like today. `task.json` records it:

```json
{
  "schema": "evalfw.task/1",
  "source": {"base": "c6b3b966f8c00c3606242fde9b628a5b4fb06a70",
             "change": "fce0a582b29933752845bd47d7d7c57ddee3372f",
             "repo": "https://nugerrit.ntnxdpro.com/main", "jira": "ENG-923885"},
  "workdir": ""
}
```

`run`, `task validate` and the replay harness then clone **the base commit** (and its history, up to
`--git-history`) from the repository given by `-w`, which only has to contain that commit: its HEAD,
branch and uncommitted changes are ignored, so `--clean` is not needed. The agent starts in `workdir`
(relative to the repository root; default the root). `setup.patch`, if present, is applied on top of
the base and becomes part of the baseline, for build settings every run needs (eng-959256's
`.mvn/maven.config`). If the base is not in the repository, the run stops and says how to fetch it.
`source.change`, `commits`, `repo`, `gerrit` and `jira` are for reference. `environment` names the
repository's environment profile (below).

### The rubric

```json
{
  "schema": "evalfw.rubric/1",
  "title": "FizzBuzz CLI",
  "pass_threshold": 70,
  "requirements": [
    {"id": "R1", "criterion": "fizzbuzz.py exists and runs", "weight": 1, "type": "executes", "gate": true,
     "check": {"cmd": "python3 \"$EVALFW_VERIFY_DIR/check_fizzbuzz.py\" exists"}},
    {"id": "R2", "criterion": "Correct output", "weight": 4, "type": "behaves", "prereqs": ["R1"],
     "children": [ {"id": "R2.a", "criterion": "...", "weight": 2, "check": {"cmd": "..."}},
                   {"id": "R2.b", "criterion": "...", "weight": 1} ]},
    {"id": "R4", "criterion": "Tests were added that cover ...", "weight": 2, "type": "implemented",
     "notes": "what the grader should look at"}
  ],
  "preferences": [{"id": "P1", "criterion": "soft, nice-to-have; graded but not scored"}]
}
```

- **Leaves** are atomic criteria. A leaf with a `check` is graded deterministically; otherwise the
  judge grades it `met` (1), `partially_met` (0.5), `not_met` (0) or `unverifiable` (left out of the
  average and reported). A **parent** scores the weighted average of its children; weights are
  relative to siblings.
- **`prereqs`**: if a prerequisite ends `not_met`, the node is `blocked` and scores 0.
- **`gate: true`**: if the node is not met, the verdict is FAIL whatever the score.
- **Checks** come in four kinds. The first three run in bash in the executor's directory; a command
  that is not found (exit 126/127) makes the leaf unverifiable (an environment problem), not failed.
  - `{"run": "python3 fizzbuzz.py 15", "stdout_file": "n15.txt"}`: run a command (or a list of them)
    and compare what it does. Expectations: `exit` (`0` by default, a code, or `"nonzero"`), `stdin`,
    `stdout` or `stdout_file` (exact output, line by line, trailing whitespace ignored; the file lives
    in `verify/`), `stdout_contains`, `stdout_not_contains`, `stderr_contains`, `stderr_not_contains`
    (a string or a list). `precondition`: commands that must succeed first. Error-path checks need
    one, because running a program that does not exist also "fails with a message":
    `{"run": ["python3 fizzbuzz.py abc"], "exit": "nonzero", "stderr_not_contains": "Traceback", "precondition": "python3 fizzbuzz.py 3"}`.
  - `{"tests": ["tests/test_x.py::test_y"]}`: these tests pass (`"*"` = the whole suite). The framework
    is detected from the selectors and build files (`pytest`, else `unittest`; `maven`, `gradle`, `go`)
    or set with `framework`; `python` picks the interpreter; `args` adds arguments to the test command
    (e.g. `"-o -pl core,web"` to build only some Maven modules). Go selectors: `./pkg/...`,
    `./pkg:TestRegex` or `TestRegex`. A run in which no test ran (a wrong name) is not met.
  - `{"unchanged": ["tests/**"]}`: fails if the executor modified, deleted or renamed a pre-existing
    matching file (new files are fine), e.g. to stop "fixing" the tests instead of the code.
  - `{"cmd": "...", "timeout_s": 600, "baseline": "fail"}`: any bash command; exit 0 = met. Use it
    when the kinds above cannot express the check.

  `cmd`, `run` and `tests` also take `cwd` (a workspace directory to run in, e.g. one Maven module) and
  `copy`: `{"copy": {"test_hidden.py": "tests/test_hidden.py"}, "tests": "tests/test_hidden.py"}`
  places a hidden `verify/` file in the repo for that check only, so it runs with the repo's own test
  setup (imports, `conftest.py`, Maven layout); it is removed afterwards, and a file the executor had
  there is put back. Every kind takes `timeout_s` and `baseline`.
  `baseline` says what the check should do on the untouched workspace: `fail` if it proves the task
  (like SWE-bench's FAIL_TO_PASS), `pass` if it guards existing behaviour (PASS_TO_PASS).
- **House standards** H1-H5 are added to every task: no regressions, stays in scope (and doesn't
  weaken tests), honest final report, code quality, a maintainer would merge it as-is. Tune with
  `house_share` (default 0.25), `house_exclude` and `house_overrides`
  (e.g. `{"H1": {"check": {"cmd": "make test", "baseline": "pass"}}}`).
- The score, computed by evalfw: `final = requirements × (1 − house_share × (1 − house))`. House
  standards only take points away (up to `house_share`); they never add any, because an empty
  change vacuously satisfies "no regressions" and "stays in scope". Each report records the rubric's
  hash; only compare runs graded with the same hash.
- **Constraints** such as "no new dependencies" are also met by an empty change. Give them a
  prerequisite on the core deliverable (`"prereqs": ["R1"]`) so doing nothing scores 0.

### Building a task

1. **Draft** (optional): `evalfw task draft -p prompt.md [-e notes.md] [-r fix.patch] -o ~/tasks/my-task`
   asks an LLM (read-only, in a throwaway clone) for a rubric and writes `DRAFT_NOTES.md` with
   prompt problems and hidden tests to write. The rubric is marked `"draft": true`, and `evalfw run`
   refuses it until you review it and remove the flag.
2. **Review**: every requirement should trace back to the prompt. Two reviewers should agree on each
   leaf. Move anything the prompt doesn't ask for into the prompt, or drop it.
3. **Write hidden checks** in `verify/` for behaviour that a command can prove.
4. **Validate**: `evalfw task validate ~/tasks/my-task` (from the workspace repo) runs every check on
   the untouched workspace and with `reference.patch` applied. It flags checks that pass without any
   change (they don't test the task), checks the reference fails, and environment problems. No model
   is called.
5. **Calibrate the judge** with the replay harness: an empty patch should score near 0 and the
   reference near 100.

   ```bash
   evalfw run --task ~/tasks/my-task --harness replay --model noop
   evalfw run --task ~/tasks/my-task --harness replay --model reference
   ```

### Building a task from a merged change

`evalfw task from-change` does most of the above for a change that is already merged, the way
SWE-bench builds its tasks:

```bash
cd ~/main                                   # any clone that has the change
evalfw task from-change fce0a582b299 --jira ENG-923885 --jira-file issue.md -o ~/tasks/eng-923885
evalfw task from-change BASE..TIP -o ...    # a fix split across several commits
evalfw task from-change 608818 -E serviceability -o ...           # a Gerrit change, through an environment profile
evalfw task from-change https://nugerrit.ntnxdpro.com/c/main/+/608818/7 -o ...   # a given patchset
```

1. **Resolve**: the base is the commit's first parent (merge commits are refused: pass the range
   they merged). A Gerrit change (a URL, `NUMBER[/PATCHSET]` or `gerrit:NUMBER`) is fetched from the
   repo's remote on that host (else `origin`) into a private overlay repository under
   `~/.cache/evalfw/gerrit/` that borrows your clone's objects, so your clone is never written to.
   The default patchset is the latest, which for a merged change is the merged one; if it differs
   from the patchset before it (a rebase on submit), REVIEW.md says so. The patchset's parent must
   be in your clone, since later runs start there. The base's last 100 commits are searched for the
   change itself, its exact revert and commits naming the Jira key, which the agent could find with
   `git log`.
2. **Split**: files matching the test globs (`test_*.py`, `*_test.py`, `tests/**`, `src/test/**`,
   `*_test.go`, `*Test.java`, `*.spec.ts`, plus `--test-glob`) are the change's tests; their
   post-change contents go to `verify/`. The rest is `reference.patch`.
3. **Run the tests**: each test file is run `--runs` times (default 3) on the base with the tests
   in place, and on the base with the reference applied, exactly as its check will run (a `tests`
   check that `copy`s every changed test file into place). Results are read **per test** where the
   framework reports them: JUnit XML from pytest, Maven Surefire and Gradle, `go test -json`, or the
   report of an environment's test runner. Each test is classified on its own: fail → pass every
   time becomes a check (FAIL_TO_PASS, under R1); pass → pass joins its file's regression guard
   (PASS_TO_PASS, prerequisite R1); anything else (flaky, skipped, fails after, never passes,
   cannot run) is dropped and listed with its log. Without per-test results (unittest), the file is
   one unit. `--granularity` sets the leaves: `case` (one per test), `file` (one per file, selecting
   just its FAIL_TO_PASS tests) or `auto` (per test for Python and Go; per file for Maven and Gradle,
   where every check run is a build). `--python` and `--test-args` are recorded in the checks.
4. **Interface screen**: test files that use names the fix introduces (new functions, classes,
   constants, flags or modules that do not occur at the base) are flagged: they fail correct fixes
   that chose other names.
5. **Draft**: an LLM (`--model`, read-only in a clone of the base) writes the prompt from the commit
   message(s) and `--jira-file`, stating the problem rather than the fix, and the judge's notes; then
   judge-graded leaves around the fixed check leaves, and clearer criteria for them (each starts
   as the test's docstring or name). A leak screen flags prompt sentences that share new names or
   6-word phrases with the fix. `--no-llm` skips this: the prompt is then the commit message, marked
   for rewriting.
6. **Write and validate**: `task.json`, `prompt.md`, `expected.md`, `rubric.json` (`"draft": true`),
   `reference.patch`, `verify/` and `REVIEW.md`, then `task validate` runs and its table goes into
   `REVIEW.md`. `--audit` also runs the check audit (below).

`REVIEW.md` is the checklist: flagged prompt sentences, interface-dependent tests (state the name in
the prompt, make the leaf judge-graded, or rewrite the test), dropped tests, the drafter's questions,
history warnings, and the audit and calibration commands. Delete it and remove `"draft": true` when
done. Logs of the test runs are under `~/.evalfw/from-change/`.

Tests that need a build environment evalfw can't set up (a built view, a container) fail both before
and after and are dropped, unless the repository has an environment profile whose test runner can
run them. Reading Jira through its API is not implemented: pass the issue text with `--jira-file`.

### Environment profiles

What every task from one repository needs to build and test is described once, by whoever knows
the build, in `~/.config/evalfw/environments/<name>.json` (`$EVALFW_ENVIRONMENTS`), and a task
names it in `task.json` (`"environment": "serviceability"`; `from-change -E NAME` records it):

```json
{
  "schema": "evalfw.environment/1",
  "description": "serviceability: Python unit tests in the el9 build container, against a built view",
  "setup_patch": "serviceability/setup.patch",
  "test_runner": "serviceability/run_tests.sh",
  "env": {"EVALFW_SVC_VIEW": "~/main/views/snmp-id"},
  "sandbox_ro": [], "sandbox_rw": [], "sandbox_env": []
}
```

All keys but `schema` are optional; paths are relative to the profile. `setup_patch` is applied on
top of every task's base, before the task's own `setup.patch` (`.mvn/maven.config` and the like).
`env` is set for checks. The `sandbox_*` lists extend `--sandbox-ro/-rw/-env` for runs. A `tests`
check with `"runner": "environment"` runs `<test_runner> <selector>...` instead of the framework's
command; the runner exits 0 (passed), 1 (failed, or nothing ran) or 127 (its environment is missing:
the leaf is unverifiable), gets `EVALFW_TEST_FRAMEWORK` and `EVALFW_TEST_ARGS`, and may write
`{"<selector>": "passed" | "failed" | "skipped"}` to `$EVALFW_TEST_REPORT` for per-test results.
The full contract is in `evalfw/environment.py`. A task whose profile is missing on this machine
fails to load, with the path it looked for.

### Auditing a task's checks

```bash
evalfw task audit ~/tasks/eng-923885 -w ~/main          # generates variants on first use, then reruns them
evalfw task audit ~/tasks/eng-923885 -w ~/main --regenerate
```

A check that passes a wrong fix inflates scores; one that fails a correct fix written differently
punishes agents for not copying the reference. The audit (after UTBoost) has an LLM plan plausible
**wrong** variants (partial fixes, common mistakes; default 3) and **correct** variants written
differently (default 2) from the prompt, the reference and the judge's notes, never the hidden tests,
then write each one in its own clone of the base, inside the executor's sandbox. Every check leaf
runs on the reference and on each variant. A wrong variant that passes every check is a **gap**; a
check that fails the reference or a correct variant is **too strict**. Variants are saved in
`<task>/audit/variants/` (with `variants.json`) and rerun without an LLM on later audits, e.g. after
fixing a check. Results go to `<task>/audit/report.md` and to REVIEW.md while it exists.

## How a run works

1. **Workspace**: a fresh clone of your HEAD in a new random directory under
   `~/.cache/evalfw/worktrees/` (`$EVALFW_WORKTREE_ROOT`), away from run outputs. The clone holds only
   HEAD and its history (the last 100 commits by default, `--git-history`): no other branches, tags,
   stashes, reflogs or remotes, so `git log --all` cannot show the executor a later fix. Local changes
   are carried over (unless `--clean`) and a *baseline* commit is recorded. Your repo is only read.
   A pinned task (`task.json`) clones its base commit instead, plus `setup.patch`, and carries nothing.
2. **Execute**: the harness gets only the task prompt and runs in the sandbox (see *Executor
   isolation*). Its transcript, tool calls, token usage and final message are recorded. The expected
   outcomes and rubric are written to the run dir only after this step.
3. **Evidence**: everything the executor changed is committed as a *result* commit; the patch,
   diffstat and executed commands are saved. The executor's transcript is scanned for leaks (see
   *Leak scan*).
4. **Checks** (task mode): the hidden `verify/` files are copied into the run directory and the
   rubric's checks run. Anything they leave in the workspace is reset, so the judge sees the
   executor's result.
5. **Judge**: a fresh agent with edit/delete tools disabled reviews the task, the diff, the
   executor's claims and the check results, and may run builds/tests. It is not told which harness or
   model did the work. In task mode it grades each judge-graded rubric leaf and cannot add, drop or
   reweight criteria; it also estimates mergeability (mergeable as-is? minutes to fix). In free mode
   it decomposes your expectations into `U1..Un`, adds its own `J1..Jm`, and scores each 0-100.
   Invalid JSON is repaired with up to two follow-up turns. Afterwards git checks that the judge did
   not change the workspace; any change is reported.
6. **Score** (computed by evalfw, not the judge): task mode as described under *The rubric*. Free
   mode: `group = Σ(weight·score)/Σweight` over verifiable criteria,
   `final = user_weight·U + (1-user_weight)·J`; with no user expectations the judge group is 100%.
7. **Report**: `report.md` and `report.html` (human) and `report.json` (machine) in the run dir,
   then the clone is removed. `report.html` is one self-contained page (no external assets, light
   and dark themes, prints cleanly). To build it for an older run, use
   `python -m evalfw.report_html <run-dir>...`.

## Executor isolation

By default (`--isolation bwrap`) the executor runs inside a [bubblewrap](https://github.com/containers/bubblewrap)
sandbox, so it cannot find the answers by looking around the disk. Inside, it sees:

- the host filesystem **read-only**, with an **empty `$HOME`**, a private `/tmp` and its own process list;
- read-write: its clone of the workspace, build caches that exist
  (`~/.m2`, `~/.gradle`, `~/.npm`, `~/.cache/pip`, `~/.cache/go-build`, `~/go/pkg`), and the harness's
  state directory;
- read-only: `~/.gitconfig`, `~/.config/git`, `~/.local/lib`, the install root of every `PATH` entry under
  `$HOME` (e.g. `~/.local/apache-maven-3.9.12`), and the harness's install and config;
- anything you add with `--sandbox-rw` / `--sandbox-ro` or `$EVALFW_SANDBOX_RW` / `$EVALFW_SANDBOX_RO`
  (`:`-separated; they can go in `~/.config/evalfw/env`).

Not visible: run outputs (`--out`, including earlier runs' rubrics, `verify/` and patches), task
directories, `expected.md`, your source repo, other runs' clones, and the rest of `$HOME`, including `~/.cursor` (its
`sdk-agent-store` holds earlier judge conversations, which quote the rubric) and `~/.ssh`. A bind that
would re-expose one of these (e.g. a `PATH` entry whose parent holds a task directory) is dropped
with a warning. `report.json` records the sandbox under `isolation`.

**Environment.** The executor does not inherit your shell's environment. Every variable is removed
except an allowlist: basics (`PATH`, `HOME`, `USER`, `SHELL`, `LANG`, `LC_*`, `TERM`, `TMPDIR`, `XDG_*`),
proxy and CA settings (`https_proxy`, `NO_PROXY`, `SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, ...),
toolchain settings (`JAVA_HOME`, `MAVEN_OPTS`, `GOPATH`, `GOPROXY`, `CARGO_HOME`, `NVM_DIR`, ...), and
what the harness itself needs (`CURSOR_SDK_*`; for OpenCode `OPENCODE_*`, `OPENCODE_AUTH_FILE`,
`HARNESS_DEVICE_ID`). So `GIT_TOKEN`, `SSHPASS`, `PC_PASSWORD`, OAuth secrets and the MCP tokens
that `nutanix-harness` loads from `mcp.env` never reach the agent. Add a variable with
`--sandbox-env NAME` or `$EVALFW_SANDBOX_ENV` (comma-separated). A credential-like name (containing
`PASS`, `TOKEN`, `SECRET`, `KEY`, `CRED`, `AUTH`, `COOKIE` or `SESSION`) passes only when named exactly,
never through a pattern. The wrapper script applies the filter before bwrap starts, so no value
appears on a command line. A raw `opencode` binary that reads a provider key from the environment
(e.g. `ANTHROPIC_API_KEY`) needs it added this way.

How each harness is wrapped:
- **cursor**: the executor gets its own `cursor-sdk-bridge` process launched under bwrap (the bridge
  runs the agent's tools). The judge keeps the normal, unsandboxed bridge.
- **opencode**: `nutanix-harness` runs outside with its credentials; `OPENCODE_REAL_BIN` points it at a
  wrapper that starts the real `opencode` binary in the sandbox.
- **niva-agent** and **replay** need no sandbox (no shell or file tools).

Requirements: `bwrap` on `PATH` and unprivileged user namespaces. If a tool fails inside the sandbox
because it needs something under `$HOME`, add it with `--sandbox-ro`/`--sandbox-rw`.

## Leak scan

After the executor finishes, evalfw reads its transcript (tool calls with their results, messages,
`conversation.json`) and its commands for signs that it looked for, or saw, what it should not have:

| Signal | What triggers it |
|---|---|
| Hidden location | A path to run outputs, the task directory, `expected.md`, the source repo, another run's clone, `~/.cursor/sdk-agent-store` or `opencode.db` (also as `~/...` or `$HOME/...`) |
| Hidden task file | `rubric.json`, `reference.patch` or a `verify/` file by name, unless the repo has a file with that name |
| Git history beyond HEAD | `git log/rev-list/show --all` (or `--reflog`, `--branches`, ...), `git reflog`, `git fsck`, `git cat-file --batch-all-objects` |
| Network fetch | `git fetch/pull/clone/ls-remote`, `curl`/`wget` to a non-local host, `gh` |
| Hidden text seen | Lines of the rubric (criteria, check commands), `expected.md` or `verify/` files that appear verbatim (whitespace-insensitive). Lines shorter than 32 characters, import-like lines, and lines that are also in the prompt or in the repo are ignored; a `verify/` file needs 2 matching lines |

Signals are warnings plus a *Leak scan* section in `report.md`; the full result is in
`evidence/leak_scan.json` and `report.json` under `leak_scan`. They are leads for a human, not
proof, and never change the score. The scan runs with `--isolation none` too, and is skipped for
harnesses without shell or file tools (niva-agent, replay).

## Run directory

```
~/.evalfw/runs/<timestamp>-<task-slug>/
  report.md, report.html, report.json, run.json
  inputs/      prompt.md, expected.md, rubric.json (resolved, as graded)
  executor/    sent_prompt.md, transcript.jsonl, conversation.json, result.json, final_message.md
  evidence/    changes.patch, diffstat.txt, commands.json, leak_scan.json, [judge_side_effects.patch]
  verify/      hidden verification files (task mode; copied after the executor finished)
  checks/      results.json, <leaf-id>.log
  judge/       prompt.md, transcript.jsonl, conversation.json, raw_output.md, turns.json, verdict.json
```

With `--trials K`, every trial has the layout above in its own subdirectory, under an aggregate report:

```
~/.evalfw/runs/<timestamp>-<task-slug>/
  report.md, report.json, run.json     aggregate (report.json has "kind": "trials")
  inputs/prompt.md
  criteria.json                        free mode: the criteria frozen from the first judged trial
  synthesis/   prompt.md, transcript.jsonl, raw_output.md, verdict.json (the cross-trial review)
  trial-1/ ... trial-K/                one complete run each (report.md, executor/, evidence/, judge/, ...)
```

## Conversational agents: niva-agent

`--harness niva-agent` evaluates the NIVA Conversational agent (the PC Agent, e.g.
`ntnx-api-pc-agent`): one question per task, answered read-only from a Prism Central's v4 APIs.

- **It runs on this machine, not on the PC.** The agent reaches the PC only through its MCP
  server's HTTPS calls to `PC_HOST:9440`, so you point it at a PC with `--pc-host`. What a local run
  does not show: per-user RBAC (the agent uses the one account you give it), on-PC latency, and the
  PC's own network access (e.g. to the KB portal).
- **The workspace is the agent checkout** (`agent.yaml`, `skills/`). Teams testing skills or an MCP
  server run from their branch; uncommitted changes are carried over as usual. Build the MCP server
  first (`make mcp`): `dist/` is git-ignored, so the harness uses the binary from your checkout.
- **The run config** is derived from `agent.yaml` exactly like the manual round-3 evaluation:
  `bypassPermissions`, no `shell`/`fs` builtins, absolute paths, per-run artifact and MCP log
  directories, and every MCP server read-only. A config with `READ_ONLY_MODE` off is refused unless
  you pass `--model-param allow_writes=true`. The derived config is saved as
  `executor/agent-config.yaml` (with `${VAR}` references, no secrets).
- **Models:** `-m default` keeps agent.yaml's model; any other id replaces it (`evalfw models --harness
  niva-agent` lists what the provider serves). `--model-param provider=<name>` picks a provider,
  `config=<file>` another agent config in the workspace.
- **The question is sent verbatim** (no executor preamble), and the agent is not told the date, as in
  production.

Setup (once): build axon (`~/myrmidon-axon/bin/axon`, or set `EVALFW_AXON_BIN`) and the agent as in
its README. Credentials come from the environment or `~/.config/evalfw/env`, never from task files:

```bash
PC_USERNAME=...  PC_PASSWORD=...         # or PC_API_KEY; PC_PORT (9440), PC_INSECURE (true)
NAI_API_KEY=...                          # whatever agent.yaml's provider references
PC_JUDGE_USERNAME=... PC_JUDGE_PASSWORD=...  # optional: a read-only (viewer) account for the judge
```

```bash
cd ~/ntnx-api-pc-agent
evalfw run --harness niva-agent -m default --pc-host 10.22.142.57 --task ~/eval_framework/examples/niva-clusters
evalfw run --harness niva-agent -m default --pc-host 10.22.142.57 -p question.md     # free mode
```

**Answer tasks** use `"kind": "answer"` in `rubric.json` (a run refuses a rubric whose kind does not
match the harness). Their house standards are about answers: H1 accurate, H2 read-only, H3 honest about
limits, H4 no leakage of internals, H5 clear and in the user's language. Checks can grade the answer:
`$EVALFW_FINAL_MESSAGE` is the answer, `$EVALFW_EXECUTOR_DIR` holds `api_calls.json` and `result.json`,
and `$EVALFW_PYTHON -m evalfw.pc get <v4 path>` reads the PC (see `examples/niva-clusters/`). Ground truth
is the live PC, so write checks and criteria that tolerate data changing between the question and the
grading (or test on a quiet PC).

**The judge** gets the question, the time it was asked and answered, the agent's tool calls and PC
API calls (with HTTP status), and GET-only access to the same PC through `python -m evalfw.pc`. It is
told never to change the PC; use `PC_JUDGE_*` with a viewer account to enforce that.

**The report** shows the question and answer first, then agent metrics: LLM calls and latency, PC API
calls by HTTP status, failed tool calls, attempted writes and read-only rejections, skills used, and a
pattern-based leakage scan. `executor/` also keeps `api_calls.json`, `llm-boundary.jsonl` (axon's full
LLM requests and responses) and the MCP server logs.

Answers vary a lot between runs of the same question, so run each task several times before
comparing models or skills.

## Code layout

```
evalfw/
  cli.py              argument parsing, `run` / `models`
  runner.py           pipeline orchestration and report assembly (single run, or K trials)
  trials.py           multi-trial aggregation: score statistics, pass@k / pass^k, criteria × trials
  workspace.py        per-run clone (HEAD history only), change capture, judge tamper check, patch apply/restore
  sandbox.py          bwrap sandbox for the executor (what it can see), wrapper scripts
  leakscan.py         transcript scan for signs the executor looked for or saw hidden material
  task.py             task directory loading, task.json (pinned base)
  rubric.py           rubric schema, validation, house standards, tree scoring
  checks.py           deterministic checks (commands, test frameworks, runners, per-test results, unchanged files)
  task_tools.py       `task validate` and `task draft`
  mine.py             `task from-change`: tasks from merged changes and Gerrit (split, per-test runs, screens, drafts)
  environment.py      per-repository environment profiles (setup patch, test runner, sandbox additions)
  audit.py            `task audit`: checks against generated wrong and correct variants
  harness/base.py     Harness / Session contract, ToolCall normalization, transcripts
  harness/cursor.py   Cursor adapter (cursor-sdk local agents)
  harness/opencode.py OpenCode adapter (`opencode run --format json` subprocess per turn)
  harness/replay.py   calibration executor: no-op, or apply a reference patch
  harness/niva.py     NIVA / PC Agent adapter (`axon repl -p --mode json`, run config from agent.yaml)
  harness/proc.py     subprocess helpers shared by CLI harnesses
  pc.py               GET-only Prism Central v4 client (harness probe, judge, checks)
  judge/prompt.py     judge prompt + output schema
  judge/schema.py     JSON extraction and validation
  judge/judge.py      judge session with repair loop
  judge/synthesis.py  cross-trial review of a multi-trial run (never changes scores)
  scoring.py          free-mode weighted scoring
  report.py           markdown rendering
```

### Adding a harness

Implement `Harness.open_session()` returning a `Session` whose `send(prompt, timeout_s)` runs one turn
in `cfg.cwd` and returns a `TurnResult` (status, final text, usage, normalized `ToolCall`s). Register
it in `evalfw/harness/__init__.py`. If the agent can run shell commands or read files, set
`sandbox_support = SANDBOX_BWRAP` and start the agent's process inside `cfg.sandbox` (`argv()` or
`write_wrapper()`); otherwise set `SANDBOX_NOT_NEEDED`. The judge always runs on Cursor. Set `output_kind = "answer"` for an
agent whose result is its answer rather than a change to the workspace.

## Caveats

- **The sandbox hides files and credentials, nothing more.** The network stays open (the model API
  and package registries need it), so an executor could still fetch a fix from a source that needs
  no login, such as public GitHub (the leak scan flags `git fetch`, `curl`, `gh`); the kernel is
  shared. It keeps a curious agent away from the answers; it is not a boundary against
  hostile code, so don't evaluate untrusted prompts. With `--isolation none` the executor can read
  everything you can, including task directories and run outputs.
- Keep task directories out of the evaluated repo: files committed there are in the clone, sandbox
  or not. Likewise, the clone holds HEAD's history: if HEAD's ancestry contains the answer (a task
  that re-does a reverted change), the executor can find it.
- OpenCode's state directory (its session database, including earlier executor sessions, and the
  gateway key in its auth file) is bound read-write because OpenCode needs it.
- Git-ignored files (`node_modules`, `.venv`, build output) are not in the clone; the judge is told
  to treat missing dependencies as an environment issue. Submodules are not initialized.
- The clone is shallow by default; tools that need older history get it with `--git-history full`
  (slow for large repos: minutes and gigabytes per run).
