#!/bin/bash
# One-time setup for this task's checks and for the executor's Maven builds. Run from the workspace repo.
#
# 1. Builds the base commit once (network needed only if ~/.m2 lacks the pinned dependencies) and
#    installs every module into a private check repo, layered over ~/.m2 as a read-only tail, so the
#    checks only rebuild monitoring-api-utils and monitoring-api-controller (seconds, not minutes).
# 2. Writes the .mvn/maven.config the workspace's setup commit carries: the executor's `mvn` uses the
#    repo's settings.xml and its own private repo (also over ~/.m2), so an executor's `mvn install`
#    can never overwrite the user's own 17.7.0-SNAPSHOT artifacts in ~/.m2. The executor's repo is
#    seeded with the base build, so `mvn -pl <module>` works without a full build first.
#
#   prepare_check_repo.sh               full setup
#   prepare_check_repo.sh --reset-exec  only re-seed the executor's repo (run before each model run, so
#                                       one run's `mvn install` cannot leak into the next)
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
P=${EVALFW_MVN_HOME:-$HOME/.cache/evalfw-mvn/eng-959256}
BASE=$(cat "$HERE/base_commit")
WT=$(git rev-parse --show-toplevel)
reset_exec() {
  [ -f "$P/check-repo/.prepared" ] || { echo "check repo not prepared" >&2; exit 1; }
  rm -rf "$P/exec-repo" && cp -a "$P/check-repo" "$P/exec-repo" && rm -f "$P/exec-repo/.prepared"
  echo "executor repo reset from the base build: $P/exec-repo"
}
if [ "${1:-}" = "--reset-exec" ]; then reset_exec; exit 0; fi
mkdir -p "$P/check-repo" "$P/exec-repo" "$P/runs"
git -C "$WT" show "$BASE:settings.xml" > "$P/settings.xml"

B=$(mktemp -d "$P/runs/prepare-XXXXXX"); trap 'rm -rf "$B"' EXIT
git -C "$WT" archive "$BASE" | tar -x -C "$B"; mkdir -p "$B/.tmp"
export MAVEN_OPTS="${MAVEN_OPTS:-} -Djava.io.tmpdir=$B/.tmp"
(cd "$B" && mvn -B -q -s "$P/settings.xml" -Dmaven.repo.local="$P/check-repo" \
   -Dmaven.repo.local.tail="$HOME/.m2/repository" install -DskipTests -Dmaven.javadoc.skip=true)
touch "$P/check-repo/.prepared"
reset_exec

cat > "$P/maven.config" <<EOF
--settings=$P/settings.xml
-Dmaven.repo.local=$P/exec-repo
-Dmaven.repo.local.tail=$HOME/.m2/repository
EOF
echo "check repo ready: $P/check-repo"
echo "executor maven.config: $P/maven.config (commit it as .mvn/maven.config in the workspace)"
