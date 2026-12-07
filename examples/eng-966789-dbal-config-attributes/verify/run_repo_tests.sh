#!/bin/bash
# Run a hidden unit-test file against the executor's serviceability worktree, inside the el9 build
# container, the way CTest runs the repo's Python tests (same PYTHONPATH and runner).
#
# Usage (from the worktree):  run_repo_tests.sh <test file in $EVALFW_VERIFY_DIR> [TestClass.test_name ...]
# Exit: 0 = tests passed, 1 = tests failed, 127 = environment problem (no docker/image/build tree).
#
# Needs a built xgear view whose build tree has the generated *_pb2 modules and the Python venv:
#   EVALFW_SVC_VIEW   (default /home/aditya.bharadwaj/main/views/snmp-id)
#   EVALFW_SVC_IMAGE  (default the el9-nubuild image the view was built with)
# The view is mounted read-only; the worktree is mounted over /src/bigtop/serviceability, so the
# serviceability code under test is the executor's, everything else comes from the view.
set -u
VIEW=${EVALFW_SVC_VIEW:-/home/aditya.bharadwaj/main/views/snmp-id}
IMAGE=${EVALFW_SVC_IMAGE:-artifactory.corp.p10y.ntnxdpro.com/nci-tools-docker/p10y/el9-nubuild@sha256:ad1f3d2855fb661ea5784715b062b97c5433a9bd02bcd48b06ec092b1b35cd19}
HERE=$(cd "$(dirname "$0")" && pwd)
TEST=${1:?usage: run_repo_tests.sh <test file> [test names...]}; shift

env_fail() { echo "environment: $*" >&2; exit 127; }
WT=$(git rev-parse --show-toplevel 2>/dev/null) || env_fail "not inside a git worktree"
[ -f "$HERE/$TEST" ] || env_fail "no hidden test file $HERE/$TEST"
command -v docker >/dev/null || env_fail "docker is not installed"
docker image inspect "$IMAGE" >/dev/null 2>&1 || env_fail "docker image $IMAGE is not present"
[ -x "$VIEW/build/.python3/venvs/main/bin/python3" ] || env_fail "$VIEW/build has no Python venv (build the view first)"
BUILD=$(readlink -f "$VIEW/build")

# The build expects git-ignored symlink farms (.python/) and a build -> ../build link at the repo
# root. They hold relative links, so copies inside the worktree point at the worktree's sources.
for farm in $(cd "$VIEW/serviceability" && find . -maxdepth 4 -name .python -type d -not -path './build/*'); do
  [ -e "$WT/$farm" ] || cp -a "$VIEW/serviceability/$farm" "$WT/$farm"
done
[ -e "$WT/build" ] || ln -s ../build "$WT/build"

exec docker run --rm --network none -u "$(id -u):$(id -g)" \
  -v "$VIEW:/src/bigtop:ro" -v "$BUILD:$BUILD:ro" -v "$WT:/src/bigtop/serviceability:ro" \
  -v "$HERE:/verify:ro" \
  -e PYTHONPATH="$(cat "$HERE/ctest_pythonpath.txt")" -e PYTHONDONTWRITEBYTECODE=1 \
  -e HOME=/tmp -e NUTANIX_LOG_DIR=/tmp -e UNITTEST_JSON_FILE=/tmp/result.json -w /tmp \
  "$IMAGE" /src/bigtop/build/.python3/venvs/main/bin/python3 -m util.testutil.unittest_json \
  "/verify/$TEST" "$@"
