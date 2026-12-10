"""Filesystem sandbox for the executor, using bubblewrap (``bwrap``).

Inside the sandbox the executor sees the host filesystem read-only, an empty
``$HOME``, a private ``/tmp`` and its own process tree. Only these paths are
bound back in: the run's clone of the workspace, the harness's install and state directories, toolchains on
``PATH`` that live under ``$HOME``, common build caches, and any paths the
user adds (``--sandbox-rw`` / ``--sandbox-ro``, ``$EVALFW_SANDBOX_RW`` /
``$EVALFW_SANDBOX_RO``).

Anything not bound does not exist for the agent: run outputs (rubrics,
``verify/``, earlier runs' evidence), task directories, the source repo,
other runs' clones, and
earlier agents' state (``~/.cursor/sdk-agent-store`` holds earlier *judge*
conversations, which quote the rubric).

The environment is filtered too: only allowlisted variables (``DEFAULT_ENV``,
the harness's own, and ``--sandbox-env`` / ``$EVALFW_SANDBOX_ENV``) reach the
agent, so tokens and passwords in your shell (``GIT_TOKEN``, ``SSHPASS``, ...)
do not. A name that looks secret (``SECRET_NAME``) passes only when it is
listed exactly, never through a pattern such as ``OPENCODE_*``. The filter
runs in the wrapper script before bwrap starts, so values never appear on a
command line.

Not covered:
- the network stays open (the agent needs its model API), so an agent could
  still fetch a fix from a source that needs no login (``evalfw.leakscan``
  flags such commands);
- the kernel is shared. This keeps a curious agent away from the answers; it
  is not a boundary against hostile code.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

ISOLATION_MODES = ("bwrap", "none")
DEFAULT_ISOLATION = "bwrap"

RW_ENV = "EVALFW_SANDBOX_RW"
RO_ENV = "EVALFW_SANDBOX_RO"

# Bound only if they exist. Git identity and user-installed Python packages...
DEFAULT_RO = ("~/.gitconfig", "~/.config/git", "~/.local/lib")
# ...and build caches, which tools write to.
DEFAULT_RW = ("~/.m2", "~/.gradle", "~/.npm", "~/.cache/pip", "~/.cache/go-build", "~/go/pkg")

ENV_ENV = "EVALFW_SANDBOX_ENV"
# Variables the executor keeps: names, or patterns with ``*``. Everything else is unset.
DEFAULT_ENV = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TZ", "LANG", "LANGUAGE", "LC_*", "COLUMNS", "LINES",
    "TMPDIR", "TMP", "TEMP", "XDG_*", "HOSTNAME",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "NODE_TLS_REJECT_UNAUTHORIZED",
    "JAVA_HOME", "JDK_HOME", "MAVEN_HOME", "M2_HOME", "MAVEN_OPTS", "GRADLE_HOME", "GRADLE_USER_HOME",
    "GOPATH", "GOROOT", "GOPROXY", "GOFLAGS", "GOPRIVATE", "GONOPROXY", "GONOSUMDB", "GOSUMDB", "GOCACHE",
    "GOMODCACHE", "CARGO_HOME", "RUSTUP_HOME", "NVM_DIR", "NODE_PATH", "PYENV_ROOT",
)
# Names matched by a pattern are dropped when they look like credentials.
SECRET_NAME = re.compile(r"PASS|TOKEN|SECRET|KEY|CRED|AUTH|COOKIE|SESSION", re.I)
_ENV_ENTRY = re.compile(r"^[A-Za-z_*][A-Za-z0-9_*]*$")


def env_from_env(name: str = ENV_ENV) -> list[str]:
    return [e for e in re.split(r"[\s,:]+", os.environ.get(name, "")) if e]


def check_env_names(names: Iterable[str]) -> tuple[str, ...]:
    out = tuple(dict.fromkeys(n.strip() for n in names if n.strip()))
    bad = [n for n in out if not _ENV_ENTRY.match(n)]
    if bad:
        raise SandboxError(f"invalid environment variable name(s) for the sandbox: {', '.join(bad)}")
    return out


def env_allowed(name: str, keep: Iterable[str]) -> bool:
    """Would the sandbox pass ``name`` through? (Mirrors the wrapper's shell filter.)"""
    keep = tuple(keep)
    if name in keep:
        return True
    return not SECRET_NAME.search(name) and any(re.fullmatch(_glob_re(k), name) for k in keep if "*" in k)


def _glob_re(pattern: str) -> str:
    return ".*".join(re.escape(part) for part in pattern.split("*"))


# A failed bwrap reports this on stderr; checked so callers can tell "bwrap
# broke" from "the command inside failed".
_PROBE = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid", "true"]


class SandboxError(Exception):
    pass


def check_available() -> str:
    """Return the bwrap path, or raise SandboxError explaining why it cannot be used."""
    exe = shutil.which("bwrap")
    hint = "install bubblewrap, or pass --isolation none (the executor can then read the rubric and hidden files)"
    if not exe:
        raise SandboxError(f"bwrap not found on PATH; {hint}")
    try:
        cp = subprocess.run([exe, *_PROBE], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SandboxError(f"bwrap failed to start: {e}; {hint}") from None
    if cp.returncode != 0:
        raise SandboxError(
            f"bwrap cannot create a sandbox here ({cp.stderr.strip() or f'exit {cp.returncode}'}). "
            f"Unprivileged user namespaces may be disabled (sysctl user.max_user_namespaces); {hint}"
        )
    return exe


def _real(p: Path | str) -> Path:
    return Path(os.path.realpath(os.path.expanduser(str(p))))


def _within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def paths_from_env(name: str) -> list[Path]:
    raw = os.environ.get(name, "")
    return [_real(p) for p in raw.split(os.pathsep) if p.strip()]


def path_tool_roots(home: Path, env_path: str | None = None) -> list[Path]:
    """Install roots of ``PATH`` entries under ``home``, so the user's tools keep working.

    ``~/x/apache-maven/bin`` -> ``~/x/apache-maven`` (tools need their lib/
    next to bin/). Entries directly in ``$HOME`` or ``~/.local`` bind only the
    ``bin`` directory itself, never the whole home or ``~/.local``.
    """
    home = _real(home)
    shallow = {home, home / ".local"}
    roots: list[Path] = []
    for entry in (env_path if env_path is not None else os.environ.get("PATH", "")).split(os.pathsep):
        if not entry:
            continue
        p = _real(entry)
        if not p.is_dir() or not _within(p, home) or p == home:
            continue
        root = p.parent if p.name == "bin" and p.parent not in shallow else p
        if root not in roots:
            roots.append(root)
    return roots


@dataclass(frozen=True)
class Sandbox:
    """What the executor may see. Paths are bound at the same location inside."""

    scratch: Path  # host directory, bound read-write: wrapper scripts and a shared TMPDIR
    rw: tuple[Path, ...] = ()
    ro: tuple[Path, ...] = ()
    hide: tuple[Path, ...] = ()  # masked even outside $HOME (run outputs, task dir, ...)
    home: Path = field(default_factory=lambda: _real("~"))
    bwrap: str = "bwrap"
    skipped: tuple[str, ...] = ()  # bind candidates dropped because they would expose a hidden path
    env: tuple[str, ...] = DEFAULT_ENV  # variables passed through (names or * patterns)

    @classmethod
    def build(
        cls,
        *,
        scratch: Path,
        rw: Iterable[Path] = (),
        ro: Iterable[Path] = (),
        hide: Iterable[Path] = (),
        home: Path | None = None,
        bwrap: str = "bwrap",
        env: Iterable[str] = (),
    ) -> "Sandbox":
        """Resolve paths, drop missing ones, and refuse binds that would re-expose a hidden path."""
        home = _real(home or "~")
        hidden = tuple(dict.fromkeys(_real(h) for h in hide))
        skipped: list[str] = []

        def keep(paths: Iterable[Path]) -> tuple[Path, ...]:
            out: list[Path] = []
            for raw in paths:
                p = _real(raw)
                if not p.exists() or p in out:
                    continue
                leak = next((h for h in hidden if _within(h, p)), None)
                if leak is not None or p in (home, Path("/")):
                    skipped.append(f"{p} (contains {leak or 'the home directory'})")
                    continue
                out.append(p)
            return tuple(out)

        sb = cls(scratch=_real(scratch), rw=keep(rw), ro=keep(ro), hide=hidden, home=home, bwrap=bwrap,
                 env=check_env_names((*DEFAULT_ENV, *env)))
        return replace(sb, skipped=tuple(skipped))

    def extended(self, *, rw: Iterable[Path] = (), ro: Iterable[Path] = (), env: Iterable[str] = ()) -> "Sandbox":
        """Add harness-specific paths (same leak checks as ``build``) and environment variables."""
        more = Sandbox.build(scratch=self.scratch, rw=rw, ro=ro, hide=self.hide, home=self.home, bwrap=self.bwrap)
        return replace(
            self,
            rw=tuple(dict.fromkeys(self.rw + more.rw)),
            ro=tuple(dict.fromkeys(self.ro + more.ro)),
            skipped=self.skipped + more.skipped,
            env=check_env_names((*self.env, *env)),
        )

    @property
    def tmpdir(self) -> Path:
        """A temp directory visible at the same path inside and outside the sandbox."""
        d = self.scratch / "tmp"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def argv(self, *, chdir: Path | None = None, env: dict[str, str] | None = None) -> list[str]:
        """The bwrap command prefix; append the program and its arguments."""
        self.scratch.mkdir(parents=True, exist_ok=True)
        a = [self.bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
             "--tmpfs", "/tmp", "--tmpfs", "/var/tmp", "--tmpfs", str(self.home)]
        # Masks first, binds after: a later mount shows through an earlier one.
        for h in self.hide:
            if _within(h, self.home) or _within(h, Path("/tmp")) or not h.exists():
                continue  # already masked, or nothing to hide
            a += ["--tmpfs", str(h)] if h.is_dir() else ["--ro-bind", "/dev/null", str(h)]
        binds = [(p, "--ro-bind") for p in self.ro] + [(p, "--bind") for p in (*self.rw, self.scratch)]
        for p, flag in sorted(binds, key=lambda b: len(b[0].parts)):  # parents before children
            a += [flag, str(p), str(p)]
        a += ["--unshare-pid", "--unshare-ipc", "--die-with-parent", "--new-session"]
        if chdir is not None:
            a += ["--chdir", str(chdir)]
        for k, v in (env or {}).items():
            a += ["--setenv", k, v]
        return a

    def write_wrapper(self, name: str, target: list[str], *, chdir: Path | None = None,
                      env: dict[str, str] | None = None) -> Path:
        """An executable script that runs ``target "$@"`` inside the sandbox (``target`` may be empty).

        ``env`` values are set with ``--setenv`` (visible in ``ps``): pass paths, never secrets.
        The script first unsets every variable the allowlist does not keep.
        """
        self.scratch.mkdir(parents=True, exist_ok=True)
        path = self.scratch / name
        exact = [k for k in self.env if "*" not in k]
        globs = [_glob_re(k) for k in self.env if "*" in k]  # names are [A-Za-z0-9_]: valid ERE as is
        cmd = " ".join(shlex.quote(x) for x in [*self.argv(chdir=chdir, env=env), "--", *target])
        path.write_text(
            "#!/bin/bash\n"
            "# evalfw sandbox: drop every environment variable not on the allowlist, then enter bwrap.\n"
            f"__evalfw_exact={shlex.quote('^(' + '|'.join(exact) + ')$')}\n"
            f"__evalfw_glob={shlex.quote('^(' + '|'.join(globs) + ')$' if globs else '^$')}\n"
            f"__evalfw_secret={shlex.quote(SECRET_NAME.pattern)}\n"
            "for __evalfw_n in $(compgen -e); do\n"
            "  [[ $__evalfw_n =~ $__evalfw_exact ]] && continue\n"
            "  if [[ $__evalfw_n =~ $__evalfw_glob ]]; then\n"
            "    shopt -s nocasematch; [[ $__evalfw_n =~ $__evalfw_secret ]]; __evalfw_s=$?; shopt -u nocasematch\n"
            "    (( __evalfw_s != 0 )) && continue\n"
            "  fi\n"
            "  unset \"$__evalfw_n\" 2>/dev/null\n"
            "done\n"
            f"exec {cmd} \"$@\"\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": "bwrap",
            "read_write": [str(p) for p in self.rw],
            "read_only": [str(p) for p in self.ro],
            "hidden": [str(p) for p in self.hide],
            "skipped_binds": list(self.skipped),
            "environment_kept": list(self.env),
        }
