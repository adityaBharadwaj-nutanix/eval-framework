#!/usr/bin/env python3
"""Audit the hidden checks (UTBoost-style): are they strict enough, and not over-specific?

Run from the task's workspace repo (pre-fix commit):
    /bin/python3.11 <task>/audit/audit_checks.py [extra_patch ...]

Each variant is built from a copy of anonymize_output.py:
  - wrong variants are plausible but incorrect fixes; at least one check must FAIL each of them.
  - valid variants are correct fixes written differently; every check must PASS them.
Extra patches given on the command line (e.g. executor patches from past runs) are treated as valid.
No model is called.
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
TASK = os.path.dirname(HERE)
# EVALFW_AUDIT_CHECK=<path> audits another revision of the check (e.g. one saved in a run's verify/).
CHECK = os.environ.get("EVALFW_AUDIT_CHECK") or os.path.join(TASK, "verify", "check_anonymizer.py")
SRC = "serviceability_lib/serviceability/py/serviceability/lib/anonymize_output.py"
CHECKS = ["literals", "cluster_name", "pc", "pathological", "existing"]


def sub(text, old, new, count=1):
  if text.count(old) < count:
    raise SystemExit("mutation anchor not found: %r" % old)
  return text.replace(old, new)


def unescape(names):
  def mutate(t):
    for n in names:
      t = sub(t, "config[re.escape(str(%s[i]))]" % n, "config[str(%s[i])]" % n)
    return t
  return mutate


WRONG = {
    # Escapes every key, so the hand-written patterns (password: [^\s]+, IP_REGEX, ...) stop working.
    "escape_all_keys": lambda t: sub(sub(t, "compiled = re.compile(regex)", "compiled = re.compile(re.escape(regex))"),
                                     "combined_regex_list.append(regex)", "combined_regex_list.append(re.escape(regex))"),
    # Fixes only the VM names (the most visible symptom).
    "vm_names_only": unescape(["pds", "container_names", "sp_names", "cvm_host_names", "host_names"]),
    # Avoids the blow-up by not masking names that contain '|' at all.
    "skip_pipe_names": lambda t: sub(t, '          config[re.escape(str(vm_names[i]))] = "VM" + str(i)',
                                     '          if "|" in str(vm_names[i]):\n            continue\n'
                                     '          config[re.escape(str(vm_names[i]))] = "VM" + str(i)'),
    "cluster_name_not_escaped": lambda t: sub(t, "re.escape(str(utils.cluster_name()))", "str(utils.cluster_name())"),
    "pc_names_not_escaped": lambda t: sub(t, "config[re.escape(unanon_regex)]", "config[unanon_regex]"),
}

VALID = {
    # Escape the PE names where get_pc_config() reads them from IDF instead of where they are merged.
    "pc_escape_inside_get_pc_config": lambda t: sub(sub(t, "config[re.escape(unanon_regex)]", "config[unanon_regex]"),
                                                    'anon_config[cluster_name] = "#### %s" % cluster_id',
                                                    'anon_config[re.escape(cluster_name)] = "#### %s" % cluster_id'),
}


def git(*args, cwd):
  return subprocess.run(["git"] + list(args), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        universal_newlines=True)


def run_checks(root):
  out = {}
  for c in CHECKS:
    p = subprocess.run([sys.executable, CHECK, c], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       universal_newlines=True, timeout=120)
    out[c] = p.returncode
  return out


def main(extra):
  if not os.path.exists(SRC):
    raise SystemExit("run from the task's workspace repo root")
  tmp = tempfile.mkdtemp(prefix="evalfw-audit-")
  try:
    base = os.path.join(tmp, "base")
    os.makedirs(os.path.dirname(os.path.join(base, SRC)))
    shutil.copy(SRC, os.path.join(base, SRC))
    ref = os.path.join(tmp, "reference")
    shutil.copytree(base, ref)
    p = git("apply", "--include=" + SRC, os.path.join(TASK, "reference.patch"), cwd=ref)
    if p.returncode:
      raise SystemExit("reference.patch does not apply: " + p.stderr)
    fixed = open(os.path.join(ref, SRC)).read()

    variants = [("baseline (no change)", "wrong", base), ("reference", "valid", ref)]
    for kind, table in (("wrong", WRONG), ("valid", VALID)):
      for name, mutate in table.items():
        d = os.path.join(tmp, name)
        os.makedirs(os.path.dirname(os.path.join(d, SRC)))
        with open(os.path.join(d, SRC), "w") as f:
          f.write(mutate(fixed))
        variants.append((name, kind, d))
    for patch in extra:
      d = os.path.join(tmp, "extra%d" % len(variants))
      shutil.copytree(base, d)
      p = git("apply", "--include=" + SRC, os.path.abspath(patch), cwd=d)
      if p.returncode:
        print("skipping %s: %s" % (patch, p.stderr.strip()))
        continue
      variants.append((os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(patch)))) or patch,
                       "valid", d))

    print("| Variant | Expect | " + " | ".join(CHECKS) + " | Audit |")
    print("|---|---|" + "---|" * len(CHECKS) + "---|")
    problems = 0
    for name, kind, d in variants:
      res = run_checks(d)
      failed = [c for c in CHECKS if res[c] != 0]
      ok = bool(failed) if kind == "wrong" else not failed
      problems += not ok
      cells = " | ".join("pass" if res[c] == 0 else "**FAIL**" if res[c] == 1 else "env(%d)" % res[c] for c in CHECKS)
      verdict = "OK" if ok else ("TOO LENIENT: no check rejects it" if kind == "wrong"
                                 else "TOO STRICT: rejects a valid fix")
      print("| %s | %s | %s | %s |" % (name, "reject" if kind == "wrong" else "accept", cells, verdict))
    print("\n%d problem(s)" % problems)
    return 1 if problems else 0
  finally:
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
