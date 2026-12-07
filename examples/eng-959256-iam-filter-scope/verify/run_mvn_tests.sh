#!/bin/bash
# Run hidden checks against the executor's ntnx-api-monitoring worktree with Maven, offline.
#
# Usage (from the worktree):
#   run_mvn_tests.sh <TestClass>[,<TestClass>...]   hidden TestNG tests from verify/java
#   run_mvn_tests.sh --existing                      the repo's pre-change tests (PASS_TO_PASS)
# Exit: 0 = tests passed, 1 = tests failed or the code does not compile, 127 = environment problem.
#
# The worktree is copied (without .git and target/), so nothing is written into it. Only
# monitoring-api-utils and monitoring-api-controller are built; the generated API modules come from a
# check repo built once from the base commit by prepare_check_repo.sh, layered over ~/.m2 (read-only).
# The copy's test sources are replaced by the base commit's, so the executor's own test edits cannot
# break or weaken the checks (the judge reads those).
#   EVALFW_MVN_HOME   (default ~/.cache/evalfw-mvn/eng-959256)
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
P=${EVALFW_MVN_HOME:-$HOME/.cache/evalfw-mvn/eng-959256}
MODE=${1:?usage: run_mvn_tests.sh <TestClass>[,...] | --existing}
UTILS=monitoring-api-utils
CTRL=monitoring-api-controller

env_fail() { echo "environment: $*" >&2; exit 127; }
WT=$(git rev-parse --show-toplevel 2>/dev/null) || env_fail "not inside a git worktree"
BASE=${EVALFW_BASELINE:-$(cat "$HERE/base_commit")}
git -C "$WT" cat-file -e "$BASE^{commit}" 2>/dev/null || env_fail "base commit $BASE is not in this repo"
command -v mvn >/dev/null || env_fail "mvn is not on PATH"
[ -f "$P/settings.xml" ] && [ -f "$P/check-repo/.prepared" ] || env_fail "$P is not prepared (run verify/prepare_check_repo.sh)"

mkdir -p "$P/runs"
RUN=$(mktemp -d "$P/runs/run-XXXXXX") || env_fail "cannot create a run dir under $P/runs"
trap 'rm -rf "$RUN"' EXIT
SRC=$RUN/src
mkdir -p "$SRC" "$RUN/tmp"
tar -C "$WT" --exclude=./.git --exclude=target --exclude=./.mvn -cf - . | tar -C "$SRC" -xf - \
  || env_fail "copying the worktree failed"

# Test sources: the base commit's, never the executor's.
rm -rf "$SRC/$UTILS/src/test" "$SRC/$CTRL/src/test"
git -C "$WT" archive "$BASE" "$UTILS/src/test" "$CTRL/src/test" | tar -x -C "$SRC" || env_fail "git archive failed"
if [ "$MODE" = "--existing" ]; then
  # Pre-change copies with the test methods the merged change legitimately rewrote removed.
  (cd "$HERE/existing" && find . -name '*.java') | while read -r f; do cp "$HERE/existing/$f" "$SRC/$f"; done
  TESTARGS=()
else
  # keep non-Java files under src/test/java (the error-message catalog lives there)
  find "$SRC/$UTILS/src/test/java" "$SRC/$CTRL/src/test/java" -name '*.java' -delete
  D=$SRC/$CTRL/src/test/java/com/nutanix/monitoring/server/evalfw
  mkdir -p "$D" && cp "$HERE"/java/*.java "$D/"
  TESTARGS=("-Dtest=$MODE" "-Dsurefire.failIfNoSpecifiedTests=false")
fi

export MAVEN_OPTS="${MAVEN_OPTS:-} -Djava.io.tmpdir=$RUN/tmp"
LOG=$RUN/mvn.log
(cd "$SRC" && mvn -o -B -s "$P/settings.xml" -Dmaven.repo.local="$P/check-repo" \
   -Dmaven.repo.local.tail="$HOME/.m2/repository" -pl "$UTILS,$CTRL" test "${TESTARGS[@]}") > "$LOG" 2>&1
RC=$?

if grep -qE "has not been downloaded from it before|Non-resolvable (import|parent) POM|in offline mode and the artifact" "$LOG"; then
  grep -m5 -E "ERROR" "$LOG" >&2
  env_fail "Maven could not resolve artifacts offline (if the change added a dependency, the check repo lacks it)"
fi

# Report: compile errors, failed tests, counts.
grep -E "COMPILATION ERROR|^\[ERROR\] .*\.java:\[[0-9]+,[0-9]+\]" "$LOG" | head -20
grep -E "^\[ERROR\] (Tests run|Failures|  [A-Za-z]|[A-Za-z].*(Test|test)[A-Za-z]*[.:])" "$LOG" | head -40
total=0; failed=0; skipped=0
for r in "$SRC"/$UTILS/target/surefire-reports/testng-results.xml "$SRC"/$CTRL/target/surefire-reports/testng-results.xml; do
  [ -f "$r" ] || continue
  h=$(grep -o '<testng-results[^>]*>' "$r")
  t=$(sed -n 's/.*total="\([0-9]*\)".*/\1/p' <<<"$h"); f=$(sed -n 's/.*failed="\([0-9]*\)".*/\1/p' <<<"$h")
  s=$(sed -n 's/.*skipped="\([0-9]*\)".*/\1/p' <<<"$h")
  total=$((total + ${t:-0})); failed=$((failed + ${f:-0})); skipped=$((skipped + ${s:-0}))
  # failure messages of the hidden tests
  if [ "$MODE" != "--existing" ]; then
    python3 - "$r" <<'PY'
import sys, xml.etree.ElementTree as ET
for m in ET.parse(sys.argv[1]).iter("test-method"):
    if m.get("status") == "FAIL":
        msg = m.find("exception/message")
        print("FAILED %s: %s" % (m.get("name"), (msg.text or "").strip()[:1500] if msg is not None else ""))
PY
  fi
done
echo "mvn exit $RC; tests run: $total, failed: $failed, skipped: $skipped"
if [ "$total" -eq 0 ]; then
  echo "no tests ran (does the change compile?)"
  exit 1
fi
[ "$RC" -eq 0 ] && [ "$failed" -eq 0 ] && [ "$skipped" -eq 0 ] && exit 0
exit 1
