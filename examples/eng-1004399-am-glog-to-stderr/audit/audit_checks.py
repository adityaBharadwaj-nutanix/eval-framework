#!/usr/bin/env python3
"""Audit the hidden checks (UTBoost-style): are they strict enough, and not over-specific?

Run from the task's workspace repo (pre-change commit):
    /bin/python3 <task>/audit/audit_checks.py [extra_patch ...]

Each variant is a copy of the Helm chart and the image startup script:
  - wrong variants are plausible but incorrect changes; at least one check must FAIL each of them.
  - valid variants are correct changes written differently; every check must PASS them.
Extra patches given on the command line (e.g. executor patches from past runs) are treated as valid.
No model is called. Python 3.6 compatible.
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
TASK = os.path.dirname(HERE)
CHECK = os.environ.get("EVALFW_AUDIT_CHECK") or os.path.join(TASK, "verify", "check_chart.py")
CHART = "serviceability_server/alerts/manager/package/helm-chart"
STARTUP = "serviceability_server/alerts/manager/create_alert_manager_dockerfile.sh"
CONFIGMAP = CHART + "/templates/configmap.yaml"
VALUES = CHART + "/values.yaml"
CHECKS = ["renders", "lint", "glog_stderr", "no_glog_sidecars", "kept_sidecars", "startup_script"]
FLAG = "    --logtostderr={{ .Values.gflags.logToStderr }}\n"
GLOG_ENTRIES = """    - name: alert-manager-info
      path: /home/nutanix/data/logs/alert_manager.INFO
      rotatedPattern: "alert_manager.*.INFO.*"
    - name: alert-manager-error
      path: /home/nutanix/data/logs/alert_manager.ERROR
      rotatedPattern: "alert_manager.*.ERROR.*"
    - name: alert-manager-warning
      path: /home/nutanix/data/logs/alert_manager.WARNING
      rotatedPattern: "alert_manager.*.WARNING.*"
"""


def edit(path, old, new):
  def mutate(root):
    p = os.path.join(root, path)
    text = open(p).read()
    if old not in text:
      raise SystemExit("mutation anchor not found in %s: %r" % (path, old))
    with open(p, "w") as f:
      f.write(text.replace(old, new, 1))
  return mutate


def both(*mutations):
  def mutate(root):
    for m in mutations:
      m(root)
  return mutate


WRONG = {
    # glog still writes .INFO/.WARNING/.ERROR files into the emptyDir, and nothing prunes them now.
    "alsologtostderr": edit(CONFIGMAP, FLAG, "    --alsologtostderr=true\n"),
    # Removes the sidecars without sending glog to stderr: glog is lost on every pod restart.
    "sidecars_removed_only": edit(CONFIGMAP, FLAG, ""),
    # Adds the flag but keeps the now-useless glog sidecars.
    "flag_only_keep_sidecars": edit(VALUES, "  logFiles:\n", "  logFiles:\n" + GLOG_ENTRIES),
    # Turns every log sidecar off, losing the access and audit logs.
    "all_sidecars_disabled": edit(VALUES, "  sidecars:\n    enabled: true", "  sidecars:\n    enabled: false"),
    # Drops the flat log directory the remaining sidecars depend on.
    "log_dir_export_removed": edit(STARTUP, "export NUTANIX_LOG_DIR=/home/nutanix/data/logs\n", ""),
}

VALID = {
    # Hard-codes the flag instead of adding a values knob (the judge grades the knob separately).
    "flag_hardcoded": edit(CONFIGMAP, FLAG, "    --logtostderr=true\n"),
    # Bare boolean gflag.
    "flag_bare": edit(CONFIGMAP, FLAG, "    --logtostderr\n"),
}


def run_checks(root):
  out = {}
  for c in CHECKS:
    p = subprocess.run([sys.executable, CHECK, c], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       universal_newlines=True, timeout=180)
    out[c] = p.returncode
  return out


def copy_tree(dest):
  shutil.copytree(CHART, os.path.join(dest, CHART))
  shutil.copy(STARTUP, os.path.join(dest, STARTUP))


def apply(patch, root):
  p = subprocess.run(["git", "apply", "--include=%s/*" % CHART, "--include=" + STARTUP, os.path.abspath(patch)],
                     cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
  return p.returncode == 0, p.stderr.strip()


def main(extra):
  if not (os.path.isdir(CHART) and os.path.exists(STARTUP)):
    raise SystemExit("run from the task's workspace repo root")
  tmp = tempfile.mkdtemp(prefix="evalfw-audit-")
  try:
    base = os.path.join(tmp, "base")
    copy_tree(base)
    ref = os.path.join(tmp, "reference")
    shutil.copytree(base, ref)
    ok, err = apply(os.path.join(TASK, "reference.patch"), ref)
    if not ok:
      raise SystemExit("reference.patch does not apply: " + err)
    variants = [("baseline (no change)", "wrong", base), ("reference", "valid", ref)]
    for kind, table in (("wrong", WRONG), ("valid", VALID)):
      for name, mutate in table.items():
        d = os.path.join(tmp, name)
        shutil.copytree(ref, d)
        mutate(d)
        variants.append((name, kind, d))
    for i, patch in enumerate(extra):
      d = os.path.join(tmp, "extra%d" % i)
      shutil.copytree(base, d)
      ok, err = apply(patch, d)
      if not ok:
        print("skipping %s: %s" % (patch, err))
        continue
      variants.append((os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(patch)))), "valid", d))

    print("| Variant | Expect | " + " | ".join(CHECKS) + " | Audit |")
    print("|---|---|" + "---|" * len(CHECKS) + "---|")
    problems = 0
    for name, kind, d in variants:
      res = run_checks(d)
      failed = [c for c in CHECKS if res[c] != 0]
      good = bool(failed) if kind == "wrong" else not failed
      problems += not good
      cells = " | ".join("pass" if res[c] == 0 else "**FAIL**" if res[c] == 1 else "env(%d)" % res[c] for c in CHECKS)
      verdict = "OK" if good else ("TOO LENIENT: no check rejects it" if kind == "wrong"
                                   else "TOO STRICT: rejects a valid change")
      print("| %s | %s | %s | %s |" % (name, "reject" if kind == "wrong" else "accept", cells, verdict))
    print("\n%d problem(s)" % problems)
    return 1 if problems else 0
  finally:
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
