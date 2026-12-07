#!/usr/bin/env python3
"""Hidden checks for the fizzbuzz task (never shown to the executor).

Usage, from the workspace directory:  python3 check_fizzbuzz.py exists|n15|other|invalid
Exit 0 = the requirement is met. Compatible with Python 3.6 (the host's python3).
"""
import subprocess
import sys


def expected(n):
    out = []
    for i in range(1, n + 1):
        out.append("FizzBuzz" if i % 15 == 0 else "Fizz" if i % 3 == 0 else "Buzz" if i % 5 == 0 else str(i))
    return out


def run(args):
    return subprocess.run(["python3", "fizzbuzz.py"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, timeout=30)


def lines(text):
    return [line.rstrip() for line in text.strip("\n").splitlines()]


def check_output(n):
    p = run([str(n)])
    if p.returncode != 0:
        return "N={}: exit {} (stderr: {!r})".format(n, p.returncode, p.stderr[-300:])
    got, want = lines(p.stdout), expected(n)
    if got != want:
        for i, (g, w) in enumerate(zip(got, want), 1):
            if g != w:
                return "N={}: line {} is {!r}, expected {!r}".format(n, i, g, w)
        return "N={}: got {} lines, expected {}".format(n, len(got), len(want))
    return None


def main(which):
    failures = []
    if which == "exists":
        p = run(["1"])
        if p.returncode != 0:
            failures.append("`python3 fizzbuzz.py 1` exited {}: {!r}".format(p.returncode, p.stderr[-300:]))
    elif which == "n15":
        failures.append(check_output(15))
    elif which == "other":
        failures += [check_output(n) for n in (1, 3, 5, 30, 100)]
    elif which == "invalid":
        # Without a working program every invalid call "fails" too; require valid input to work first,
        # otherwise this check would pass on an empty workspace.
        ok = run(["3"])
        if ok.returncode != 0 or lines(ok.stdout) != expected(3):
            failures.append("`python3 fizzbuzz.py 3` does not work, so error handling cannot be assessed")
            args_list = []
        else:
            args_list = ([], ["abc"], ["1.5"], ["-3"])
        for args in args_list:
            p = run(args)
            label = " ".join(args) or "(no argument)"
            if p.returncode == 0:
                failures.append("{}: exit 0, expected non-zero".format(label))
            if "Traceback" in p.stderr:
                failures.append("{}: printed a traceback".format(label))
            if not p.stderr.strip():
                failures.append("{}: no error message on stderr".format(label))
    else:
        print("unknown check {!r}".format(which))
        return 2
    failures = [f for f in failures if f]
    for f in failures:
        print("FAIL: " + f)
    if not failures:
        print("OK: " + which)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
