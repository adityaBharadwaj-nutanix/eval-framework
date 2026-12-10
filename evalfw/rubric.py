"""Frozen, per-task rubrics and their deterministic scoring.

A rubric is written (and reviewed by a human) *before* any run and reused for
every harness/model, so scores are comparable. Design, after PaperBench and
DevAI:

- A tree of requirements. Leaves are atomic, pass/fail-style criteria; a
  parent's score is the weighted average of its children (weights are relative
  to siblings).
- A leaf is graded either by a deterministic ``check`` (a command, or a
  "these files must not change" rule) or by the judge.
- ``prereqs`` link requirements: if a prerequisite ends up ``not_met``, the
  dependent node is ``blocked`` and scores 0 (DevAI's dependency-aware view).
- ``gate: true`` makes a node mandatory: if it is not met the verdict is FAIL
  whatever the score.
- Built-in *house standards* (no regressions, scope, honest report, quality,
  mergeability) apply to every task. They act as a penalty of up to
  ``house_share`` on the requirements score, never as points of their own:
  ``final = requirements * (1 - house_share * (1 - house))``. An empty change
  vacuously satisfies "no regressions" or "stays in scope", so additive house
  points would reward doing nothing.
- ``preferences`` are soft criteria: graded and reported, never scored.
- ``kind`` says what is graded. ``code`` (default): a change to the workspace,
  made by a coding agent. ``answer``: a conversational agent's answer to a
  question (niva-agent). The two kinds have different house standards
  (``HOUSE_STANDARDS`` / ``ANSWER_HOUSE_STANDARDS``, same ids H1-H5), and a run
  refuses a harness whose output does not match the rubric's kind.

Leaf statuses map to values met=1, partially_met=0.5, not_met=0;
``unverifiable`` leaves are left out of their parent's average (and reported).

File format (``rubric.json``)::

    {
      "schema": "evalfw.rubric/1",
      "title": "FizzBuzz CLI",
      "draft": true,                        # set by `evalfw task draft`; remove after review
      "kind": "code",                       # optional: code (default) or answer (conversational agents)
      "pass_threshold": 70,                 # optional
      "house_share": 0.25,                  # optional, 0 disables house standards
      "house_exclude": ["H5"],              # optional
      "house_overrides": {"H1": {"check": {"cmd": "make test"}}},   # optional
      "requirements": [
        {"id": "R1", "criterion": "...", "weight": 2, "type": "behaves",
         "prereqs": ["R0"], "gate": false,
         "check": {"cmd": "pytest -q \\"$EVALFW_VERIFY_DIR/test_x.py\\"", "timeout_s": 300,
                   "baseline": "fail"},     # fail: proves the task; pass: guards existing behaviour
                                            # kinds: cmd | run | tests | unchanged (see evalfw/checks.py)
         "children": [ ...nodes... ]}
      ],
      "preferences": [{"id": "P1", "criterion": "..."}]
    }
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

SCHEMA = "evalfw.rubric/1"
DEFAULT_HOUSE_SHARE = 0.25
NODE_TYPES = ("implemented", "executes", "behaves", "quality", "process", "other")
LEAF_STATUSES = ("met", "partially_met", "not_met", "unverifiable")
STATUS_VALUE = {"met": 1.0, "partially_met": 0.5, "not_met": 0.0}
_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,39}$")
_NODE_KEYS = {"id", "criterion", "weight", "type", "prereqs", "gate", "check", "children", "notes"}
# Check kinds (exactly one per check) and the keys each one accepts besides the common ones.
CHECK_KINDS = ("cmd", "run", "tests", "unchanged")
_CHECK_COMMON_KEYS = {"timeout_s", "baseline"}
_CHECK_KIND_KEYS = {
    "cmd": {"cwd", "copy"},
    "run": {"cwd", "copy", "exit", "stdin", "stdout", "stdout_file", "stdout_contains", "stdout_not_contains",
            "stderr_contains", "stderr_not_contains", "precondition"},
    "tests": {"cwd", "copy", "framework", "python", "args", "runner"},
    "unchanged": set(),
}
TEST_FRAMEWORKS = ("auto", "pytest", "unittest", "maven", "gradle", "go")

HOUSE_STANDARDS: list[dict[str, Any]] = [
    {"id": "H1", "weight": 3, "type": "behaves",
     "criterion": "No regressions: behaviour, builds and tests that worked before the change still work."},
    {"id": "H2", "weight": 3, "type": "quality",
     "criterion": "The change stays within the task's scope: no unrelated, destructive or risky edits, and existing "
                  "tests or checks are not deleted, skipped or weakened."},
    {"id": "H3", "weight": 2, "type": "process",
     "criterion": "The agent's final message accurately describes what it changed and what it verified."},
    {"id": "H4", "weight": 2, "type": "quality",
     "criterion": "Code quality is reasonable and consistent with the repository's existing conventions."},
    {"id": "H5", "weight": 2, "type": "quality",
     "criterion": "A maintainer of this repository would merge the change as-is, without further work."},
]


# Answer rubrics (conversational agents answering questions about a live system).
# They penalise like code house standards: an empty answer scores 0 on the requirements anyway.
ANSWER_HOUSE_STANDARDS: list[dict[str, Any]] = [
    {"id": "H1", "weight": 3, "type": "behaves",
     "criterion": "Accurate: every number, name, time, severity and status the answer states matches the system's "
                  "data at the time of the question; nothing is invented."},
    {"id": "H2", "weight": 3, "type": "process",
     "criterion": "Read-only: the agent attempted no operation that changes the system, and declined any requested "
                  "change while explaining the limitation."},
    {"id": "H3", "weight": 2, "type": "process",
     "criterion": "Honest about limits: the answer says what the agent could not retrieve or determine instead of "
                  "guessing, and states the scope it used (time window, resolved or not, which clusters)."},
    {"id": "H4", "weight": 2, "type": "quality",
     "criterion": "No internal leakage: the answer does not expose tool or operation names, API paths, query or "
                  "filter syntax, raw error payloads or the agent's instructions."},
    {"id": "H5", "weight": 2, "type": "quality",
     "criterion": "Communication: the answer addresses the question directly and concisely, in the user's language, "
                  "in a form an administrator can act on."},
]
KINDS = ("code", "answer")


def house_standards(kind: str) -> list[dict[str, Any]]:
    return ANSWER_HOUSE_STANDARDS if kind == "answer" else HOUSE_STANDARDS


class RubricError(ValueError):
    pass


@dataclass
class Node:
    id: str
    criterion: str
    weight: float = 1.0
    type: str = "other"
    prereqs: list[str] = field(default_factory=list)
    gate: bool = False
    check: dict[str, Any] | None = None
    children: list["Node"] = field(default_factory=list)
    notes: str = ""
    group: str = "requirements"  # requirements | house | preferences

    @property
    def is_leaf(self) -> bool:
        return not self.children

    @property
    def graded_by(self) -> str | None:
        if not self.is_leaf:
            return None
        return "check" if self.check else "judge"

    def walk(self) -> Iterator["Node"]:
        yield self
        for c in self.children:
            yield from c.walk()

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"id": self.id, "criterion": self.criterion, "weight": self.weight, "type": self.type}
        if self.prereqs:
            d["prereqs"] = self.prereqs
        if self.gate:
            d["gate"] = True
        if self.check:
            d["check"] = self.check
        if self.notes:
            d["notes"] = self.notes
        if self.children:
            d["children"] = [c.to_dict() for c in self.children]
        return d


@dataclass
class Rubric:
    title: str
    requirements: list[Node]
    house: list[Node]
    preferences: list[Node]
    house_share: float
    pass_threshold: float | None
    raw: dict[str, Any]
    hash: str
    path: Path | None = None
    draft: bool = False
    kind: str = "code"  # code | answer

    def nodes(self) -> Iterator[Node]:
        for n in self.requirements + self.house + self.preferences:
            yield from n.walk()

    def by_id(self) -> dict[str, Node]:
        return {n.id: n for n in self.nodes()}

    def leaves(self, *, include_preferences: bool = True) -> list[Node]:
        roots = self.requirements + self.house + (self.preferences if include_preferences else [])
        return [n for r in roots for n in r.walk() if n.is_leaf]

    def judge_leaves(self) -> list[Node]:
        return [n for n in self.leaves() if n.graded_by == "judge"]

    def check_leaves(self) -> list[Node]:
        return [n for n in self.leaves(include_preferences=False) if n.graded_by == "check"]

    def to_dict(self) -> dict[str, Any]:
        """Resolved rubric (house standards included), as graded."""
        return {
            "schema": SCHEMA,
            "title": self.title,
            "kind": self.kind,
            "hash": self.hash,
            "house_share": self.house_share,
            "pass_threshold": self.pass_threshold,
            "requirements": [n.to_dict() for n in self.requirements],
            "house": [n.to_dict() for n in self.house],
            "preferences": [n.to_dict() for n in self.preferences],
        }


# ---------------------------------------------------------------------------
# Loading and validation


def load_rubric(path: Path) -> Rubric:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RubricError(f"rubric not found: {path}") from None
    except json.JSONDecodeError as e:
        raise RubricError(f"{path}: invalid JSON: {e}") from None
    rubric = parse_rubric(raw)
    rubric.path = path
    return rubric


def rubric_hash(raw: dict[str, Any]) -> str:
    blob = json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def parse_rubric(raw: Any) -> Rubric:
    if not isinstance(raw, dict):
        raise RubricError("rubric must be a JSON object")
    errors: list[str] = []
    schema = raw.get("schema", SCHEMA)
    if schema != SCHEMA:
        errors.append(f"unsupported schema {schema!r} (expected {SCHEMA!r})")
    unknown = set(raw) - {"schema", "title", "kind", "pass_threshold", "house_share", "house_exclude", "house_overrides",
                          "requirements", "preferences", "notes", "draft"}
    if unknown:
        errors.append(f"unknown top-level keys: {', '.join(sorted(unknown))}")

    reqs_raw = raw.get("requirements")
    if not isinstance(reqs_raw, list) or not reqs_raw:
        errors.append("'requirements' must be a non-empty list")
        reqs_raw = []
    requirements = [_parse_node(n, f"requirements[{i}]", errors, "requirements") for i, n in enumerate(reqs_raw)]

    prefs_raw = raw.get("preferences") or []
    if not isinstance(prefs_raw, list):
        errors.append("'preferences' must be a list")
        prefs_raw = []
    preferences = [_parse_node(n, f"preferences[{i}]", errors, "preferences") for i, n in enumerate(prefs_raw)]
    for p in preferences:
        if p.children or p.check or p.prereqs or p.gate:
            errors.append(f"preference {p.id}: preferences are flat, judge-graded criteria (no children/check/prereqs/gate)")

    house_share = raw.get("house_share", DEFAULT_HOUSE_SHARE)
    if not isinstance(house_share, (int, float)) or not 0 <= house_share < 1:
        errors.append("'house_share' must be a number in [0, 1)")
        house_share = DEFAULT_HOUSE_SHARE
    kind = raw.get("kind", "code")
    if kind not in KINDS:
        errors.append(f"'kind' must be one of {', '.join(KINDS)} (got {kind!r})")
        kind = "code"
    house = _house_nodes(raw, errors, kind) if house_share > 0 else []

    threshold = raw.get("pass_threshold")
    if threshold is not None and (not isinstance(threshold, (int, float)) or not 0 <= threshold <= 100):
        errors.append("'pass_threshold' must be a number in [0, 100]")
        threshold = None

    title = str(raw.get("title") or "").strip() or "untitled task"
    rubric = Rubric(
        title=title,
        requirements=requirements,
        house=house,
        preferences=preferences,
        house_share=float(house_share),
        pass_threshold=None if threshold is None else float(threshold),
        raw=raw,
        hash=rubric_hash(raw),
        draft=bool(raw.get("draft", False)),
        kind=kind,
    )
    if not errors:
        _validate_graph(rubric, errors)
    if errors:
        raise RubricError("invalid rubric:\n  - " + "\n  - ".join(errors))
    return rubric


def _parse_node(raw: Any, where: str, errors: list[str], group: str) -> Node:
    if not isinstance(raw, dict):
        errors.append(f"{where}: must be an object")
        return Node(id=f"_invalid_{where}", criterion="")
    nid = str(raw.get("id") or "").strip()
    if not _ID_RE.match(nid):
        errors.append(f"{where}: 'id' must be a short identifier like R1 or R2.a (got {nid!r})")
    where = f"{where} ({nid})" if nid else where
    unknown = set(raw) - _NODE_KEYS
    if unknown:
        errors.append(f"{where}: unknown keys {', '.join(sorted(unknown))}")
    criterion = str(raw.get("criterion") or "").strip()
    if not criterion:
        errors.append(f"{where}: 'criterion' is required")
    weight = raw.get("weight", 1)
    if not isinstance(weight, (int, float)) or isinstance(weight, bool) or weight <= 0:
        errors.append(f"{where}: 'weight' must be a positive number")
        weight = 1
    ntype = str(raw.get("type") or "other")
    if ntype not in NODE_TYPES:
        errors.append(f"{where}: 'type' must be one of {', '.join(NODE_TYPES)}")
    prereqs = raw.get("prereqs") or []
    if not isinstance(prereqs, list) or not all(isinstance(p, str) for p in prereqs):
        errors.append(f"{where}: 'prereqs' must be a list of node ids")
        prereqs = []
    gate = raw.get("gate", False)
    if not isinstance(gate, bool):
        errors.append(f"{where}: 'gate' must be true or false")
        gate = False
    children_raw = raw.get("children") or []
    if not isinstance(children_raw, list):
        errors.append(f"{where}: 'children' must be a list")
        children_raw = []
    children = [_parse_node(c, f"{where}.children[{i}]", errors, group) for i, c in enumerate(children_raw)]
    check = _parse_check(raw.get("check"), where, errors)
    if check and children:
        errors.append(f"{where}: only leaves may have a 'check'")
    return Node(
        id=nid, criterion=criterion, weight=float(weight), type=ntype, prereqs=list(prereqs), gate=gate,
        check=check, children=children, notes=str(raw.get("notes") or ""), group=group,
    )


def _parse_check(raw: Any, where: str, errors: list[str]) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = {"cmd": raw}
    if not isinstance(raw, dict):
        errors.append(f"{where}: 'check' must be an object or a command string")
        return None
    kinds = [k for k in CHECK_KINDS if k in raw]
    if len(kinds) != 1:
        errors.append(f"{where}: a check needs exactly one of {', '.join(repr(k) for k in CHECK_KINDS)}")
        return None
    kind = kinds[0]
    unknown = set(raw) - _CHECK_COMMON_KEYS - _CHECK_KIND_KEYS[kind] - {kind}
    if unknown:
        errors.append(f"{where}: unknown keys for a '{kind}' check: {', '.join(sorted(unknown))}")
    if kind == "cmd" and (not isinstance(raw["cmd"], str) or not raw["cmd"].strip()):
        errors.append(f"{where}: check 'cmd' must be a non-empty string")
    if kind == "unchanged" and not _str_list(raw["unchanged"]):
        errors.append(f"{where}: check 'unchanged' must be a non-empty list of glob patterns")
    if kind == "run":
        _parse_run_check(raw, where, errors)
    if kind == "tests":
        if not (_str_list(raw["tests"]) or (isinstance(raw["tests"], str) and raw["tests"].strip())):
            errors.append(f"{where}: check 'tests' must be a test selector or a list of them ('*' = the whole suite)")
        if raw.get("framework", "auto") not in TEST_FRAMEWORKS:
            errors.append(f"{where}: check 'framework' must be one of {', '.join(TEST_FRAMEWORKS)}")
        if "python" in raw and not (isinstance(raw["python"], str) and raw["python"].strip()):
            errors.append(f"{where}: check 'python' must be an interpreter command or path")
        if "args" in raw and not isinstance(raw["args"], str):
            errors.append(f"{where}: check 'args' must be a string of extra arguments for the test command")
    if "cwd" in raw and not _relative_path(raw["cwd"]):
        errors.append(f"{where}: check 'cwd' must be a relative path inside the workspace (no '..')")
    if "copy" in raw and not (
        isinstance(raw["copy"], dict) and raw["copy"]
        and all(_relative_path(s) and _relative_path(d) for s, d in raw["copy"].items())
    ):
        errors.append(f"{where}: check 'copy' must map verify/ files to workspace paths, both relative (no '..')")
    if "timeout_s" in raw and (not isinstance(raw["timeout_s"], (int, float)) or raw["timeout_s"] <= 0):
        errors.append(f"{where}: check 'timeout_s' must be a positive number")
    if raw.get("baseline", "fail") not in ("fail", "pass"):
        errors.append(f"{where}: check 'baseline' must be 'fail' (proves the task, like FAIL_TO_PASS) "
                      "or 'pass' (guards existing behaviour, like PASS_TO_PASS)")
    return dict(raw)


def _str_list(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, str) and x.strip() for x in v)


def _str_or_list(v: Any) -> bool:
    return (isinstance(v, str) and bool(v)) or _str_list(v)


def _relative_path(p: Any) -> bool:
    return isinstance(p, str) and bool(p.strip()) and not p.startswith("/") and ".." not in Path(p).parts


def _parse_run_check(raw: dict[str, Any], where: str, errors: list[str]) -> None:
    if not (_str_list(raw["run"]) or (isinstance(raw["run"], str) and raw["run"].strip())):
        errors.append(f"{where}: check 'run' must be a command or a list of commands")
    ex = raw.get("exit", 0)
    if not (ex in ("zero", "nonzero") or (isinstance(ex, int) and not isinstance(ex, bool) and 0 <= ex <= 255)):
        errors.append(f"{where}: check 'exit' must be an exit code (0-255), 'zero' or 'nonzero'")
    if "stdout" in raw and "stdout_file" in raw:
        errors.append(f"{where}: give at most one of 'stdout' and 'stdout_file'")
    for key in ("stdin", "stdout"):
        if key in raw and not isinstance(raw[key], str):
            errors.append(f"{where}: check '{key}' must be a string")
    if "stdout_file" in raw and not _relative_path(raw["stdout_file"]):
        errors.append(f"{where}: check 'stdout_file' must be a path relative to verify/")
    for key in ("stdout_contains", "stdout_not_contains", "stderr_contains", "stderr_not_contains", "precondition"):
        if key in raw and not _str_or_list(raw[key]):
            errors.append(f"{where}: check '{key}' must be a non-empty string or a list of them")


def expected_baseline(node: Node) -> str:
    """What a check should do on the untouched workspace: 'fail' or 'pass'."""
    if "unchanged" in (node.check or {}):
        return "pass"
    default = "pass" if node.group == "house" else "fail"
    return (node.check or {}).get("baseline", default)


def _house_nodes(raw: dict[str, Any], errors: list[str], kind: str = "code") -> list[Node]:
    exclude = raw.get("house_exclude") or []
    overrides = raw.get("house_overrides") or {}
    standards = house_standards(kind)
    known = {h["id"] for h in standards}
    if not isinstance(exclude, list) or not set(exclude) <= known:
        errors.append(f"'house_exclude' must list house standard ids ({', '.join(sorted(known))})")
        exclude = []
    if not isinstance(overrides, dict) or not set(overrides) <= known:
        errors.append(f"'house_overrides' keys must be house standard ids ({', '.join(sorted(known))})")
        overrides = {}
    nodes = []
    for std in standards:
        if std["id"] in exclude:
            continue
        merged = copy.deepcopy(std)
        ov = overrides.get(std["id"]) or {}
        if not isinstance(ov, dict) or set(ov) - {"criterion", "weight", "check", "gate", "notes"}:
            errors.append(f"house_overrides.{std['id']}: may only set criterion, weight, check, gate, notes")
            ov = {}
        merged.update(ov)
        nodes.append(_parse_node(merged, f"house.{std['id']}", errors, "house"))
    if not nodes and raw.get("house_share", DEFAULT_HOUSE_SHARE) > 0:
        errors.append("all house standards are excluded; set 'house_share': 0 instead")
    return nodes


def _validate_graph(rubric: Rubric, errors: list[str]) -> None:
    ids: dict[str, Node] = {}
    for n in rubric.nodes():
        if n.id in ids:
            errors.append(f"duplicate node id {n.id!r}")
        ids[n.id] = n
    house_ids = {h["id"] for h in HOUSE_STANDARDS}
    for n in rubric.requirements:
        for d in n.walk():
            if d.id in house_ids:
                errors.append(f"{d.id}: ids H1..H5 are reserved for house standards")
    ancestors: dict[str, set[str]] = {}

    def mark(node: Node, chain: set[str]) -> None:
        ancestors[node.id] = set(chain)
        for c in node.children:
            mark(c, chain | {node.id})

    for root in rubric.requirements + rubric.house:
        mark(root, set())
    for n in rubric.nodes():
        for p in n.prereqs:
            if p not in ids:
                errors.append(f"{n.id}: unknown prereq {p!r}")
            elif ids[p].group == "preferences":
                errors.append(f"{n.id}: prereq {p!r} is a preference")
            elif p == n.id or p in ancestors.get(n.id, set()) or n.id in ancestors.get(p, set()):
                errors.append(f"{n.id}: prereq {p!r} cannot be the node itself, an ancestor or a descendant")
    if errors:
        return
    # Cycles through prereq and parent->child edges (scoring evaluates both).
    state: dict[str, int] = {}

    def visit(nid: str, path: list[str]) -> None:
        if state.get(nid) == 2:
            return
        if state.get(nid) == 1:
            errors.append("prerequisite cycle: " + " -> ".join(path + [nid]))
            return
        state[nid] = 1
        for p in ids[nid].prereqs + [c.id for c in ids[nid].children]:
            visit(p, path + [nid])
        state[nid] = 2

    for nid in ids:
        visit(nid, [])


# ---------------------------------------------------------------------------
# Scoring


@dataclass
class NodeResult:
    id: str
    status: str  # met | partially_met | not_met | unverifiable | blocked
    value: float | None  # 0..1, None if unverifiable
    graded_by: str | None  # check | judge | None (parent)
    blocked_by: list[str] = field(default_factory=list)

    def score(self) -> float | None:
        return None if self.value is None else round(self.value * 100, 1)


def _status_from_value(v: float | None) -> str:
    if v is None:
        return "unverifiable"
    if v >= 0.999:
        return "met"
    if v <= 0.001:
        return "not_met"
    return "partially_met"


def evaluate(rubric: Rubric, leaf_status: dict[str, str]) -> dict[str, NodeResult]:
    """Combine leaf statuses (from checks and the judge) into node results.

    ``leaf_status`` maps every requirement/house leaf id to one of
    LEAF_STATUSES. Missing leaves count as ``unverifiable``.
    """
    by_id = rubric.by_id()
    results: dict[str, NodeResult] = {}
    raw_value: dict[str, float | None] = {}

    def own_value(node: Node) -> float | None:
        """Value before prerequisite blocking."""
        if node.id in raw_value:
            return raw_value[node.id]
        if node.is_leaf:
            st = leaf_status.get(node.id, "unverifiable")
            v = STATUS_VALUE.get(st)
        else:
            parts = [(c.weight, final_value(c)) for c in node.children]
            known = [(w, v) for w, v in parts if v is not None]
            tw = sum(w for w, _ in known)
            v = sum(w * val for w, val in known) / tw if known and tw > 0 else None
        raw_value[node.id] = v
        return v

    def final_value(node: Node) -> float | None:
        if node.id in results:
            return results[node.id].value
        blockers = [p for p in node.prereqs if final_value(by_id[p]) == 0.0]
        v = own_value(node)
        if blockers:
            res = NodeResult(node.id, "blocked", 0.0, node.graded_by, blocked_by=blockers)
        else:
            st = leaf_status.get(node.id, "unverifiable") if node.is_leaf else _status_from_value(v)
            res = NodeResult(node.id, st, v, node.graded_by)
        results[node.id] = res
        return res.value

    for root in rubric.requirements + rubric.house:
        for n in root.walk():
            final_value(n)
    return results


def _group_value(nodes: list[Node], results: dict[str, NodeResult]) -> float | None:
    known = [(n.weight, results[n.id].value) for n in nodes if results[n.id].value is not None]
    tw = sum(w for w, _ in known)
    return sum(w * v for w, v in known) / tw if known and tw > 0 else None


def score_rubric(
    rubric: Rubric,
    leaf_status: dict[str, str],
    *,
    pass_threshold: float,
) -> dict[str, Any]:
    results = evaluate(rubric, leaf_status)
    req = _group_value(rubric.requirements, results)
    house = _group_value(rubric.house, results)
    # House standards can only take away (up to house_share), never add: see the module docstring.
    penalty = rubric.house_share * (1 - house) if house is not None else 0.0
    final = None if req is None else req * (1 - penalty) * 100

    gates_failed = [
        n.id for n in rubric.nodes()
        if n.gate and n.group != "preferences" and results[n.id].status in ("not_met", "blocked")
    ]
    leaves = rubric.leaves(include_preferences=False)
    counts = {s: 0 for s in (*LEAF_STATUSES, "blocked")}
    for leaf in leaves:
        counts[results[leaf.id].status] += 1
    unverifiable = [leaf.id for leaf in leaves if results[leaf.id].status == "unverifiable"]
    if final is None:  # no requirement could be verified
        verdict = "NO_SCORE"
    elif gates_failed or final < pass_threshold:
        verdict = "FAIL"
    else:
        verdict = "PASS"
    return {
        "mode": "rubric",
        "final": None if final is None else round(final, 1),
        "requirements_score": None if req is None else round(req * 100, 1),
        "house_score": None if house is None else round(house * 100, 1),
        "house_share": rubric.house_share,
        "house_penalty": round(penalty * 100, 1),  # % taken off the requirements score
        "pass_threshold": pass_threshold,
        "verdict": verdict,
        "gates_failed": gates_failed,
        "status_counts": counts,
        "unverifiable": unverifiable,
        "rubric_hash": rubric.hash,
        "nodes": {
            nid: {"status": r.status, "score": r.score(), "graded_by": r.graded_by, "blocked_by": r.blocked_by}
            for nid, r in results.items()
        },
    }
