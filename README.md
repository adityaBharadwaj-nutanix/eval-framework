# evalfw

Evaluate an agent harness/model on a task. The harness executes the task in an isolated git
worktree, then deterministic checks and an independent judge agent (Cursor, `claude-opus-5-5` by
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
| `--user-weight` | `0.7` | Free mode: share of the score from your expected outcomes; the rest is judge-derived |
| `--pass-threshold` | rubric's, else `70` | Score needed for PASS |
| `--timeout`, `--judge-timeout` | `30`, `20` minutes | Per-agent time limits |
| `--out` | `~/.evalfw/runs` | Where run directories are written |
| `--keep-workspace` | off | Keep the git worktree after the run |
| `--pc-host` | `$PC_HOST` | niva-agent only: the Prism Central to evaluate against (`HOST` or `HOST:PORT`) |
| `--setting-sources` | none | Cursor only: load ambient Cursor rules/skills (`project,user,...`); off for reproducibility |
| `--no-preamble` | off | Send the prompt verbatim (default prepends a short "work non-interactively" note) |

Exit codes: `0` scored, `2` configuration error, `3` no score (executor failed to start or judge failed),
`130` interrupted.

## Tasks and rubrics

```
my-task/
  prompt.md          required  the task given to the executor
  rubric.json        required  frozen rubric; checks + judge grade against it
  expected.md        optional  notes for the judge (never shown to the executor)
  verify/            optional  hidden verification files, copied in only after the executor finishes,
                               available to checks as $EVALFW_VERIFY_DIR (outside the worktree)
  reference.patch    optional  known-good solution, paths relative to the workspace directory
```

Keep task directories **outside** the repository being evaluated; evalfw warns if the executor could
read them. `examples/fizzbuzz/` is a complete example.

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
- **Checks**: `{"cmd": "...", "timeout_s": 600, "baseline": "fail"}` runs in bash in the executor's
  directory; exit 0 = met, 126/127 = unverifiable (environment), anything else = not met.
  `{"unchanged": ["tests/**"]}` fails if the executor modified, deleted or renamed a pre-existing
  matching file (new files are fine), e.g. to stop "fixing" the tests instead of the code.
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
   asks an LLM (read-only, in a throwaway worktree) for a rubric and writes `DRAFT_NOTES.md` with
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

## How a run works

1. **Workspace**: `git worktree add --detach` at your HEAD inside the run dir, carry over local changes
   (unless `--clean`), and record a *baseline* commit. Your working tree is never touched.
2. **Execute**: the harness gets only the task prompt. Its transcript, tool calls, token usage and final
   message are recorded. The expected outcomes are written to the run dir only after this step.
3. **Evidence**: everything the executor changed is committed as a *result* commit; the patch,
   diffstat and executed commands are saved.
4. **Checks** (task mode): the hidden `verify/` files are copied into the run directory and the
   rubric's checks run. Anything they leave in the worktree is reset, so the judge sees the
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
   then the worktree is removed. `report.html` is one self-contained page (no external assets, light
   and dark themes, prints cleanly). To build it for an older run, use
   `python -m evalfw.report_html <run-dir>...`.

## Run directory

```
~/.evalfw/runs/<timestamp>-<task-slug>/
  report.md, report.html, report.json, run.json
  inputs/      prompt.md, expected.md, rubric.json (resolved, as graded)
  executor/    sent_prompt.md, transcript.jsonl, conversation.json, result.json, final_message.md
  evidence/    changes.patch, diffstat.txt, commands.json, [judge_side_effects.patch]
  verify/      hidden verification files (task mode; copied after the executor finished)
  checks/      results.json, <leaf-id>.log
  judge/       prompt.md, transcript.jsonl, conversation.json, raw_output.md, turns.json, verdict.json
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
  runner.py           pipeline orchestration and report assembly
  workspace.py        git worktree isolation, change capture, judge tamper check, patch apply/restore
  task.py             task directory loading
  rubric.py           rubric schema, validation, house standards, tree scoring
  checks.py           deterministic checks (commands, unchanged files)
  task_tools.py       `task validate` and `task draft`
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
  scoring.py          free-mode weighted scoring
  report.py           markdown rendering
```

### Adding a harness

Implement `Harness.open_session()` returning a `Session` whose `send(prompt, timeout_s)` runs one turn
in `cfg.cwd` and returns a `TurnResult` (status, final text, usage, normalized `ToolCall`s). Register
it in `evalfw/harness/__init__.py`. The judge always runs on Cursor. Set `output_kind = "answer"` for an
agent whose result is its answer rather than a change to the workspace.

## Caveats

- **Hidden files are hidden only by location.** The executor runs with your permissions and could
  read a task directory if it went looking; keep task directories out of the evaluated repo.
- **Isolation is file-level only.** The executor runs with your user's permissions; shell commands can
  reach anything outside the worktree (home dir, network). Don't evaluate untrusted prompts.
- Git-ignored files (`node_modules`, `.venv`, build output) are not in the worktree; the judge is told
  to treat missing dependencies as an environment issue. Submodules are not initialized.
- Each run creates a few unreachable commits in your repo's object store; `git gc` cleans them up.
