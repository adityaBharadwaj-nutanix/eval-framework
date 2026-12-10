"""Per-repository environment profiles: what every task from one repository needs to build and test.

A task names its profile in ``task.json`` (``"environment": "serviceability"``). Profiles are written
once per repository by whoever knows its build, and live in ``~/.config/evalfw/environments/``
(``$EVALFW_ENVIRONMENTS``), one ``<name>.json`` each::

    {
      "schema": "evalfw.environment/1",
      "description": "serviceability: Python unit tests in the el9 build container, against a built view",
      "setup_patch": "serviceability/setup.patch",     # optional: applied on top of every task's base,
                                                       #   before the task's own setup.patch
      "test_runner": "serviceability/run_tests.sh",    # optional: runs `tests` checks that say
                                                       #   "runner": "environment" (contract below)
      "env": {"EVALFW_SVC_VIEW": "~/main/views/snmp-id"},  # optional: variables for checks and the runner
      "sandbox_ro": ["~/main/views/snmp-id"],          # optional: extra paths the executor may read,
      "sandbox_rw": [],                                #   write,
      "sandbox_env": []                                #   and environment variables it keeps
    }

Relative paths are relative to the profile file; ``~`` is expanded everywhere.

Test runner contract. A ``tests`` check with ``"runner": "environment"`` (or ``"runner": "<file in
verify/>"``) runs ``<runner> <selector>...`` in the check's directory instead of the framework's own
command. The runner decides how to run the selectors (a container, a build tree, ...) and exits 0
when they all pass, 1 when any fails or none ran, and 127 when its environment is missing (the leaf
is then unverifiable, not failed). It gets the check's environment plus ``EVALFW_TEST_FRAMEWORK``
and ``EVALFW_TEST_ARGS`` (the check's ``framework`` and ``args``, possibly empty) and, when evalfw
wants per-test results (``task from-change``), ``EVALFW_TEST_REPORT``: a path where the runner may
write ``{"<selector>": "passed" | "failed" | "skipped", ...}`` for the individual tests it ran,
named with selectors it accepts (e.g. ``path/test_x.py::TestX::test_y``).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ENVIRONMENTS_ENV = "EVALFW_ENVIRONMENTS"
DEFAULT_DIR = "~/.config/evalfw/environments"
SCHEMA = "evalfw.environment/1"
_KEYS = {"schema", "description", "setup_patch", "test_runner", "env", "sandbox_ro", "sandbox_rw", "sandbox_env"}


class ProfileError(ValueError):
    pass


def environments_dir() -> Path:
    return Path(os.environ.get(ENVIRONMENTS_ENV) or DEFAULT_DIR).expanduser()


@dataclass
class Environment:
    name: str
    path: Path  # the profile file
    description: str = ""
    setup_patch: Path | None = None
    test_runner: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    sandbox_ro: list[Path] = field(default_factory=list)
    sandbox_rw: list[Path] = field(default_factory=list)
    sandbox_env: list[str] = field(default_factory=list)

    def check_env(self) -> dict[str, str]:
        """Variables for checks: the profile's own, plus the runner as $EVALFW_TEST_RUNNER."""
        out = dict(self.env)
        if self.test_runner is not None:
            out["EVALFW_TEST_RUNNER"] = str(self.test_runner)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "profile": str(self.path),
            "description": self.description,
            "setup_patch": str(self.setup_patch) if self.setup_patch else None,
            "test_runner": str(self.test_runner) if self.test_runner else None,
            "env": sorted(self.env),
        }


def _path(raw: Any, base: Path, what: str, errors: list[str]) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        errors.append(f"{what} must be a path")
        return None
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


def load_environment(name: str, directory: Path | None = None) -> Environment:
    d = (directory or environments_dir()).expanduser()
    if not name or "/" in name or name.startswith("."):
        raise ProfileError(f"environment name {name!r} is not valid")
    path = d / f"{name}.json"
    if not path.is_file():
        raise ProfileError(f"environment profile {name!r} not found: no {path} (see `evalfw/environment.py` for the "
                           f"format, or set ${ENVIRONMENTS_ENV})")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ProfileError(f"{path}: invalid JSON: {e}") from None
    if not isinstance(raw, dict):
        raise ProfileError(f"{path}: must be a JSON object")
    errors = [f"unknown key {k!r}" for k in raw if k not in _KEYS]
    if raw.get("schema") != SCHEMA:
        errors.append(f"schema must be {SCHEMA!r}")
    env = Environment(name=name, path=path, description=str(raw.get("description") or ""))
    if "setup_patch" in raw:
        env.setup_patch = _path(raw["setup_patch"], d, "setup_patch", errors)
        if env.setup_patch is not None and not env.setup_patch.is_file():
            errors.append(f"setup_patch {env.setup_patch} does not exist")
    if "test_runner" in raw:
        env.test_runner = _path(raw["test_runner"], d, "test_runner", errors)
        if env.test_runner is not None and not os.access(env.test_runner, os.X_OK):
            errors.append(f"test_runner {env.test_runner} does not exist or is not executable")
    vars_ = raw.get("env", {})
    if not isinstance(vars_, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in vars_.items()):
        errors.append("env must map names to strings")
    else:
        env.env = {k: os.path.expanduser(v) for k, v in vars_.items()}
    for key in ("sandbox_ro", "sandbox_rw"):
        items = raw.get(key, [])
        if not isinstance(items, list):
            errors.append(f"{key} must be a list of paths")
            continue
        setattr(env, key, [p for p in (_path(i, d, key, errors) for i in items) if p is not None])
    names = raw.get("sandbox_env", [])
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        errors.append("sandbox_env must be a list of variable names")
    else:
        env.sandbox_env = list(names)
    if errors:
        raise ProfileError(f"{path}: " + "; ".join(errors))
    return env
