# Example tasks

| Task | Type (SWE-Compass) | Source | Workspace (pre-change commit) |
|---|---|---|---|
| `fizzbuzz/` | feature, toy | none | any git repo |
| `eng-923885-anonymizer-regex-escape/` | bug fix (Python) | serviceability `fce0a582b299` | `~/eval_workspaces/serviceability-eng-923885` @ `c6b3b966f8c0` |
| `eng-966789-dbal-config-attributes/` | feature implementation (Python) | serviceability `46b5ad7ab4bb` | `~/eval_workspaces/serviceability-eng-966789` @ `a668d9817785` |
| `eng-1004399-am-glog-to-stderr/` | configuration & deployment (Helm) | serviceability `59d339c51812` | `~/eval_workspaces/serviceability-eng-1004399` @ `f100d9ec8204` |
| `eng-959256-iam-filter-scope/` | bug fix, security (Java) | ntnx-api-monitoring `0eba226b` + `80532895` | `~/eval_workspaces/monitoring-eng-959256` @ `ef6f734` (base `e5fecf3c` + setup commit) |

The serviceability and monitoring tasks are built from merged changes, the way SWE-bench builds tasks:

- **Prompt**: the Jira problem, describing the required behaviour, not the fix. The judge's notes and
  `reference.patch` (the merged change) are never shown to the executor.
- **Hidden checks** in `verify/`: some fail before the change and pass after it (SWE-bench FAIL_TO_PASS),
  and some guard behaviour that must not change (PASS_TO_PASS, `"baseline": "pass"`). Constraint-like
  checks have a prerequisite on the gate, so an empty change scores 0.
- **Rubric**: a tree of requirements with prerequisites and soft preferences, in the style of DevAI
  (Agent-as-a-Judge). Checks grade what a command can prove. The agentic judge grades the rest
  (test quality, docs, scope) and can read the repo and run commands.

## Running the repo's real unit tests (eng-966789)

The serviceability Python tests import generated `*_pb2` modules, which exist only in a built xgear
view, and the view's compiled extensions need the el9 build container's glibc. `verify/run_repo_tests.sh`
runs a hidden test file the way CTest does (same `PYTHONPATH`, same `util.testutil.unittest_json` runner),
inside the `el9-nubuild` image:

- the built view (`EVALFW_SVC_VIEW`, default `~/main/views/snmp-id`) is mounted read-only at `/src/bigtop`;
- the executor's worktree is mounted over `/src/bigtop/serviceability`, so the code under test is the
  executor's and everything else comes from the view;
- the git-ignored `.python` symlink farms and the `build` link are copied into the worktree first. They
  hold relative links, so the copies point at the worktree's sources.

Exit code 127 (docker, the image or the built view is missing) is graded `unverifiable`, not a failure.
The view's generated protos come from whatever commit it was built at. That is fine for pure-Python
changes, but rebuild the view for tasks that change `.proto` files. The anonymizer task's checks could
move to this runner too: its real tests run there (9/9).

## Java tasks: the monitoring repo (eng-959256)

ntnx-api-monitoring builds and tests locally with Maven, so the executor can run the tests itself.

- **Workspace without the future.** `~/eval_workspaces/monitoring-eng-959256` is a separate repo,
  fetched from the user's clone with history only up to the base commit, so the executor cannot read
  the fix from `git log`. The user's own clone is never touched.
- **Pinned versions.** Both source commits predate the POM templating (`LKG` placeholders, 2 Sep), so
  the base pom already pins its versions. For later commits, run `./generate_mvn_args.sh -w` once when
  creating the workspace and commit the resolved pom in the setup commit, so reruns build against the
  same libraries.
- **Setup commit.** `.mvn/maven.config` makes a plain `mvn` use the repo's `settings.xml` and a
  private local repository layered over `~/.m2` (read-only tail, Maven 3.9). An executor's
  `mvn install` therefore never overwrites the user's own `17.7.0-SNAPSHOT` jars.
- **Fast checks.** `verify/prepare_check_repo.sh` builds the base commit once (about 3 minutes, mostly
  API code generation) into a check repo. `verify/run_mvn_tests.sh` copies the worktree, swaps in the
  base commit's test sources plus the hidden tests, and builds only utils and controller offline:
  15-20 s per hidden check, about 1 minute for the existing tests.
- Before each model run: `verify/prepare_check_repo.sh --reset-exec` (re-seeds the executor's repo,
  so one run's installs cannot leak into the next).

## Auditing the checks (UTBoost)

A score is only as trustworthy as its checks. Each serviceability task has `audit/audit_checks.py`,
which runs the hidden checks against:

- **wrong variants** (plausible but incorrect fixes, e.g. escaping every regex key, `--alsologtostderr`):
  at least one check must reject each one;
- **valid variants** (correct fixes written differently): every check must accept them;
- optionally, **real executor patches** from past runs, given as arguments, which are expected to be valid.

```bash
cd ~/eval_workspaces/serviceability-eng-923885
/bin/python3.11 ~/eval_framework/examples/eng-923885-anonymizer-regex-escape/audit/audit_checks.py \
    ~/.evalfw/runs/<run>/evidence/changes.patch
cd ~/eval_workspaces/serviceability-eng-1004399
/bin/python3 ~/eval_framework/examples/eng-1004399-am-glog-to-stderr/audit/audit_checks.py
```

Run it after every change to `verify/`, and before trusting new scores. It calls no model. It found a
real problem in rev 1 of the anonymizer's PC check: the check mocked `get_pc_config()`, so it failed a
correct fix that escaped the names inside that method (`EVALFW_AUDIT_CHECK=<old check>` reproduces this).

For eng-966789 the audit also runs the merged change's own unit tests, for information. They are both
too lenient and too strict as a grader. They pass a fix that handles only `ncm_project_id`, and they fail
a correct fix that handles the flat values in `append_raw_results_list()`, because one test calls
`append_metric_data_list()` directly with a mock. The hidden tests go through the public entry points
and cover all four columns.

## Running

```bash
cd <workspace>
evalfw task validate <task> --clean                                   # checks vs. baseline and reference
evalfw run --task <task> --harness replay --model noop --clean        # calibration: expect ~0
evalfw run --task <task> --harness replay --model reference --clean   # calibration: expect ~100
evalfw run --task <task> --model claude-sonnet-5-5 --clean
evalfw run --task <task> --harness opencode -m AI-CAN/ntnx-laguna-s-2-1 --clean
```

Always pass `--clean`: evalfw otherwise carries uncommitted changes from the workspace into the run.

For the monitoring task:

```bash
cd ~/eval_workspaces/monitoring-eng-959256
T=~/eval_framework/examples/eng-959256-iam-filter-scope
$T/verify/prepare_check_repo.sh --reset-exec
evalfw run --task $T --model gpt-5.6-luna --timeout 45 --clean
$T/verify/prepare_check_repo.sh --reset-exec
evalfw run --task $T --harness opencode -m AI-CAN/ntnx-laguna-s-2-1 --timeout 45 --clean
python3 $T/audit/audit_checks.py            # the check audit, about 25 minutes
```
