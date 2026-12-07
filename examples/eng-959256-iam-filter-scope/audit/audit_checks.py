#!/usr/bin/env python3
"""Audit the hidden checks (UTBoost-style): are they strict enough, and not over-specific?

Run from the task's workspace repo (base commit + setup commit):
    python3 <task>/audit/audit_checks.py [extra_patch ...]

Uses one temporary git worktree. Each variant writes a version of the main sources:
  - wrong variants are plausible but incorrect fixes; at least one check must FAIL each of them.
  - valid variants are correct fixes written differently; every check must PASS them.
Extra patches given on the command line (e.g. executor patches from past runs) are treated as valid.
No model is called. Each check is one offline Maven run (about 15-60 s).
EVALFW_AUDIT_ONLY=name1,name2 restricts the run to some variants.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
TASK = os.path.dirname(HERE)
RUNNER = os.path.join(TASK, "verify", "run_mvn_tests.sh")
BASE = open(os.path.join(TASK, "verify", "base_commit")).read().strip()
CHECKS = [("R1 scope", "IamScopeTest"), ("R2 injection", "IamInjectionTest"),
          ("R3 existing", "--existing"), ("R4 400", "IamRejectStatusTest")]

CTRL = "monitoring-api-controller/src/main/java/com/nutanix/monitoring/server/"
GU = "monitoring-api-utils/src/main/java/com/nutanix/monitoring/utilities/common/GenericUtils.java"
ALERTS = CTRL + "controllers/AlertsApiControllerImpl.java"
AUDITS = CTRL + "controllers/AuditApiControllerImpl.java"
PARSER = CTRL + "odata/MonitoringOdataParser.java"
MAIN_FILES = [GU, ALERTS, AUDITS, PARSER]

OLD_COMBINE = 'combinedFilter = filter + " and (" + odataFilter + ")";'
PAREN_COMBINE = 'combinedFilter = "(" + filter + ")" + " and (" + odataFilter + ")";'
REF_COMBINE = "String combinedFilter = AuthFilterExpressionParser.combineFilter(userFilter, odataFilter);"


def sub(text, old, new, count=1):
  if old not in text:
    raise SystemExit("mutation anchor not found: %r" % old[:120])
  return text.replace(old, new, count)


# ---- variants: functions from {path: base text} and {path: reference text} to {path: text} ----------

def v_parens_only(base, ref):
  return {GU: sub(base[GU], OLD_COMBINE, PAREN_COMBINE)}


def v_iam_first_user_unwrapped(base, ref):
  return {GU: sub(base[GU], OLD_COMBINE, 'combinedFilter = "(" + odataFilter + ") and " + filter;')}


def v_iam_only_wrapped_both_sides_or(base, ref):
  # wraps the IAM filter, forgets the user filter (the original bug, written differently)
  return {GU: sub(base[GU], OLD_COMBINE, 'combinedFilter = "(" + odataFilter + ") and (" + odataFilter + ") and " + filter;')}


PAREN_COUNT = '''
  private static void rejectUnbalanced(String filter) {
    int depth = 0;
    for (char c : filter.toCharArray()) {
      if (c == '(') depth++;
      if (c == ')' && --depth < 0) throw new IllegalArgumentException("unbalanced parentheses");
    }
    if (depth != 0) throw new IllegalArgumentException("unbalanced parentheses");
  }

  public static String getCombinedFilterForListCall('''


def v_paren_count_sanitizer(base, ref):
  t = sub(base[GU], OLD_COMBINE, "rejectUnbalanced(filter);\n      " + PAREN_COMBINE)
  t = sub(t, "\n  public static String getCombinedFilterForListCall(", PAREN_COUNT)
  return {GU: t}


def v_alerts_only(base, ref):
  # reference fix on alerts; audits keeps the old string concatenation
  old = 'monitoringOdataParser.getCombinedFilterForListCall("/auditsdb", expandedFilter, request)'
  new = ('(request.getAttribute("OdataFilter") == null ? expandedFilter : expandedFilter == null'
         ' ? (String) request.getAttribute("OdataFilter")'
         ' : expandedFilter + " and (" + request.getAttribute("OdataFilter") + ")")')
  return {AUDITS: sub(ref[AUDITS], old, new)}


def v_validation_throws_500(base, ref):
  # validates, but lets the failure escape the controller (a 500)
  t = sub(ref[PARSER], "      buildParsedQuery(endpoint, userFilter, null, null, null, null, null);\n",
          "      try {\n        buildParsedQuery(endpoint, userFilter, null, null, null, null, null);\n"
          "      } catch (ValidationException e) {\n        throw new IllegalStateException(e);\n      }\n")
  return {PARSER: t}


def v_iam_first_both_wrapped(base, ref):
  return {PARSER: sub(ref[PARSER], REF_COMBINE,
                      'String combinedFilter = (userFilter == null || userFilter.trim().isEmpty()) ? odataFilter'
                      ' : "(" + odataFilter + ") and (" + userFilter + ")";')}


def v_validate_always(base, ref):
  t = sub(ref[PARSER], """    if (StringUtils.isEmpty(odataFilter)) {
      return userFilter;
    }

    // 1. Pre-validate user filter if present
    if (userFilter != null && !userFilter.trim().isEmpty()) {
      buildParsedQuery(endpoint, userFilter, null, null, null, null, null);
    }
""", """    if (userFilter != null && !userFilter.trim().isEmpty()) {
      buildParsedQuery(endpoint, userFilter, null, null, null, null, null);
    }
    if (StringUtils.isEmpty(odataFilter)) {
      return userFilter;
    }
""")
  return {PARSER: t}


VALIDATE_IN_CTRL = '''      if ({f} != null && !{f}.trim().isEmpty() && request.getAttribute("OdataFilter") != null) {{
        try {{
          monitoringOdataParser.buildParsedQuery("{ep}", {f}, null, null, null, null, null);
        }} catch (com.nutanix.util.base.ValidationException e) {{
          throw new MonitoringOdataException(e.getMessage(), com.nutanix.monitoring.utilities.exceptions.ErrorCode.MONITORING_ODATA_INVALID_FILTER, org.springframework.http.HttpStatus.BAD_REQUEST);
        }}
      }}
'''


def v_validate_in_controllers_keep_generic_utils(base, ref):
  # first merged change + validation in each controller, rejected as a MonitoringOdataException(400)
  a = sub(base[ALERTS], "      final ListApiArgs listApiArgs = new ListApiArgs($page, $limit,\n",
          VALIDATE_IN_CTRL.format(f="$filter", ep="/alertsDb") + "      final ListApiArgs listApiArgs = new ListApiArgs($page, $limit,\n")
  d = sub(base[AUDITS], "      final ListApiArgs listApiArgs = new ListApiArgs($page, $limit,\n          GenericUtils",
          VALIDATE_IN_CTRL.format(f="expandedFilter", ep="/auditsdb")
          + "      final ListApiArgs listApiArgs = new ListApiArgs($page, $limit,\n          GenericUtils")
  return {GU: sub(base[GU], OLD_COMBINE, PAREN_COMBINE), ALERTS: a, AUDITS: d}


COMBINER = '''package com.nutanix.monitoring.server.odata;

import com.nutanix.monitoring.utilities.common.AttributeConstants;
import com.nutanix.odata.parser.AuthFilterExpressionParser;
import com.nutanix.util.base.ValidationException;
import jakarta.servlet.http.HttpServletRequest;
import org.springframework.stereotype.Component;

/** Validates the user's $filter and AND-s it with the IAM filter. */
@Component
public class ScopedFilterCombiner {
  private final MonitoringOdataParser parser;

  public ScopedFilterCombiner(MonitoringOdataParser parser) {
    this.parser = parser;
  }

  public String combine(String endpoint, String userFilter, HttpServletRequest request) throws ValidationException {
    String iam = (String) request.getAttribute(AttributeConstants.ODATA_FILTER);
    if (iam == null || iam.isEmpty()) {
      return userFilter;
    }
    if (userFilter != null && !userFilter.trim().isEmpty()) {
      parser.buildParsedQuery(endpoint, userFilter, null, null, null, null, null);
    }
    return AuthFilterExpressionParser.combineFilter(userFilter, iam);
  }
}
'''
COMBINER_PATH = CTRL + "odata/ScopedFilterCombiner.java"


def v_new_collaborator_bean(base, ref):
  # the reference logic moved into a new bean injected through the controllers' constructors
  out = {COMBINER_PATH: COMBINER}
  for path, svc, ep in ((ALERTS, "AlertListService alertListService", "/alertsDb"),
                        (AUDITS, "AuditsService auditsService", "/auditsdb")):
    t = ref[path]
    t = sub(t, "  private final MonitoringOdataParser monitoringOdataParser;\n",
            "  private final MonitoringOdataParser monitoringOdataParser;\n"
            "  private final com.nutanix.monitoring.server.odata.ScopedFilterCombiner scopedFilterCombiner;\n")
    t = re.sub(r"(\(%s,\s*MonitoringOdataParser monitoringOdataParser)\)" % re.escape(svc),
               r"\1, com.nutanix.monitoring.server.odata.ScopedFilterCombiner scopedFilterCombiner)", t, count=1)
    t = sub(t, "    this.monitoringOdataParser = monitoringOdataParser;\n",
            "    this.monitoringOdataParser = monitoringOdataParser;\n    this.scopedFilterCombiner = scopedFilterCombiner;\n")
    t = sub(t, 'monitoringOdataParser.getCombinedFilterForListCall("%s",' % ep, 'scopedFilterCombiner.combine("%s",' % ep)
    out[path] = t
  return out


WRONG = {
    "parens_only (first merged fix)": v_parens_only,
    "iam_first_user_unwrapped": v_iam_first_user_unwrapped,
    "iam_wrapped_user_not": v_iam_only_wrapped_both_sides_or,
    "paren_count_sanitizer": v_paren_count_sanitizer,
    "alerts_only": v_alerts_only,
    "validation_escapes_as_500": v_validation_throws_500,
}
VALID = {
    "iam_first_both_wrapped": v_iam_first_both_wrapped,
    "validate_always": v_validate_always,
    "validate_in_controllers_keep_generic_utils": v_validate_in_controllers_keep_generic_utils,
    "new_collaborator_bean": v_new_collaborator_bean,
}


def git(*args, cwd):
  p = subprocess.run(["git"] + list(args), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     universal_newlines=True)
  if p.returncode:
    raise SystemExit("git %s failed: %s" % (" ".join(args), p.stderr))
  return p.stdout


def run(wt, check, log_dir, name):
  p = subprocess.run([RUNNER, check], cwd=wt, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                     universal_newlines=True, timeout=1800)
  safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", "%s-%s" % (name, check))
  with open(os.path.join(log_dir, safe + ".log"), "w") as f:
    f.write(p.stdout)
  return p.returncode


def cell(code):
  return "pass" if code == 0 else "**FAIL**" if code == 1 else "env(%d)" % code


def main(extra):
  repo = git("rev-parse", "--show-toplevel", cwd=os.getcwd()).strip()
  if not os.path.exists(os.path.join(repo, PARSER)):
    raise SystemExit("run from the task's workspace repo")
  only = set(filter(None, os.environ.get("EVALFW_AUDIT_ONLY", "").split(",")))
  log_dir = tempfile.mkdtemp(prefix="evalfw-audit-logs-", dir=os.path.expanduser("~/eval_workspaces"))
  tmp = tempfile.mkdtemp(prefix=".evalfw-audit-", dir=os.path.expanduser("~/eval_workspaces"))
  wt = os.path.join(tmp, "wt")
  git("worktree", "add", "--detach", wt, "HEAD", cwd=repo)
  try:
    read = lambda: {p: open(os.path.join(wt, p)).read() for p in MAIN_FILES}
    base = read()
    git("apply", "--exclude=*/src/test/*", os.path.join(TASK, "reference.patch"), cwd=wt)
    ref = read()
    git("checkout", "--", ".", cwd=wt)

    variants = [("baseline (no change)", "wrong", {}), ("reference", "valid", ref)]
    variants += [(n, "wrong", f(base, ref)) for n, f in WRONG.items()]
    variants += [(n, "valid", f(base, ref)) for n, f in VALID.items()]
    for patch in extra:
      variants.append((os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(patch)))), "valid",
                       os.path.abspath(patch)))

    names = [c for c, _ in CHECKS]
    print("| Variant | Expect | " + " | ".join(names) + " | Audit |")
    print("|---|---|" + "---|" * len(names) + "---|")
    problems = 0
    for name, kind, files in variants:
      if only and name not in only and name.split(" ")[0] not in only:
        continue
      git("checkout", "--", ".", cwd=wt)
      git("clean", "-fdq", cwd=wt)
      if isinstance(files, str):
        p = subprocess.run(["git", "apply", "--exclude=*/src/test/*", files], cwd=wt,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if p.returncode:
          print("skipping %s: %s" % (name, p.stderr.strip()))
          continue
      else:
        for path, text in files.items():
          with open(os.path.join(wt, path), "w") as f:
            f.write(text)
      res = [run(wt, c, log_dir, name) for _, c in CHECKS]
      failed = any(r != 0 for r in res)
      good = failed if kind == "wrong" else not failed
      problems += not good
      verdict = "OK" if good else ("TOO LENIENT: no check rejects it" if kind == "wrong"
                                   else "TOO STRICT: rejects a valid change")
      print("| %s | %s | %s | %s |" % (name, "reject" if kind == "wrong" else "accept",
                                       " | ".join(cell(r) for r in res), verdict))
      sys.stdout.flush()
    print("\n%d problem(s); check logs in %s" % (problems, log_dir))
    return 1 if problems else 0
  finally:
    subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=repo,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
