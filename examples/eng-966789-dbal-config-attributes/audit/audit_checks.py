#!/usr/bin/env python3
"""Audit the hidden checks (UTBoost-style): are they strict enough, and not over-specific?

Run from the task's workspace repo (pre-change commit):
    /bin/python3.11 <task>/audit/audit_checks.py [extra_patch ...]

Uses one temporary git worktree; each variant swaps in a version of graphql_utils.py:
  - wrong variants are plausible but incorrect changes; at least one check must FAIL each of them.
  - valid variants are correct changes written differently; every check must PASS them.
Extra patches given on the command line (e.g. executor patches from past runs) are treated as valid.
The `merged_tests` column runs the merged change's own unit tests for information only: it shows why
they are not used as a check. No model is called; each check starts an el9 build container.
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
TASK = os.path.dirname(HERE)
RUNNER = os.path.join(TASK, "verify", "run_repo_tests.sh")
SRC = "serviceability_lib/util/py/util/ncc/data_access/graphql_utils.py"
CHECKS = [("query", "test_config_query.py"), ("parse", "test_config_parse.py"),
          ("existing", "graphql_utils_test_base.py")]
INFO = [("merged_tests", "graphql_utils_test_merged.py")]

BARE_IN_HELPER = ('  if column in DBAL_CONFIG_ATTRIBUTE_COLUMNS:\n'
                  '    log.DEBUG(lambda: f"column_str: {column} (bare config attribute)")\n'
                  '    return column\n')
FLAT_IN_APPEND = ('  is_flat_value = (is_last_value_query or\n'
                  '                   metric_name in DBAL_CONFIG_ATTRIBUTE_COLUMNS)\n')
COLUMNS_JOIN = "    get_column_str_with_operation(column['column'], operation_dict)\n"
RAW_RESULTS_CALL = ("      append_metric_data_list(metric_data, metric_data_list,\n"
                    "                               is_last_value_query)\n")


def sub(text, old, new):
  if old not in text:
    raise SystemExit("mutation anchor not found: %r" % old)
  return text.replace(old, new, 1)


WRONG = {
    "query_side_only": lambda t: sub(t, FLAT_IN_APPEND, "  is_flat_value = is_last_value_query\n"),
    "response_side_only": lambda t: sub(t, BARE_IN_HELPER, ""),
    "ncm_project_id_only": lambda t: sub(t, '    "source_project_id",\n    "shared_project_id_list",\n'
                                            '    "shared_across_account",\n', ""),
    # Treats every column queried with LAST as a bare attribute.
    "LAST_means_bare": lambda t: sub(t, "  if column in DBAL_CONFIG_ATTRIBUTE_COLUMNS:\n",
                                     '  if column in DBAL_CONFIG_ATTRIBUTE_COLUMNS or '
                                     'operation_dict.get(column) == "LAST":\n'),
}

VALID = {
    # Bare fields emitted by convert_to_graphql_query() instead of get_column_str_with_operation().
    "bare_in_convert_to_graphql_query": lambda t: sub(sub(t, BARE_IN_HELPER, ""), COLUMNS_JOIN,
        "    (column['column'] if column['column'] in DBAL_CONFIG_ATTRIBUTE_COLUMNS\n"
        "     else get_column_str_with_operation(column['column'], operation_dict))\n"),
    # Flat values handled one level up, in append_raw_results_list().
    "flat_in_append_raw_results_list": lambda t: sub(sub(t, FLAT_IN_APPEND,
        "  is_flat_value = is_last_value_query\n"), RAW_RESULTS_CALL,
        "      append_metric_data_list(metric_data, metric_data_list,\n"
        "                               is_last_value_query or\n"
        "                               metric_data[0] in DBAL_CONFIG_ATTRIBUTE_COLUMNS)\n"),
}


def git(*args, cwd):
  p = subprocess.run(["git"] + list(args), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     universal_newlines=True)
  if p.returncode:
    raise SystemExit("git %s failed: %s" % (" ".join(args), p.stderr))
  return p.stdout


def run(wt, test_file):
  p = subprocess.run([RUNNER, test_file], cwd=wt, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                     universal_newlines=True, timeout=900)
  return p.returncode


def cell(code):
  return "pass" if code == 0 else "**FAIL**" if code == 1 else "env(%d)" % code


def main(extra):
  repo = git("rev-parse", "--show-toplevel", cwd=os.getcwd()).strip()
  if not os.path.exists(os.path.join(repo, SRC)):
    raise SystemExit("run from the task's workspace repo")
  tmp = tempfile.mkdtemp(prefix="evalfw-audit-")
  wt = os.path.join(tmp, "wt")
  git("worktree", "add", "--detach", wt, "HEAD", cwd=repo)
  try:
    target = os.path.join(wt, SRC)
    base = open(target).read()
    git("apply", "--include=" + SRC, os.path.join(TASK, "reference.patch"), cwd=wt)
    fixed = open(target).read()
    variants = [("baseline (no change)", "wrong", base), ("reference", "valid", fixed)]
    variants += [(n, "wrong", m(fixed)) for n, m in WRONG.items()]
    variants += [(n, "valid", m(fixed)) for n, m in VALID.items()]
    for patch in extra:
      with open(target, "w") as f:
        f.write(base)
      p = subprocess.run(["git", "apply", "--include=" + SRC, os.path.abspath(patch)], cwd=wt,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
      if p.returncode:
        print("skipping %s: %s" % (patch, p.stderr.strip()))
        continue
      variants.append((os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(patch)))), "valid",
                       open(target).read()))

    names = [c for c, _ in CHECKS] + ["(%s)" % c for c, _ in INFO]
    print("| Variant | Expect | " + " | ".join(names) + " | Audit |")
    print("|---|---|" + "---|" * len(names) + "---|")
    problems = 0
    for name, kind, text in variants:
      with open(target, "w") as f:
        f.write(text)
      res = [run(wt, f) for _, f in CHECKS]
      info = [run(wt, f) for _, f in INFO]
      failed = any(r != 0 for r in res)
      good = failed if kind == "wrong" else not failed
      problems += not good
      verdict = "OK" if good else ("TOO LENIENT: no check rejects it" if kind == "wrong"
                                   else "TOO STRICT: rejects a valid change")
      print("| %s | %s | %s | %s |" % (name, "reject" if kind == "wrong" else "accept",
                                       " | ".join(cell(r) for r in res + info), verdict))
      sys.stdout.flush()
    print("\n%d problem(s)" % problems)
    return 1 if problems else 0
  finally:
    subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=repo,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
