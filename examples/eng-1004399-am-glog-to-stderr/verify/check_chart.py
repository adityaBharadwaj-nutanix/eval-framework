#!/usr/bin/env python3
"""Hidden checks for the ENG-1004399 Alert Manager logging task (never shown to the executor).

Usage, from the serviceability repo root:
    /bin/python3 check_chart.py renders|lint|glog_stderr|no_glog_sidecars|kept_sidecars|startup_script

Renders the Helm chart with `helm template` and asserts on the manifests, so any implementation that
produces the right pod spec passes. Needs `helm` and PyYAML (/bin/python3 has it). Python 3.6 compatible.
Exit 0 = met, 1 = not met, 127 = environment problem.
"""
import re
import shutil
import subprocess
import sys

CHART = "serviceability_server/alerts/manager/package/helm-chart"
STARTUP = "serviceability_server/alerts/manager/create_alert_manager_dockerfile.sh"
LOG_DIR = "/home/nutanix/data/logs"
GLOG_FILE = re.compile(r"alert_manager\.(INFO|WARNING|ERROR)\b")
SET = ["--set", "image.tag=evalfw-test"]

try:
  import yaml
except ImportError:
  print("PyYAML is not installed for %s" % sys.executable)
  sys.exit(127)


def helm(*args):
  if not shutil.which("helm"):
    print("helm is not on PATH")
    sys.exit(127)
  return subprocess.run(["helm"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        universal_newlines=True, timeout=120)


def render():
  p = helm("template", "am", CHART, *SET)
  if p.returncode != 0:
    raise SystemExit("helm template failed:\n" + p.stderr[-1500:])
  return [d for d in yaml.safe_load_all(p.stdout) if d]


def pod(docs):
  deployments = [d for d in docs if d.get("kind") in ("Deployment", "StatefulSet")]
  if len(deployments) != 1:
    raise SystemExit("expected one Deployment/StatefulSet, found %d" % len(deployments))
  return deployments[0]["spec"]["template"]["spec"]


def gflags(docs):
  for d in docs:
    if d.get("kind") == "ConfigMap":
      for key, value in (d.get("data") or {}).items():
        if key.endswith(".gflags"):
          return [l.strip() for l in str(value).splitlines() if l.strip()]
  raise SystemExit("no ConfigMap with a *.gflags key")


def script(container):
  return "\n".join(str(x) for x in (container.get("command") or []) + (container.get("args") or []))


def check_renders():
  render()
  return []


def check_lint():
  p = helm("lint", CHART, *SET)
  return [] if p.returncode == 0 else ["helm lint failed:\n" + (p.stdout + p.stderr)[-1500:]]


def check_glog_stderr():
  # glog must write to stderr only (no .INFO/.WARNING/.ERROR files): --logtostderr, not --alsologtostderr.
  flags = gflags(render())
  on = [f for f in flags if re.match(r"^--logtostderr(=(true|1|yes))?$", f, re.I)]
  off = [f for f in flags if re.match(r"^--(no)?logtostderr=(false|0|no)$|^--nologtostderr$", f, re.I)]
  if on and not off:
    return []
  return ["glog is not configured to log only to stderr; logging flags: %s"
          % [f for f in flags if "log" in f.lower()]]


def check_no_glog_sidecars():
  spec = pod(render())
  bad = [c["name"] for c in spec.get("containers", []) + spec.get("initContainers", [])
         if c["name"] != "alert-manager" and GLOG_FILE.search(script(c))]
  return ["containers still tail/prune glog files: %s" % bad] if bad else []


def check_kept_sidecars():
  # The access log and audit log still need their file-tailing sidecars (see the prompt).
  spec = pod(render())
  containers = spec.get("containers", [])
  failures = []
  for name, path in (("access log", LOG_DIR + "/alert_manager_access_log.out"),
                     ("audit log", LOG_DIR + "/consolidated_audit.log")):
    tails = [c for c in containers if c["name"] != "alert-manager"
             and re.search(r"tail\b[^\n]*-F[^\n]*" + re.escape(path), script(c))]
    if not tails:
      failures.append("no sidecar tails the %s (%s)" % (name, path))
    elif not any(m.get("mountPath") == LOG_DIR for c in tails for m in c.get("volumeMounts", [])):
      failures.append("the %s sidecar does not mount %s" % (name, LOG_DIR))
  audit = [c for c in containers if "consolidated_audit.log" in script(c) and c["name"] != "alert-manager"]
  if audit and not any("logrotate" in script(c) for c in audit):
    failures.append("the audit log sidecar no longer rotates the file (logrotate)")
  main = [c for c in containers if c["name"] == "alert-manager"]
  if not main or not any(m.get("mountPath") == LOG_DIR for m in main[0].get("volumeMounts", [])):
    failures.append("the alert-manager container no longer mounts %s" % LOG_DIR)
  flags = gflags(render())
  for flag in ("--audit_log_file=%s/consolidated_audit.log" % LOG_DIR,
               "--alert_manager_access_log_file=alert_manager_access_log.out"):
    if flag not in flags:
      failures.append("gflag %s is missing" % flag)
  return failures


def check_startup_script():
  # The image must still point NUTANIX_LOG_DIR at the flat, sidecar-shared directory.
  text = open(STARTUP).read()
  if re.search(r"^\s*export NUTANIX_LOG_DIR=%s\s*$" % re.escape(LOG_DIR), text, re.M):
    return []
  return ["%s no longer exports NUTANIX_LOG_DIR=%s" % (STARTUP, LOG_DIR)]


CHECKS = {"renders": check_renders, "lint": check_lint, "glog_stderr": check_glog_stderr,
          "no_glog_sidecars": check_no_glog_sidecars, "kept_sidecars": check_kept_sidecars,
          "startup_script": check_startup_script}


def main(which):
  try:
    failures = CHECKS[which]()
  except SystemExit as e:
    if isinstance(e.code, int):
      raise
    print("%s: %s" % (which, e.code))
    return 1
  if failures:
    print("%s:\n  %s" % (which, "\n  ".join(failures)))
    return 1
  print("%s: ok" % which)
  return 0


if __name__ == "__main__":
  if len(sys.argv) != 2 or sys.argv[1] not in CHECKS:
    print("usage: check_chart.py %s" % "|".join(CHECKS))
    sys.exit(2)
  sys.exit(main(sys.argv[1]))
