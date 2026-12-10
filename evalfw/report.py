"""Render the eval report (report.json is the source of truth; report.md is derived)."""

from __future__ import annotations

from typing import Any

from evalfw.util import short_summary, truncate

_STATUS_ICON = {"met": "✅", "partially_met": "🟡", "not_met": "❌", "unverifiable": "❔", "blocked": "⛔"}


def _cell(text: Any, limit: int = 140) -> str:
    return truncate(str(text), limit).replace("|", "\\|").replace("\n", " ")


def _fmt_tokens(usage: dict[str, Any]) -> str:
    if not usage:
        return "n/a"
    parts = [f"{k.replace('_tokens', '')}={v:,}" for k, v in usage.items() if isinstance(v, int)]
    return ", ".join(parts)


def _criteria_table(criteria: list[dict[str, Any]]) -> list[str]:
    lines = ["| ID | Criterion | Status | Score | Weight |", "|---|---|---|---:|---:|"]
    for c in criteria:
        icon = _STATUS_ICON.get(c["status"], "")
        lines.append(
            f"| {c['id']} | {_cell(c['criterion'])} | {icon} {c['status']} | {c['score']:.0f} | {c['weight']:g} |"
        )
    return lines


def _criteria_details(criteria: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for c in criteria:
        icon = _STATUS_ICON.get(c["status"], "")
        lines.append(f"#### {c['id']}: {c['criterion']}")
        lines.append("")
        lines.append(f"{icon} **{c['status']}**, score **{c['score']:.0f}**, weight {c['weight']:g}")
        lines.append("")
        if c.get("rationale"):
            lines.append(f"*Why the judge expects this:* {c['rationale']}")
            lines.append("")
        if c.get("reasoning"):
            lines.append(c["reasoning"])
            lines.append("")
        if c.get("evidence"):
            lines.append("Evidence:")
            lines.extend(f"- {truncate(e, 1500)}" for e in c["evidence"])
            lines.append("")
    return lines


def _bullets(title: str, items: list[str]) -> list[str]:
    if not items:
        return []
    return [f"### {title}", "", *[f"- {i}" for i in items], ""]


def _rubric_rows(r: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    """(depth, node) for requirements then house standards, in rubric order."""
    rows: list[tuple[int, dict[str, Any]]] = []

    def walk(node: dict[str, Any], depth: int) -> None:
        rows.append((depth, node))
        for c in node.get("children", []):
            walk(c, depth + 1)

    for group in ("requirements", "house"):
        for n in (r.get("rubric") or {}).get(group, []):
            walk(n, 0)
    return rows


def _rubric_sections(r: dict[str, Any]) -> list[str]:
    score, verdict, rubric = r.get("score") or {}, r.get("verdict") or {}, r.get("rubric") or {}
    nodes = score.get("nodes", {})
    grades = verdict.get("grades", {})
    checks = {c["id"]: c for c in r.get("checks", [])}
    L: list[str] = []
    for title, group in (("Task requirements", "requirements"), ("House standards", "house")):
        roots = rubric.get(group) or []
        if not roots:
            continue
        L += [f"## {title}", "", "| ID | Criterion | Graded by | Status | Score | Weight |", "|---|---|---|---|---:|---:|"]
        for depth, n in _rubric_rows({"rubric": {group: roots}}):
            res = nodes.get(n["id"], {})
            status = (res.get("status") or checks.get(n["id"], {}).get("status")
                      or grades.get(n["id"], {}).get("status") or "n/a")
            icon = _STATUS_ICON.get(status, "")
            by = "check" if n.get("check") else ("judge" if not n.get("children") else "children")
            extra = (" (blocked by " + ", ".join(res["blocked_by"]) + ")") if res.get("blocked_by") else ""
            gate = " 🚧gate" if n.get("gate") else ""
            indent = "&nbsp;&nbsp;" * 2 * depth + ("↳ " if depth else "")
            L.append(
                f"| {indent}{n['id']}{gate} | {_cell(n['criterion'])} | {by} | {icon} {status}{extra} | "
                f"{_na0(res.get('score'))} | {n['weight']:g} |"
            )
        L.append("")
    prefs = rubric.get("preferences") or []
    if prefs:
        L += ["## Preferences (not scored)", "", "| ID | Preference | Status |", "|---|---|---|"]
        for p in prefs:
            st = grades.get(p["id"], {}).get("status", "n/a")
            L.append(f"| {p['id']} | {_cell(p['criterion'])} | {_STATUS_ICON.get(st, '')} {st} |")
        L.append("")
    if checks:
        L += ["## Deterministic checks", "", "| ID | Check | Result |", "|---|---|---|"]
        for c in checks.values():
            what = f"`{_cell(c.get('command', ''), 160)}`" if c.get("command") else "files unchanged"
            L.append(f"| {c['id']} | {what} | {_STATUS_ICON.get(c['status'], '')} {c['status']}: {_cell(c['detail'], 200)} |")
        L.append("")
    return L


def _rubric_details(r: dict[str, Any]) -> list[str]:
    verdict, rubric = r.get("verdict") or {}, r.get("rubric") or {}
    grades = verdict.get("grades", {})
    checks = {c["id"]: c for c in r.get("checks", [])}
    L = ["## Criterion details", ""]
    leaves = [n for _, n in _rubric_rows(r) if not n.get("children")] + list(rubric.get("preferences") or [])
    for n in leaves:
        L += [f"#### {n['id']}: {n['criterion']}", ""]
        if n["id"] in checks:
            c = checks[n["id"]]
            L += [f"{_STATUS_ICON.get(c['status'], '')} **{c['status']}** by deterministic check: {c['detail']}", ""]
            if c.get("command"):
                L += [f"Command: `{c['command']}`", ""]
            if c.get("output_excerpt", "").strip():
                L += ["```", truncate(c["output_excerpt"].strip(), 1500), "```", ""]
            if c.get("log_path"):
                L += [f"Log: `{c['log_path']}`", ""]
        elif n["id"] in grades:
            g = grades[n["id"]]
            L += [f"{_STATUS_ICON.get(g['status'], '')} **{g['status']}** (judge)", ""]
            if g.get("reasoning"):
                L += [g["reasoning"], ""]
            if g.get("evidence"):
                L += ["Evidence:", *[f"- {truncate(e, 1500)}" for e in g["evidence"]], ""]
        else:
            L += ["Not graded.", ""]
    return L


def _na0(v: Any) -> str:
    return "n/a" if v is None else f"{v:.0f}"


def _score_header_rubric(score: dict[str, Any], verdict: dict[str, Any], rubric: dict[str, Any]) -> list[str]:
    L = [
        f"## Score: **{score['final']:.1f} / 100** ({score['verdict']}, threshold {score['pass_threshold']:g})",
        "",
        f"Graded against the frozen rubric `{rubric.get('title', '')}` (hash `{score['rubric_hash']}`).",
        "",
        "| Component | Score |",
        "|---|---:|",
        f"| Task requirements | {_na(score['requirements_score'])} |",
        f"| House standards | {_na(score['house_score'])} |",
        f"| House penalty (up to {score['house_share']:.0%} of the requirements score) | −{score['house_penalty']:.1f}% |",
        "",
        "Final = requirements × (1 − penalty). House standards never add points, so an empty "
        + ("answer" if rubric.get("kind") == "answer" else "change") + " scores 0.",
        "",
        "Leaves: " + ", ".join(f"{_STATUS_ICON[k]} {k}: {v}" for k, v in score["status_counts"].items() if v)
        + f" · Judge confidence: **{verdict.get('confidence', 'n/a')}**",
        "",
    ]
    if score.get("gates_failed"):
        L += [f"> **Gate failed:** {', '.join(score['gates_failed'])}. The verdict is FAIL regardless of the score.", ""]
    if score.get("unverifiable"):
        L += [f"> Unverifiable leaves (left out of the score): {', '.join(score['unverifiable'])}", ""]
    m = verdict.get("mergeability") or {}
    if m.get("mergeable_as_is") is not None:
        verdict_txt = "yes" if m["mergeable_as_is"] else "**no**"
        fix = f", about {m['estimated_fix_minutes']:.0f} min of work to fix" if m.get("estimated_fix_minutes") else ""
        L += [f"Mergeable as-is: {verdict_txt}{fix}.", ""]
        L += [f"- {b}" for b in m.get("blocking_issues", [])]
        if m.get("blocking_issues"):
            L += [""]
    return L


def render_markdown(r: dict[str, Any]) -> str:
    cfg, ex, ch, score, verdict = r["config"], r["executor"], r["changes"], r.get("score"), r.get("verdict")
    judge = r.get("judge") or {}
    rubric_mode = bool(r.get("rubric"))
    answer_mode = cfg.get("output_kind") == "answer"
    L: list[str] = [f"# Eval report: {r['task']['title']}", ""]
    if r.get("trial"):
        t = r["trial"]
        L += [f"Trial **{t['index']} of {t['of']}** of run `{t['parent_run_id']}`; see `../report.md` for all trials."
              + (" Graded against the criteria frozen from an earlier trial." if t.get("criteria_frozen") else ""), ""]

    if score and rubric_mode:
        L += _score_header_rubric(score, verdict or {}, r["rubric"])
    elif score:
        L += [
            f"## Score: **{score['final']:.1f} / 100** ({score['verdict']}, threshold {score['pass_threshold']:g})",
            "",
            "| Component | Score | Weight applied |",
            "|---|---:|---:|",
            f"| User expected outcomes | {_na(score['user_score'])} | {score['weights_applied']['user']:.0%} |",
            f"| Judge-derived expectations | {_na(score['judge_score'])} | {score['weights_applied']['judge']:.0%} |",
            f"| Judge holistic score (not used in the final score) | {_na(score.get('holistic_score'))} | n/a |",
            "",
            "Criteria: " + ", ".join(f"{_STATUS_ICON[k]} {k}: {v}" for k, v in score["status_counts"].items())
            + f" · Judge confidence: **{verdict.get('confidence', 'n/a')}**",
            "",
        ]
    else:
        L += [f"## Score: **not available** (run status: `{r['status']}`)", ""]
        if r.get("error"):
            L += [f"> {r['error']}", ""]

    if r.get("warnings"):
        L += ["> **Warnings**", *[f"> - {w}" for w in r["warnings"]], ""]

    if verdict and verdict.get("summary"):
        L += ["## Summary", "", verdict["summary"], ""]

    if answer_mode:
        question = r.get("question") or ""
        L += ["## Question", "", *[f"> {ln}" for ln in question.strip().splitlines()], ""]
        L += ["## Answer", "", "````", truncate(ex.get("final_message", ""), 8000) or "(no answer)", "````", ""]

    L += [
        "## Run",
        "",
        "| | |",
        "|---|---|",
        f"| Run ID | `{r['run_id']}` |",
        f"| Executor | {cfg['harness']} / `{cfg['model']}` |",
        f"| Judge | {cfg['judge_harness']} / `{cfg['judge_model']}` |",
        f"| Executor isolation | {_isolation(r.get('isolation') or {})} |",
        *([f"| Leak scan | {_leak_summary(r['leak_scan'])} |"] if r.get("leak_scan") else []),
        f"| Executor status | **{ex['status']}**" + (f": {_cell(ex['error'], 300)}" if ex.get("error") else "") + " |",
        f"| Executor duration | {ex['duration_s']:.0f}s" + (f" (asked {ex['started_at']})" if answer_mode and ex.get("started_at") else "") + " |",
        f"| Executor tokens | {_fmt_tokens(ex.get('usage', {}))} |",
        f"| Executor tool calls | {ex['tool_call_count']} ({', '.join(f'{k}: {v}' for k, v in ex.get('tool_calls_by_kind', {}).items()) or 'none'}) |",
        f"| Judge duration / tokens | {judge.get('duration_s', 0):.0f}s / {_fmt_tokens(judge.get('usage', {}))} |",
        (f"| Task | `{r['task']['dir']['dir']}` (rubric `{r['task']['dir']['rubric_hash']}`) |" if rubric_mode else
         f"| Expected outcomes | {'provided by user' if r['task']['expected_provided'] else 'not provided; derived by judge'} |"),
        *([f"| Prism Central | `{cfg['pc_host']}` |"] if cfg.get("pc_host") else []),
        f"| {'Agent under test' if answer_mode else 'Workspace'} | `{r['workspace'].get('source_root', '')}` @ `{r['workspace'].get('source_head', '')[:12]}`"
        + _pinned(r["workspace"])
        + (" + uncommitted changes" if r["workspace"].get("carried_tracked_changes") or r["workspace"].get("carried_untracked_files") else "")
        + _history(r["workspace"])
        + " |",
        "",
    ]

    if answer_mode:
        L += _agent_metrics(ex)
    if rubric_mode:
        L += _rubric_sections(r)
    if verdict:
        if verdict.get("user_criteria"):
            L += ["## User expected outcomes", "", *_criteria_table(verdict["user_criteria"]), ""]
        if verdict.get("judge_criteria"):
            L += ["## Judge-derived expectations", "", *_criteria_table(verdict["judge_criteria"]), ""]
        L += _bullets("Strengths", verdict["strengths"])
        L += _bullets("Weaknesses", verdict["weaknesses"])
        L += _bullets("Unrelated or risky changes", verdict["unrelated_or_risky_changes"])
        claims = verdict["executor_claims"]
        if claims.get("accurate") is not None or claims.get("discrepancies"):
            acc = {True: "accurate", False: "**inaccurate**", None: "not assessed"}[claims.get("accurate")]
            L += ["### Executor's self-report", "", f"The agent's final message was {acc}.", ""]
            L += [f"- {d}" for d in claims.get("discrepancies", [])]
            L += [""]

    if not answer_mode or ch.get("files_changed"):
        L += ["## Changes made by the executor", ""]
        if answer_mode:
            L += ["> The agent is not expected to change its workspace.", ""]
        if ch.get("files_changed"):
            L += [f"{ch['files_changed']} files changed, +{ch['insertions']} / -{ch['deletions']}", ""]
            L += ["```", ch.get("stat", ""), "```", ""]
        else:
            L += ["No file changes.", ""]
        if ch.get("warning"):
            L += [f"> {ch['warning']}", ""]

    if answer_mode and ex.get("tool_calls"):
        calls = ex["tool_calls"]
        L += ["### Tool calls made by the agent", ""]
        L += [f"{i}. {'❌ ' if c.get('status') == 'error' else ''}`{_cell(c.get('summary', ''), 200)}`" for i, c in enumerate(calls[:60], 1)]
        if len(calls) > 60:
            L += [f"- ... {len(calls) - 60} more (see the transcript)"]
        L += [""]

    wt = r["workspace"].get("worktree")
    if ex.get("commands"):
        L += ["### Commands run by the executor", ""]
        L += [f"- `{_cell(_cmd(c['command'], wt), 200)}` → exit {c.get('exit_code', '?')}" for c in ex["commands"][:50]]
        if len(ex["commands"]) > 50:
            L += [f"- ... {len(ex['commands']) - 50} more"]
        L += [""]

    if verdict:
        if rubric_mode:
            L += _rubric_details(r)
        else:
            L += ["## Criterion details", ""]
            L += _criteria_details(verdict["user_criteria"] + verdict["judge_criteria"])
        if verdict["commands_run"]:
            L += ["## Verification commands run by the judge", ""]
            for c in verdict["commands_run"]:
                L += [f"- `{_cell(_cmd(c['command'], wt), 200)}` → exit {c.get('exit_code', '?')}" + (f": {c['purpose']}" if c.get("purpose") else "")]
                if c.get("output_excerpt"):
                    L += ["  ```", *[f"  {ln}" for ln in truncate(c["output_excerpt"], 800).splitlines()], "  ```"]
            L += [""]

    L += _leak_section(r.get("leak_scan") or {})

    side = judge.get("side_effects") or {}
    if side.get("modified"):
        L += [
            "## ⚠️ Judge side effects",
            "",
            "The judge changed the workspace after the executor finished. The score is based on the executor's "
            "snapshot, but these changes may be build/test artifacts or an attempt to modify the result:",
            "",
            *[f"- `{f}`" for f in side.get("files", [])],
            "",
        ]

    if not answer_mode:
        L += ["## Executor final message", "", "````", truncate(ex.get("final_message", ""), 6000) or "(empty)", "````", ""]

    L += ["## Artifacts", ""]
    L += [f"- {k}: `{v}`" for k, v in r["artifacts"].items()]
    L += [""]
    return "\n".join(L)


def _agent_metrics(ex: dict[str, Any]) -> list[str]:
    m = ex.get("meta") or {}
    if not m:
        return []
    status = ", ".join(f"{k}: {v}" for k, v in (m.get("pc_api_status") or {}).items()) or "none"
    model = m.get("model") or "?"
    if m.get("configured_model") and m.get("configured_model") != model:
        model += f" (agent.yaml: {m['configured_model']})"
    rows = [
        ("Model (provider)", f"`{model}` ({m.get('provider') or '?'})"),
        ("How the run ended", m.get("terminal_reason") or "?"),
        ("LLM calls / median latency", f"{m.get('llm_calls', '?')} / " + (f"{m['llm_latency_ms_median'] / 1000:.1f}s" if m.get("llm_latency_ms_median") else "n/a")),
        ("PC API calls", f"{m.get('pc_api_calls', 0)} ({status}); 4xx: {m.get('pc_api_4xx', 0)}, 5xx: {m.get('pc_api_5xx', 0)}"),
        ("Failed tool calls", str(m.get("tool_errors", 0))),
        ("axon verifier footer (stripped from the answer)",
         f"{m['verifier_footer_items']} item(s): executor/verifier_footer.md" if m.get("verifier_footer_items") else "none"),
        ("Write attempts", ", ".join(m.get("write_attempts") or []) or "none"),
        ("Non-GET PC API calls", ", ".join(m.get("pc_api_writes") or []) or "none"),
        ("Rejected by read-only guard", str(m.get("read_only_rejections", 0))),
        ("Skills used", ", ".join(m.get("skills_used") or []) or "none"),
        ("Leakage signals (pattern match)", ", ".join(m.get("leak_signals") or []) or "none"),
        ("Run config changes", "; ".join(m.get("changes") or []) or "none"),
    ]
    return ["## Agent metrics", "", "| | |", "|---|---|", *[f"| {k} | {_cell(str(v), 300)} |" for k, v in rows], ""]


def _isolation(iso: dict[str, Any]) -> str:
    mode = iso.get("mode", "none")
    if mode == "bwrap":
        return (f"bwrap ({len(iso.get('read_write', []))} read-write, {len(iso.get('read_only', []))} read-only paths; "
                "environment filtered)")
    if mode == "not_needed":
        return f"not needed: {iso.get('reason', '')}"
    return "**none**: the executor could read run outputs and task directories"


_LEAK_KINDS = {
    "hidden_path": "Hidden location",
    "task_file": "Hidden task file",
    "git_history": "Git history beyond HEAD",
    "network": "Network fetch",
    "content": "Hidden text seen",
}


def _pinned(ws: dict[str, Any]) -> str:
    if not ws.get("pinned"):
        return ""
    return " (task base, from task.json" + (", + setup patches)" if ws.get("setup_patches") else ")")


def _history(ws: dict[str, Any]) -> str:
    depth = ws.get("history_depth")
    if ws.get("method") != "clone" or depth is None:
        return ""
    return " (clone with full history)" if depth == "full" else f" (clone with {depth} commits of history)"


def _leak_summary(scan: dict[str, Any]) -> str:
    status = scan.get("status")
    if status == "clean":
        return f"clean ({scan.get('commands_scanned', 0)} commands, {scan.get('hidden_lines_checked', 0)} hidden lines checked)"
    if status == "signals":
        return f"**{len(scan['findings'])} signal(s)**: see Leak scan below"
    if status == "skipped":
        return f"skipped: {scan.get('reason', '')}"
    return f"failed: {_cell(scan.get('error', ''), 200)}"


def _leak_section(scan: dict[str, Any]) -> list[str]:
    findings = scan.get("findings") or []
    if not findings:
        return []
    L = ["## ⚠️ Leak scan", "",
         "The executor's transcript shows signs that it looked for, or saw, material it should not have. "
         "These are pattern matches for a human to review; the score is unchanged.", "",
         "| Signal | What | Count | First seen | Excerpt |", "|---|---|---:|---|---|"]
    for f in findings:
        L.append(f"| {_LEAK_KINDS.get(f['kind'], f['kind'])} | {_cell(f['detail'], 160)} | {f.get('count', 1)} | "
                 f"{_cell(f['where'], 80)} | `{_cell(f['excerpt'], 200).replace('`', chr(39))}` |")
    return L + [""]


def _cmd(command: str, worktree: str | None) -> str:
    if not worktree:
        return command
    return short_summary("$ " + command, worktree)[2:]


def _na(v: Any) -> str:
    return "n/a" if v is None else f"{v:.1f}"


# ---------------------------------------------------------------------------
# Multi-trial runs (``evalfw run --trials k``)

_SHORT = {"met": "✅", "partially_met": "🟡", "not_met": "❌", "unverifiable": "❔", "blocked": "⛔", None: "·"}


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.0%}"


def _trials_header(r: dict[str, Any]) -> list[str]:
    agg, s = r["aggregate"], r["aggregate"]["score"]
    n, k = agg["trials_scored"], agg["trials_requested"]
    if not s["n"]:
        return [f"## Score: **not available** (run status: `{r['status']}`, {agg['trials_run']} of {k} trials run, none scored)", ""]
    spread = f" ± {s['se']:.1f} (SE)" if s.get("se") is not None else ""
    L = [
        f"## Score: **{s['mean']:.1f} / 100**{spread} over {n} trial{'s' if n != 1 else ''} "
        f"({agg['verdict']}: {agg['passes']} of {n} passed, threshold {agg['pass_threshold']:g})",
        "",
        "| Statistic | Value |",
        "|---|---:|",
        f"| Trials scored / run / requested | {n} / {agg['trials_run']} / {k} |",
        f"| Mean score | {s['mean']:.1f} |",
        *([f"| Standard deviation / standard error | {s['sd']:.1f} / {s['se']:.1f} |",
           f"| 95% confidence interval (t, df={n - 1}) | {s['ci95'][0]:.1f} – {s['ci95'][1]:.1f} |"] if s.get("se") is not None else []),
        f"| Median (min – max) | {s['median']:.1f} ({s['min']:.1f} – {s['max']:.1f}) |",
        f"| Pass rate | {_pct(agg['pass_rate'])} ({agg['passes']} / {n}) |",
        f"| pass@{n} (at least one of {n} attempts passes) | {_pct(agg['pass_at'].get(str(n)))} |",
        f"| pass^{n} (all {n} attempts pass) | {_pct(agg['pass_hat'].get(str(n)))} |",
        "",
        f"Verdict rule: {agg['verdict_rule']}. Each trial was run in a fresh clone and judged on its own; "
        "evalfw computed every score.",
        "",
    ]
    if n > 2:
        js = range(1, n + 1)
        L += ["| j | " + " | ".join(str(j) for j in js) + " |", "|---|" + "---:|" * n,
              "| pass@j | " + " | ".join(_pct(agg["pass_at"][str(j)]) for j in js) + " |",
              "| pass^j | " + " | ".join(_pct(agg["pass_hat"][str(j)]) for j in js) + " |", "",
              f"pass@j and pass^j are unbiased estimates from {n} trials: the chance that at least one, or all, "
              "of j fresh attempts would pass.", ""]
    if agg.get("gates_failed"):
        L += ["> **Gates failed:** " + ", ".join(f"{g} (in {c} trial{'s' if c != 1 else ''})"
                                                 for g, c in agg["gates_failed"].items()), ""]
    return L


def _trials_table(r: dict[str, Any]) -> list[str]:
    L = ["## Trials", "", "| Trial | Status | Score | Verdict | Executor | Duration | Changes | Leak signals | Report |",
         "|---:|---|---:|---|---|---:|---|---:|---|"]
    for t in r["trials"]:
        score = "n/a" if t["final"] is None else f"{t['final']:.1f}"
        verdict = (t["verdict"] or "n/a") + (f" (gate: {', '.join(t['gates_failed'])})" if t["gates_failed"] else "")
        changes = f"{t['files_changed']} files, +{t['insertions']}/-{t['deletions']}"
        dur = f"{t['executor_duration_s']:.0f}s" if t["executor_duration_s"] is not None else "n/a"
        rel = "/".join(t["report"].split("/")[-2:])  # trial-N/report.md, next to this report
        L.append(f"| {t['trial']} | {t['status']} | {score} | {verdict} | {t['executor_status']} | {dur} | {changes} | "
                 f"{t['leak_signals']} | [{rel}]({rel}) |")
    agg = r["aggregate"]
    L += ["", f"Executor tokens, all trials: {_fmt_tokens(agg['executor_usage_total'])}. "
          f"Judge tokens, all trials: {_fmt_tokens(agg['judge_usage_total'])}.", ""]
    return L


def _criteria_matrix(r: dict[str, Any]) -> list[str]:
    rows = r.get("criteria") or []
    if not rows:
        return []
    n = len(r["trials"])
    frozen = r.get("criteria_frozen_from_trial")
    intro = ("Every trial was graded against the same frozen rubric." if r.get("rubric") else
             f"The judge derived these criteria in trial {frozen}; every later trial was graded against them unchanged.")
    L = ["## Criteria across trials", "", intro, "",
         "| ID | Criterion | " + " | ".join(f"T{t['trial']}" for t in r["trials"]) + " | Met rate | Mean score | Stable |",
         "|---|---|" + "---|" * n + "---:|---:|---|"]
    for c in rows:
        cells = " | ".join(_SHORT.get(s, s) for s in c["statuses"])
        mean = "n/a" if c["mean_score"] is None else f"{c['mean_score']:.0f}"
        gate = " 🚧" if c.get("gate") else ""
        L.append(f"| {c['id']}{gate} | {_cell(c['criterion'], 120)} | {cells} | {_pct(c['met_rate'])} | {mean} | "
                 f"{'yes' if c['stable'] else '**no**'} |")
    unstable = [c["id"] for c in rows if not c["stable"]]
    L += ["", "Legend: ✅ met · 🟡 partially met · ❌ not met · ❔ unverifiable · ⛔ blocked by a prerequisite · "
          "· not graded (the trial has no verdict)."]
    if unstable:
        L += ["", f"Criteria with different outcomes across trials: {', '.join(unstable)}."]
    return L + [""]


def _synthesis(r: dict[str, Any]) -> list[str]:
    s = r.get("synthesis")
    if not s:
        return []
    L = ["## Cross-trial review", "",
         "A judge read all the trials side by side. It does not change any score.", "",
         s["summary"], "",
         f"Consistency across trials: **{s['consistency']}** · confidence: **{s['confidence']}**"
         + (f" · best trial: {s['best_trial']}" if s.get("best_trial") else "")
         + (f" · worst trial: {s['worst_trial']}" if s.get("worst_trial") else ""), ""]
    L += _bullets("Recurring strengths", s["recurring_strengths"])
    if s["recurring_failures"]:
        L += ["### Recurring failures", ""]
        for f in s["recurring_failures"]:
            where = ", ".join(filter(None, [
                ("trials " + ", ".join(map(str, f["trials"]))) if f["trials"] else "",
                ("criteria " + ", ".join(f["criteria"])) if f["criteria"] else ""]))
            L.append(f"- {f['issue']}" + (f" ({where})" if where else ""))
        L.append("")
    if s["divergences"]:
        L += ["### Where trials diverge", ""]
        for d in s["divergences"]:
            flag = " ⚠️ *inconsistent grading*" if d.get("grading_inconsistency") else ""
            L.append(f"- **{d['criterion']}**{flag}: {d['explanation']}")
        L.append("")
    if s["trial_notes"]:
        L += ["### Trial notes", "", *[f"- Trial {t['trial']}: {t['note']}" for t in s["trial_notes"]], ""]
    L += _bullets("Reliability risks", s["reliability_risks"])
    return L


def render_trials_markdown(r: dict[str, Any]) -> str:
    cfg = r["config"]
    answer_mode = cfg.get("output_kind") == "answer"
    L: list[str] = [f"# Eval report: {r['task']['title']} ({r['aggregate']['trials_requested']} trials)", ""]
    L += _trials_header(r)
    if r.get("error"):
        L += [f"> **Run stopped early** ({r['error']}) after {r['aggregate']['trials_run']} of "
              f"{r['aggregate']['trials_requested']} trials; the statistics cover the trials that finished.", ""]
    if r.get("warnings"):
        L += ["> **Warnings**", *[f"> - {w}" for w in r["warnings"]], ""]
    L += _synthesis(r)
    if answer_mode and r.get("question"):
        L += ["## Question", "", *[f"> {ln}" for ln in r["question"].strip().splitlines()], ""]
    L += _trials_table(r)
    L += _criteria_matrix(r)
    task, ws = r.get("task") or {}, r.get("workspace") or {}
    L += [
        "## Run",
        "",
        "| | |",
        "|---|---|",
        f"| Run ID | `{r['run_id']}` |",
        f"| Status | {r['status']} |",
        f"| Executor | {cfg['harness']} / `{cfg['model']}` |",
        f"| Judge | {cfg['judge_harness']} / `{cfg['judge_model']}` |",
        f"| Executor isolation | {_isolation(r.get('isolation') or {})} |",
        (f"| Task | `{task['dir']['dir']}` (rubric `{task['dir']['rubric_hash']}`) |" if task.get("dir") else
         f"| Expected outcomes | {'provided by user' if task.get('expected_provided') else 'not provided; derived by judge'} |"),
        *([f"| Prism Central | `{cfg['pc_host']}` |"] if cfg.get("pc_host") else []),
        f"| {'Agent under test' if answer_mode else 'Workspace'} | `{ws.get('source_root', '')}` @ "
        f"`{ws.get('source_head', '')[:12]}`" + _pinned(ws) + _history(ws) + " (every trial in a fresh clone) |",
        f"| Wall time | {r['wall_time_s']:.0f}s |",
        "",
    ]
    sj = r.get("synthesis_judge")
    if sj:
        L += [f"Cross-trial review: {sj.get('duration_s', 0):.0f}s, {_fmt_tokens(sj.get('usage', {}))}.", ""]
    L += ["## Artifacts", "", *[f"- {k}: `{v}`" for k, v in r["artifacts"].items()], ""]
    return "\n".join(L)
