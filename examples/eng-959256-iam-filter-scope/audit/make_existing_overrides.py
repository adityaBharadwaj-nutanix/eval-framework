#!/usr/bin/env python3
"""Regenerate verify/existing/: base-commit copies of test files with some test methods removed.

Run from the task's workspace repo:  python3 <task>/audit/make_existing_overrides.py

Removed methods (the R3 check runs everything else in monitoring-api-utils and -controller):
  - tests of the old combined-filter string or of the helper the merged change removed;
  - flaky tests (they fail on the unchanged base commit under load).
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TASK = os.path.dirname(HERE)
OUT = os.path.join(TASK, "verify", "existing")
BASE = open(os.path.join(TASK, "verify", "base_commit")).read().strip()
T = "monitoring-api-controller/src/test/java/com/nutanix/monitoring/server/"
REMOVE = {
    # asserts the old string; the merged change deletes the helper, so it would not even compile
    "monitoring-api-utils/src/test/java/com/nutanix/monitoring/utilities/common/GenericUtilsTest.java":
        ["testGetCombinedFilterForListCall"],
    # assert the exact old combined string "severity eq 'CRITICAL' and (...)"
    T + "controllers/AlertsApiControllerImplTest.java": ["testListAlertsWithExpandFiltersAndCombinedFilter"],
    # the first asserts the old string; the other three read the combined filter back from a mocked
    # MonitoringOdataParser, so they fail for any fix that moves the combining into the parser
    T + "controllers/AuditsApiControllerImplTest.java": [
        "testListAuditsWithExpandFiltersAndCombinedFilter",
        "testGetAuditsFilterBySourceEntityTypeAbacCategoryExpandsToAllTypes",
        "testGetAuditsFilterBySourceEntityTypeAbacCategoryKeyExpandsToAllTypes",
        "testGetAuditsFilterBySourceEntityTypeCategoryWithAdditionalFilterIsExpanded"],
    # flaky: circuit-breaker timing; failed once on the unchanged base commit
    T + "utils/GraphQlRpcServiceUtilTest.java": ["testCircuitBreakerClosedToOpen"],
}


def remove_method(src, name):
  m = re.search(r"\n((?:[ \t]*@[^\n]*\n)*)[ \t]*(?:public |private |protected )?void %s\s*\(" % re.escape(name), src)
  if not m:
    raise SystemExit("method %s not found" % name)
  start = m.start() + 1
  i = src.index("{", m.end())
  depth = 0
  while True:
    c = src[i]
    if c == "{":
      depth += 1
    elif c == "}":
      depth -= 1
      if depth == 0:
        break
    elif c == '"':  # skip string literals
      i += 1
      while src[i] != '"':
        i += 2 if src[i] == "\\" else 1
    i += 1
  end = src.index("\n", i) + 1
  return src[:start] + "  // [evalfw] %s removed for the R3 check; see audit/make_existing_overrides.py\n" % name + src[end:]


def main():
  repo = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], universal_newlines=True).strip()
  for path, methods in REMOVE.items():
    src = subprocess.check_output(["git", "-C", repo, "show", "%s:%s" % (BASE, path)], universal_newlines=True)
    for name in methods:
      src = remove_method(src, name)
    dst = os.path.join(OUT, path)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w") as f:
      f.write(src)
    print("wrote %s (-%s)" % (dst, ", ".join(methods)))


if __name__ == "__main__":
  sys.exit(main())
