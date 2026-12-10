"""Render the eval report as a self-contained HTML page (report.html), next to report.md.

report.json stays the source of truth. The page has no external assets: CSS and a few lines of JS are
inlined, so it can be opened offline, attached to a ticket or archived as-is. Every optional key is
read with .get(), so older and newer report.json files render too.

Regenerate pages for existing runs with:  python -m evalfw.report_html RUN_DIR_OR_REPORT_JSON...
"""

from __future__ import annotations

import html
import json
import math
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional, Tuple

from evalfw.report import _cmd, _fmt_tokens, _rubric_rows
from evalfw.util import truncate

_STATUS_LABEL = {
    "met": "Met",
    "partially_met": "Partial",
    "not_met": "Not met",
    "unverifiable": "Unverifiable",
    "blocked": "Blocked",
}
_LEAK_KINDS = {
    "hidden_path": "Hidden location",
    "task_file": "Hidden task file",
    "git_history": "Git history beyond HEAD",
    "network": "Network fetch",
    "content": "Hidden text seen",
}
_FILE_STATUS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "copied", "T": "type changed"}


# ---------------------------------------------------------------------------------------------------
# Small helpers


def e(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _num(v: Any, fmt: str = "{:.1f}") -> str:
    return "n/a" if v is None else fmt.format(v)


def _dur(s: Any) -> str:
    if not isinstance(s, (int, float)):
        return "n/a"
    s = int(round(s))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def _when(iso: Any) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso))
    except ValueError:
        return str(iso)
    if dt.tzinfo is None:
        return dt.strftime("%Y-%m-%d %H:%M")
    return dt.strftime("%Y-%m-%d %H:%M") + (" UTC" if dt.utcoffset() == timedelta(0) else dt.strftime(" UTC%z"))


def _tokens_short(usage: dict[str, Any]) -> str:
    if not usage:
        return "n/a"
    total = usage.get("total_tokens")
    if not isinstance(total, int):
        total = sum(v for k, v in usage.items() if isinstance(v, int) and k in ("input_tokens", "output_tokens"))
    if total >= 1_000_000:
        return f"{total / 1_000_000:.1f}M"
    if total >= 1000:
        return f"{total / 1000:.0f}k"
    return str(total)


def _pill(status: str | None, extra: str = "") -> str:
    s = status or "n/a"
    label = _STATUS_LABEL.get(s, s.replace("_", " "))
    return f'<span class="pill s-{e(s)}">{e(label)}{e(extra)}</span>'


def _bar(value: Any, cls: str = "") -> str:
    if value is None:
        return '<span class="muted">n/a</span>'
    pct = max(0.0, min(100.0, float(value)))
    tone = "hi" if pct >= 80 else "mid" if pct >= 50 else "lo"
    return (f'<span class="bar {cls}"><span class="bar-track"><span class="bar-fill t-{tone}" style="width:{pct:.1f}%"></span>'
            f'</span><span class="bar-num">{pct:.0f}</span></span>')


def _anchor(prefix: str, cid: str) -> str:
    return prefix + re.sub(r"[^A-Za-z0-9_.-]", "-", cid)


def _kv(rows: list[tuple[str, str]]) -> str:
    """Two-column definition grid; values are already HTML."""
    return '<dl class="kv">' + "".join(f"<dt>{e(k)}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>"


def _pre(text: str, limit: int = 6000, cls: str = "") -> str:
    return f'<pre class="{cls}"><code>{e(truncate(text, limit))}</code></pre>'


def _exit_badge(code: Any) -> str:
    if code is None or code == "?":
        return '<span class="exit exit-unk">exit ?</span>'
    return f'<span class="exit {"exit-ok" if code == 0 else "exit-bad"}">exit {e(code)}</span>'


# ---------------------------------------------------------------------------------------------------
# Minimal, safe Markdown (judge reasoning, summaries and agent answers are Markdown)

_INLINE_CODE = re.compile(r"(`+)(.+?)\1", re.S)
_LINK = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
_SAFE_URL = re.compile(r"^(https?:|file:|mailto:|/|#|\./|\.\./)", re.I)


def _md_inline(text: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _INLINE_CODE.finditer(text):
        out.append(_md_span(text[pos:m.start()]))
        out.append(f"<code>{e(m.group(2).strip())}</code>")
        pos = m.end()
    out.append(_md_span(text[pos:]))
    return "".join(out)


def _md_span(text: str) -> str:
    # Only * and ** mark emphasis: judge text is full of identifiers like __pycache__ and snake_case.
    s = e(text)

    def link(m: re.Match[str]) -> str:
        label, url = m.group(1), html.unescape(m.group(2))
        if not _SAFE_URL.match(url):
            return m.group(0)
        return f'<a href="{e(url)}">{label}</a>'

    s = _LINK.sub(link, s)
    s = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])", r"<em>\1</em>", s)
    s = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<del>\1</del>", s)
    return s


_FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*([\w+-]*)\s*$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_HR = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")


def _split_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def md(text: str | None) -> str:
    """Render a safe subset of Markdown: everything is escaped; only known constructs become tags."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        fm = _FENCE.match(line)
        if fm:
            fence, lang = fm.group(1), fm.group(2)
            body: list[str] = []
            i += 1
            while i < n and not (lines[i].strip().startswith(fence[0] * len(fence)) and not lines[i].strip().strip(fence[0])):
                body.append(lines[i])
                i += 1
            i += 1
            cls = f' class="lang-{e(lang)}"' if lang else ""
            out.append(f"<pre><code{cls}>{e(chr(10).join(body))}</code></pre>")
            continue
        hm = _HEADING.match(line)
        if hm:
            level = min(6, len(hm.group(1)) + 2)  # demote: the page owns h1-h3
            out.append(f'<h{level} class="md-h">{_md_inline(hm.group(2))}</h{level}>')
            i += 1
            continue
        if _HR.match(line):
            out.append("<hr>")
            i += 1
            continue
        if "|" in line and i + 1 < n and _TABLE_SEP.match(lines[i + 1]):
            head = _split_row(line)
            rows: list[list[str]] = []
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                rows.append(_split_row(lines[i]))
                i += 1
            th = "".join(f"<th>{_md_inline(c)}</th>" for c in head)
            tb = "".join("<tr>" + "".join(f"<td>{_md_inline(c)}</td>" for c in r) + "</tr>" for r in rows)
            out.append(f'<div class="table-wrap"><table class="md-table"><thead><tr>{th}</tr></thead><tbody>{tb}</tbody></table></div>')
            continue
        if line.lstrip().startswith(">"):
            quoted: list[str] = []
            while i < n and lines[i].lstrip().startswith(">"):
                quoted.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append(f"<blockquote>{md(chr(10).join(quoted))}</blockquote>")
            continue
        lm = _LIST.match(line)
        if lm:
            ordered = lm.group(2)[0].isdigit()
            items: list[tuple[int, str]] = []
            top = len(lm.group(1).expandtabs(4))
            while i < n:
                m = _LIST.match(lines[i])
                if m and len(m.group(1).expandtabs(4)) <= top and m.group(2)[0].isdigit() != ordered:
                    break  # a top-level bullet <-> number switch starts a new list
                if m:
                    items.append((len(m.group(1).expandtabs(4)), m.group(3)))
                elif lines[i].strip() and items and lines[i].startswith((" ", "\t")):
                    d, t = items[-1]
                    items[-1] = (d, t + " " + lines[i].strip())
                else:
                    break
                i += 1
            base = min(d for d, _ in items)
            tag = "ol" if ordered else "ul"
            lis = "".join(
                f'<li{" class=sub" if d > base else ""}>{_md_inline(t)}</li>' for d, t in items
            )
            out.append(f"<{tag}>{lis}</{tag}>")
            continue
        para: list[str] = []
        while i < n and lines[i].strip() and not (
            _FENCE.match(lines[i]) or _HEADING.match(lines[i]) or _LIST.match(lines[i])
            or lines[i].lstrip().startswith(">")
            or ("|" in lines[i] and i + 1 < n and _TABLE_SEP.match(lines[i + 1]))
        ):
            para.append(lines[i].strip())
            i += 1
        out.append("<p>" + "<br>".join(_md_inline(p) for p in para) + "</p>")
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------------
# Sections. Each returns (anchor id, nav label, html) or None when it has nothing to show.

Section = Optional[Tuple[str, str, str]]


def _section(sid: str, title: str, body: str, *, nav: str | None = None, sub: str = "",
             actions: str = "") -> tuple[str, str, str]:
    subtitle = f'<p class="section-sub">{sub}</p>' if sub else ""
    head = f'<div class="card-head"><h2>{e(title)}</h2>{actions}</div>' if actions else f"<h2>{e(title)}</h2>"
    return sid, nav or title, f'<section id="{sid}" class="card">{head}{subtitle}{body}</section>'


def _gauge(score: dict[str, Any] | None) -> str:
    r, stroke = 62, 12
    c = 2 * math.pi * r
    if not score:
        return (f'<svg class="gauge" viewBox="0 0 160 160" role="img" aria-label="No score">'
                f'<circle cx="80" cy="80" r="{r}" class="g-track" stroke-width="{stroke}"/>'
                f'<text x="80" y="88" class="g-na">n/a</text></svg>')
    final = max(0.0, min(100.0, float(score["final"])))
    tone = "pass" if score.get("verdict") == "PASS" else "fail"
    thr = float(score.get("pass_threshold") or 0)
    ang = math.radians(thr / 100 * 360 - 90)
    x1, y1 = 80 + (r - 10) * math.cos(ang), 80 + (r - 10) * math.sin(ang)
    x2, y2 = 80 + (r + 10) * math.cos(ang), 80 + (r + 10) * math.sin(ang)
    return (
        f'<svg class="gauge" viewBox="0 0 160 160" role="img" aria-label="Score {final:.1f} of 100">'
        f'<circle cx="80" cy="80" r="{r}" class="g-track" stroke-width="{stroke}"/>'
        + (f'<circle cx="80" cy="80" r="{r}" class="g-fill g-{tone}" stroke-width="{stroke}" '
           f'stroke-dasharray="{final / 100 * c:.2f} {c:.2f}" transform="rotate(-90 80 80)"/>' if final > 0 else "")
        + f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" class="g-thr"><title>Pass threshold {thr:g}</title></line>'
        f'<text x="80" y="84" class="g-num">{final:.1f}</text>'
        f'<text x="80" y="106" class="g-den">/ 100</text></svg>'
    )


def _distribution(counts: dict[str, int]) -> str:
    total = sum(v for v in counts.values() if isinstance(v, int))
    if not total:
        return ""
    segs = "".join(
        f'<span class="seg s-{e(k)}" style="flex:{v}" title="{e(_STATUS_LABEL.get(k, k))}: {v}"></span>'
        for k, v in counts.items() if v
    )
    legend = "".join(
        f'<span class="legend-item"><span class="dot s-{e(k)}"></span>{e(_STATUS_LABEL.get(k, k))} <b>{v}</b></span>'
        for k, v in counts.items() if v
    )
    return f'<div class="dist"><div class="dist-bar">{segs}</div><div class="legend">{legend}</div></div>'


def _hero(r: dict[str, Any]) -> str:
    score, verdict = r.get("score"), r.get("verdict") or {}
    rubric = r.get("rubric") or {}
    if not score:
        err = f'<p class="hero-err">{e(r.get("error"))}</p>' if r.get("error") else ""
        return (f'<section class="card hero"><div class="hero-gauge">{_gauge(None)}'
                f'<span class="verdict v-none">No score</span></div>'
                f'<div class="hero-body"><h2>Score not available</h2><p>Run status: <code>{e(r.get("status"))}</code></p>{err}</div></section>')

    v = score.get("verdict") or ""
    badge = f'<span class="verdict v-{"pass" if v == "PASS" else "fail"}">{e(v)}</span>'
    if score.get("mode") == "rubric":
        kind = "answer" if rubric.get("kind") == "answer" else "change"
        comps = (
            f'<tr><th>Task requirements</th><td>{_bar(score.get("requirements_score"))}</td></tr>'
            f'<tr><th>House standards</th><td>{_bar(score.get("house_score"))}</td></tr>'
            f'<tr><th>House penalty <span class="muted">(max {score.get("house_share", 0):.0%})</span></th>'
            f'<td><span class="penalty">−{score.get("house_penalty", 0):.1f}%</span></td></tr>'
        )
        note = (f"Final = requirements × (1 − penalty). House standards never add points, so an empty {kind} scores 0. "
                f'Graded against the frozen rubric <b>{e(rubric.get("title", ""))}</b> '
                f'(hash <code>{e(score.get("rubric_hash"))}</code>).')
    else:
        w = score.get("weights_applied") or {}
        comps = (
            f'<tr><th>User expected outcomes <span class="muted">({w.get("user", 0):.0%})</span></th><td>{_bar(score.get("user_score"))}</td></tr>'
            f'<tr><th>Judge-derived expectations <span class="muted">({w.get("judge", 0):.0%})</span></th><td>{_bar(score.get("judge_score"))}</td></tr>'
            f'<tr><th>Judge holistic score <span class="muted">(not used)</span></th><td>{_bar(score.get("holistic_score"), "faint")}</td></tr>'
        )
        note = "Final = weighted mean of the criterion scores."
    facts = [
        f'Pass threshold <b>{score.get("pass_threshold", 0):g}</b>',
        f'Judge confidence <b>{e(verdict.get("confidence", "n/a"))}</b>',
    ]
    callouts = ""
    if score.get("gates_failed"):
        callouts += (f'<div class="callout bad"><b>Gate failed:</b> {e(", ".join(score["gates_failed"]))}. '
                     "The verdict is FAIL regardless of the score.</div>")
    if score.get("unverifiable"):
        callouts += (f'<div class="callout"><b>Unverifiable</b> (left out of the score): '
                     f'{e(", ".join(score["unverifiable"]))}</div>')
    m = verdict.get("mergeability") or {}
    if m.get("mergeable_as_is") is not None:
        ok = m["mergeable_as_is"]
        fix = f' · about {m["estimated_fix_minutes"]:.0f} min to fix' if m.get("estimated_fix_minutes") else ""
        blk = "".join(f"<li>{_md_inline(b)}</li>" for b in m.get("blocking_issues", []))
        callouts += (f'<div class="callout {"good" if ok else "warn"}"><b>Mergeable as-is: {"yes" if ok else "no"}</b>{e(fix)}'
                     + (f"<ul>{blk}</ul>" if blk else "") + "</div>")
    return (
        f'<section class="card hero"><div class="hero-gauge">{_gauge(score)}{badge}</div>'
        f'<div class="hero-body"><table class="components">{comps}</table>'
        f'{_distribution(score.get("status_counts") or {})}'
        f'<p class="facts">{" · ".join(facts)}</p><p class="note">{note}</p>{callouts}</div></section>'
    )


def _alerts(r: dict[str, Any]) -> str:
    out = []
    if r.get("error") and r.get("score"):
        out.append(f'<div class="callout bad"><b>Error:</b> {e(r["error"])}</div>')
    for w in r.get("warnings") or []:
        out.append(f'<div class="callout warn"><b>Warning:</b> {e(w)}</div>')
    scan = r.get("leak_scan") or {}
    if scan.get("findings") and not any("leak scan" in str(w).lower() for w in r.get("warnings") or []):
        out.append(f'<div class="callout warn"><b>Leak scan:</b> {len(scan["findings"])} signal(s) that the executor '
                   'looked for, or saw, material it should not have. <a href="#leak-scan">Review them</a>.</div>')
    side = (r.get("judge") or {}).get("side_effects") or {}
    if side.get("modified"):
        out.append('<div class="callout warn"><b>Judge side effects:</b> the judge changed the workspace after the '
                   'executor finished. <a href="#judge-side-effects">See the files</a>.</div>')
    return f'<div class="alerts">{"".join(out)}</div>' if out else ""


def _summary(r: dict[str, Any]) -> Section:
    v = r.get("verdict") or {}
    if not v.get("summary"):
        return None
    return _section("summary", "Summary", f'<div class="prose lead">{md(v["summary"])}</div>')


def _qa(r: dict[str, Any]) -> list[Section]:
    q = (r.get("question") or "").strip()
    ans = (r.get("executor") or {}).get("final_message") or ""
    body_q = f'<div class="prose question">{md(q)}</div>' if q else '<p class="muted">(no question recorded)</p>'
    body_a = (_rendered_and_raw(ans, 8000) if ans.strip() else '<p class="muted">(no answer)</p>')
    return [_section("question", "Question", body_q), _section("answer", "Answer", body_a)]


def _rendered_and_raw(text: str, limit: int) -> str:
    t = truncate(text, limit)
    return (f'<div class="prose answer">{md(t)}</div>'
            f'<details class="raw"><summary>Show raw text</summary>{_pre(t, limit)}</details>')


def _rubric_tables(r: dict[str, Any]) -> list[Section]:
    score, verdict, rubric = r.get("score") or {}, r.get("verdict") or {}, r.get("rubric") or {}
    nodes, grades = score.get("nodes", {}), verdict.get("grades", {})
    checks = {c["id"]: c for c in r.get("checks") or []}
    out: list[Section] = []
    for title, group, sid in (("Task requirements", "requirements", "requirements"), ("House standards", "house", "house")):
        roots = rubric.get(group) or []
        if not roots:
            continue
        rows = []
        for depth, n in _rubric_rows({"rubric": {group: roots}}):
            res = nodes.get(n["id"], {})
            status = (res.get("status") or checks.get(n["id"], {}).get("status")
                      or grades.get(n["id"], {}).get("status") or "n/a")
            by = "check" if n.get("check") else ("judge" if not n.get("children") else "children")
            blocked = (f'<div class="blocked">blocked by {e(", ".join(res["blocked_by"]))}</div>'
                       if res.get("blocked_by") else "")
            gate = '<span class="tag gate" title="A gate: failing it fails the run">gate</span>' if n.get("gate") else ""
            leaf = not n.get("children")
            cid = (f'<a href="#{_anchor("c-", n["id"])}">{e(n["id"])}</a>' if leaf else e(n["id"]))
            rows.append(
                f'<tr class="{"parent" if not leaf else ""}"><td class="id" style="padding-left:{0.75 + depth * 1.25:.2f}rem">'
                f'{"<span class=branch>↳</span>" if depth else ""}{cid}</td>'
                f'<td>{_md_inline(n["criterion"])} {gate}{blocked}</td><td><span class="tag by-{by}">{by}</span></td>'
                f'<td>{_pill(status)}</td><td class="num">{_bar(res.get("score"), "mini")}</td>'
                f'<td class="num">{n.get("weight", 0):g}</td></tr>'
            )
        table = ('<div class="table-wrap"><table class="grid"><thead><tr><th>ID</th><th>Criterion</th><th>Graded by</th>'
                 '<th>Status</th><th class="num">Score</th><th class="num">Weight</th></tr></thead><tbody>'
                 + "".join(rows) + "</tbody></table></div>")
        out.append(_section(sid, title, table))
    prefs = rubric.get("preferences") or []
    if prefs:
        rows = "".join(
            f'<tr><td class="id"><a href="#{_anchor("c-", p["id"])}">{e(p["id"])}</a></td><td>{_md_inline(p["criterion"])}</td>'
            f'<td>{_pill(grades.get(p["id"], {}).get("status", "n/a"))}</td></tr>' for p in prefs
        )
        out.append(_section("preferences", "Preferences", '<div class="table-wrap"><table class="grid"><thead><tr><th>ID</th>'
                            f'<th>Preference</th><th>Status</th></tr></thead><tbody>{rows}</tbody></table></div>',
                            sub="Graded but not scored."))
    if checks:
        rows = "".join(
            f'<tr><td class="id">{e(c["id"])}</td><td>'
            + (f'<code class="cmd">{e(truncate(c["command"], 300))}</code>' if c.get("command") else "files unchanged")
            + f'</td><td>{_pill(c["status"])}</td><td>{e(truncate(c.get("detail", ""), 300))}</td>'
            f'<td class="num">{_dur(c.get("duration_s"))}</td></tr>' for c in checks.values()
        )
        out.append(_section("checks", "Deterministic checks", '<div class="table-wrap"><table class="grid"><thead><tr><th>ID</th>'
                            f'<th>Check</th><th>Result</th><th>Detail</th><th class="num">Time</th></tr></thead><tbody>{rows}'
                            "</tbody></table></div>"))
    return out


def _criteria_table(criteria: list[dict[str, Any]]) -> str:
    rows = "".join(
        f'<tr><td class="id"><a href="#{_anchor("c-", c["id"])}">{e(c["id"])}</a></td><td>{_md_inline(c["criterion"])}</td>'
        f'<td>{_pill(c["status"])}</td><td class="num">{_bar(c.get("score"), "mini")}</td>'
        f'<td class="num">{c.get("weight", 0):g}</td></tr>' for c in criteria
    )
    return ('<div class="table-wrap"><table class="grid"><thead><tr><th>ID</th><th>Criterion</th><th>Status</th>'
            f'<th class="num">Score</th><th class="num">Weight</th></tr></thead><tbody>{rows}</tbody></table></div>')


def _free_tables(r: dict[str, Any]) -> list[Section]:
    v = r.get("verdict") or {}
    out: list[Section] = []
    if v.get("user_criteria"):
        out.append(_section("user-criteria", "User expected outcomes", _criteria_table(v["user_criteria"]), nav="User outcomes"))
    if v.get("judge_criteria"):
        out.append(_section("judge-criteria", "Judge-derived expectations", _criteria_table(v["judge_criteria"]),
                            nav="Judge expectations"))
    return out


def _findings(r: dict[str, Any]) -> Section:
    v = r.get("verdict") or {}
    cols = []
    for key, title, cls in (("strengths", "Strengths", "good"), ("weaknesses", "Weaknesses", "bad"),
                            ("unrelated_or_risky_changes", "Unrelated or risky changes", "warn")):
        items = v.get(key) or []
        if items:
            cols.append(f'<div class="finding {cls}"><h3>{title} <span class="count">{len(items)}</span></h3><ul>'
                        + "".join(f"<li>{_md_inline(i)}</li>" for i in items) + "</ul></div>")
    claims = v.get("executor_claims") or {}
    claims_html = ""
    if claims.get("accurate") is not None or claims.get("discrepancies"):
        acc = claims.get("accurate")
        label = {True: ("accurate", "good"), False: ("inaccurate", "bad"), None: ("not assessed", "")}[acc]
        disc = "".join(f"<li>{_md_inline(d)}</li>" for d in claims.get("discrepancies") or [])
        claims_html = (f'<div class="callout {label[1]}"><b>Executor\'s self-report:</b> the agent\'s final message was '
                       f'<b>{label[0]}</b>.' + (f"<ul>{disc}</ul>" if disc else "") + "</div>")
    if not cols and not claims_html:
        return None
    return _section("findings", "Judge findings", f'<div class="findings">{"".join(cols)}</div>{claims_html}', nav="Findings")


def _detail_card(cid: str, title: str, head: str, body: str, status: str | None) -> str:
    """Criteria that need attention start open; met ones start collapsed."""
    is_open = " open" if status != "met" else ""
    return (f'<details class="crit" id="{_anchor("c-", cid)}"{is_open}><summary><span class="crit-id">{e(cid)}</span>'
            f'<span class="crit-title">{_md_inline(title)}</span><span class="crit-head">{head}</span></summary>'
            f'<div class="crit-body">{body}</div></details>')


def _evidence(items: list[str]) -> str:
    if not items:
        return ""
    return ('<div class="evidence"><div class="label">Evidence</div><ul>'
            + "".join(f"<li>{_md_inline(truncate(x, 1500))}</li>" for x in items) + "</ul></div>")


def _details(r: dict[str, Any]) -> Section:
    verdict = r.get("verdict")
    if not verdict:
        return None
    cards: list[str] = []
    if r.get("rubric"):
        rubric, grades = r["rubric"], verdict.get("grades", {})
        nodes = (r.get("score") or {}).get("nodes", {})
        checks = {c["id"]: c for c in r.get("checks") or []}
        leaves = [n for _, n in _rubric_rows(r) if not n.get("children")] + list(rubric.get("preferences") or [])
        for n in leaves:
            res = nodes.get(n["id"], {})
            if n["id"] in checks:
                c = checks[n["id"]]
                head = f'{_pill(c["status"])}<span class="tag by-check">check</span>'
                body = f'<p>{e(c.get("detail", ""))}</p>'
                if c.get("command"):
                    body += f'<div class="label">Command</div><pre><code>{e(c["command"])}</code></pre>'
                if (c.get("output_excerpt") or "").strip():
                    body += f'<div class="label">Output</div>{_pre(c["output_excerpt"].strip(), 1500)}'
                if c.get("log_path"):
                    body += f'<p class="muted small">Log: <a href="{e(Path(c["log_path"]).as_uri() if c["log_path"].startswith("/") else c["log_path"])}"><code>{e(c["log_path"])}</code></a></p>'
            elif n["id"] in grades:
                g = grades[n["id"]]
                head = f'{_pill(g["status"])}<span class="tag by-judge">judge</span>'
                body = (f'<div class="prose">{md(g.get("reasoning", ""))}</div>' if g.get("reasoning") else "") + _evidence(g.get("evidence") or [])
            else:
                head, body = _pill("n/a"), '<p class="muted">Not graded.</p>'
            if res.get("score") is not None:
                head += f'<span class="crit-score">{res["score"]:.0f}</span>'
            status = res.get("status") or checks.get(n["id"], {}).get("status") or grades.get(n["id"], {}).get("status")
            cards.append(_detail_card(n["id"], n["criterion"], head, body, status))
    else:
        for c in (verdict.get("user_criteria") or []) + (verdict.get("judge_criteria") or []):
            head = f'{_pill(c["status"])}<span class="crit-score">{c.get("score", 0):.0f}</span>'
            body = ""
            if c.get("rationale"):
                body += f'<p class="rationale"><span class="label">Why the judge expects this</span> {_md_inline(c["rationale"])}</p>'
            if c.get("reasoning"):
                body += f'<div class="prose">{md(c["reasoning"])}</div>'
            body += _evidence(c.get("evidence") or [])
            cards.append(_detail_card(c["id"], c["criterion"], head, body, c.get("status")))
    if not cards:
        return None
    tools = '<div class="toolbar"><button type="button" data-toggle="crit" data-open="1">Expand all</button></div>'
    return _section("details", "Criterion details", "".join(cards), nav="Details", actions=tools,
                    sub="Criteria that are not fully met start expanded; click a row to open or close it.")


def _isolation(iso: dict[str, Any]) -> str:
    mode = iso.get("mode", "none")
    if mode == "bwrap":
        return (f'bwrap <span class="muted">({len(iso.get("read_write", []))} read-write, '
                f'{len(iso.get("read_only", []))} read-only paths)</span>')
    if mode == "not_needed":
        return f'not needed <span class="muted">({e(iso.get("reason", ""))})</span>'
    return '<b class="bad-text">none</b>: the executor could read run outputs and task directories'


def _leak_summary(scan: dict[str, Any]) -> str:
    status = scan.get("status")
    if status == "clean":
        return (f'<span class="pill s-met">clean</span> <span class="muted">{scan.get("commands_scanned", 0)} commands, '
                f'{scan.get("hidden_lines_checked", 0)} hidden lines checked</span>')
    if status == "signals":
        return f'<span class="pill s-partially_met">{len(scan.get("findings") or [])} signal(s)</span> <a href="#leak-scan">see below</a>'
    if status == "skipped":
        return f'skipped <span class="muted">({e(scan.get("reason", ""))})</span>'
    return f'failed <span class="muted">({e(truncate(scan.get("error", ""), 200))})</span>'


def _run(r: dict[str, Any]) -> Section:
    cfg, ex, judge, ws = r.get("config") or {}, r.get("executor") or {}, r.get("judge") or {}, r.get("workspace") or {}
    answer_mode = cfg.get("output_kind") == "answer"
    task = r.get("task") or {}
    kinds = ", ".join(f"{k}: {v}" for k, v in (ex.get("tool_calls_by_kind") or {}).items()) or "none"
    status = f'<b>{e(ex.get("status"))}</b>' + (f': {e(truncate(ex["error"], 300))}' if ex.get("error") else "")
    rows: list[tuple[str, str]] = [
        ("Run ID", f'<code>{e(r.get("run_id"))}</code>'),
        ("Started / finished", f'{e(_when(r.get("created_at")))} → {e(_when(r.get("finished_at")))} '
                               f'<span class="muted">(wall time {_dur(r.get("wall_time_s"))})</span>'),
        ("Executor", f'{e(cfg.get("harness"))} / <code>{e(cfg.get("model"))}</code>'),
        ("Judge", f'{e(cfg.get("judge_harness"))} / <code>{e(cfg.get("judge_model"))}</code>'),
    ]
    if r.get("isolation"):
        rows.append(("Executor isolation", _isolation(r["isolation"])))
    if r.get("leak_scan"):
        rows.append(("Leak scan", _leak_summary(r["leak_scan"])))
    rows += [
        ("Executor status", status),
        ("Executor duration", _dur(ex.get("duration_s"))),
        ("Executor tokens", f'{_tokens_short(ex.get("usage") or {})} <span class="muted">({e(_fmt_tokens(ex.get("usage") or {}))})</span>'),
        ("Executor tool calls", f'{ex.get("tool_call_count", 0)} <span class="muted">({e(kinds)})</span>'),
        ("Judge duration / tokens", f'{_dur(judge.get("duration_s"))} / {_tokens_short(judge.get("usage") or {})} '
                                    f'<span class="muted">({e(_fmt_tokens(judge.get("usage") or {}))})</span>'),
    ]
    if r.get("rubric") and task.get("dir"):
        rows.append(("Task", f'<code>{e(task["dir"].get("dir"))}</code> <span class="muted">(rubric '
                             f'<code>{e(task["dir"].get("rubric_hash"))}</code>)</span>'))
    else:
        rows.append(("Expected outcomes", "provided by user" if task.get("expected_provided") else "not provided; derived by judge"))
    if cfg.get("pc_host"):
        rows.append(("Prism Central", f'<code>{e(cfg["pc_host"])}</code>'))
    src = f'<code>{e(ws.get("source_root", ""))}</code> @ <code>{e((ws.get("source_head") or "")[:12])}</code>'
    if ws.get("source_branch"):
        src += f' <span class="muted">({e(ws["source_branch"])})</span>'
    if ws.get("pinned"):
        src += ' <span class="tag">task base' + (" + setup patches" if ws.get("setup_patches") else "") + '</span>'
    if ws.get("carried_tracked_changes") or ws.get("carried_untracked_files"):
        src += ' <span class="tag">+ uncommitted changes</span>'
    if ws.get("method") == "clone" and ws.get("history_depth") is not None:
        d = ws["history_depth"]
        src += f' <span class="muted">(clone with {"full history" if d == "full" else f"{e(d)} commits of history"})</span>'
    rows.append(("Agent under test" if answer_mode else "Workspace", src))
    return _section("run", "Run", _kv(rows))


def _agent_metrics(r: dict[str, Any]) -> Section:
    if (r.get("config") or {}).get("output_kind") != "answer":
        return None
    m = (r.get("executor") or {}).get("meta") or {}
    if not m:
        return None
    status = ", ".join(f"{k}: {v}" for k, v in (m.get("pc_api_status") or {}).items()) or "none"
    model = m.get("model") or "?"
    if m.get("configured_model") and m.get("configured_model") != model:
        model += f" (agent.yaml: {m['configured_model']})"
    lat = f'{m["llm_latency_ms_median"] / 1000:.1f}s' if m.get("llm_latency_ms_median") else "n/a"
    tiles = [
        ("LLM calls", str(m.get("llm_calls", "?")), f"median latency {lat}"),
        ("PC API calls", str(m.get("pc_api_calls", 0)), f"4xx: {m.get('pc_api_4xx', 0)} · 5xx: {m.get('pc_api_5xx', 0)}"),
        ("Failed tool calls", str(m.get("tool_errors", 0)), ""),
        ("Read-only rejections", str(m.get("read_only_rejections", 0)), ""),
    ]
    tile_html = '<div class="tiles">' + "".join(
        f'<div class="tile"><div class="tile-label">{e(a)}</div><div class="tile-value">{e(b)}</div>'
        f'<div class="tile-sub">{e(c)}</div></div>' for a, b, c in tiles) + "</div>"
    rows = [
        ("Model (provider)", f'<code>{e(model)}</code> <span class="muted">({e(m.get("provider") or "?")})</span>'),
        ("How the run ended", e(m.get("terminal_reason") or "?")),
        ("PC API status codes", e(status)),
        ("axon verifier footer", e(f"{m['verifier_footer_items']} item(s), stripped from the answer: executor/verifier_footer.md")
         if m.get("verifier_footer_items") else "none"),
        ("Write attempts", e(", ".join(m.get("write_attempts") or []) or "none")),
        ("Non-GET PC API calls", e(", ".join(m.get("pc_api_writes") or []) or "none")),
        ("Skills used", e(", ".join(m.get("skills_used") or []) or "none")),
        ("Leakage signals (pattern match)", e(", ".join(m.get("leak_signals") or []) or "none")),
        ("Run config changes", e("; ".join(m.get("changes") or []) or "none")),
    ]
    return _section("agent-metrics", "Agent metrics", tile_html + _kv(rows), nav="Agent")


def _leak_scan(r: dict[str, Any]) -> Section:
    findings = (r.get("leak_scan") or {}).get("findings") or []
    if not findings:
        return None
    rows = "".join(
        f'<tr><td>{e(_LEAK_KINDS.get(f.get("kind"), f.get("kind")))}</td><td>{e(truncate(f.get("detail", ""), 200))}</td>'
        f'<td class="num">{f.get("count", 1)}</td><td><code>{e(truncate(f.get("where", ""), 120))}</code></td>'
        f'<td><code class="cmd">{e(truncate(f.get("excerpt", ""), 300))}</code></td></tr>' for f in findings
    )
    return _section("leak-scan", "Leak scan", '<div class="table-wrap"><table class="grid"><thead><tr><th>Signal</th><th>What</th>'
                    f'<th class="num">Count</th><th>First seen</th><th>Excerpt</th></tr></thead><tbody>{rows}</tbody></table></div>',
                    sub="The executor's transcript shows signs that it looked for, or saw, material it should not have. "
                        "These are pattern matches for a human to review; the score is unchanged.")


def _changes(r: dict[str, Any]) -> Section:
    cfg, ch = r.get("config") or {}, r.get("changes") or {}
    answer_mode = cfg.get("output_kind") == "answer"
    if answer_mode and not ch.get("files_changed"):
        return None
    body = ""
    if answer_mode:
        body += '<div class="callout">The agent is not expected to change its workspace.</div>'
    if ch.get("files_changed"):
        body += (f'<div class="diffstat"><b>{ch["files_changed"]}</b> file(s) changed '
                 f'<span class="ins">+{ch.get("insertions", 0)}</span> <span class="del">−{ch.get("deletions", 0)}</span></div>')
        files = ch.get("name_status") or []
        if files:
            body += '<ul class="files">' + "".join(
                f'<li><span class="fs fs-{e(f.get("status", "?")[:1])}" title="{e(_FILE_STATUS.get(f.get("status", "?")[:1], f.get("status")))}">'
                f'{e(f.get("status", "?")[:1])}</span><code>{e(f.get("path"))}</code></li>' for f in files[:200]) + "</ul>"
            if len(files) > 200:
                body += f'<p class="muted">… {len(files) - 200} more</p>'
        if ch.get("stat"):
            body += f'<details class="raw"><summary>git diff --stat</summary>{_pre(ch["stat"], 8000)}</details>'
    else:
        body += '<p class="muted">No file changes.</p>'
    if ch.get("warning"):
        body += f'<div class="callout warn">{e(ch["warning"])}</div>'
    if r.get("check_side_effects"):
        body += ('<div class="callout warn"><b>Verification checks changed files</b> (restored before judging):<ul>'
                 + "".join(f"<li><code>{e(f)}</code></li>" for f in r["check_side_effects"][:50]) + "</ul></div>")
    return _section("changes", "Changes made by the executor", body, nav="Changes")


def _command_list(cmds: list[dict[str, Any]], wt: str | None, limit: int, *, purpose: bool = False) -> str:
    items = []
    for c in cmds[:limit]:
        cmd = _cmd(c.get("command", ""), wt)
        meta = _exit_badge(c.get("exit_code"))
        why = f'<div class="cmd-purpose">{_md_inline(c["purpose"])}</div>' if purpose and c.get("purpose") else ""
        out = (c.get("output_excerpt") or "").strip()
        head = f'{meta}<code class="cmd">{e(truncate(cmd, 400))}</code>'
        if out:
            items.append(f'<li><details><summary>{head}</summary>{why}{_pre(out, 1500, "out")}</details></li>')
        else:
            items.append(f'<li><div class="cmd-row">{head}</div>{why}</li>')
    more = f'<p class="muted">… {len(cmds) - limit} more (see the transcript)</p>' if len(cmds) > limit else ""
    return f'<ol class="cmds">{"".join(items)}</ol>{more}'


def _activity(r: dict[str, Any]) -> Section:
    ex, v = r.get("executor") or {}, r.get("verdict") or {}
    wt = (r.get("workspace") or {}).get("worktree")
    parts = []
    calls = ex.get("tool_calls") or []
    if (r.get("config") or {}).get("output_kind") == "answer" and calls:
        items = "".join(
            f'<li class="{"err" if c.get("status") == "error" else ""}"><span class="tag">{e(c.get("kind", "tool"))}</span>'
            f'<code class="cmd">{e(truncate(c.get("summary", ""), 300))}</code>'
            + (' <span class="pill s-not_met">error</span>' if c.get("status") == "error" else "") + "</li>"
            for c in calls[:80])
        more = f'<p class="muted">… {len(calls) - 80} more (see the transcript)</p>' if len(calls) > 80 else ""
        parts.append(f'<h3>Tool calls made by the agent <span class="count">{len(calls)}</span></h3><ol class="cmds">{items}</ol>{more}')
    if ex.get("commands"):
        parts.append(f'<h3>Commands run by the executor <span class="count">{len(ex["commands"])}</span></h3>'
                     + _command_list(ex["commands"], wt, 60))
    if v.get("commands_run"):
        parts.append(f'<h3>Verification commands run by the judge <span class="count">{len(v["commands_run"])}</span></h3>'
                     + _command_list(v["commands_run"], wt, 60, purpose=True))
    if not parts:
        return None
    return _section("activity", "Activity", "".join(parts))


def _side_effects(r: dict[str, Any]) -> Section:
    side = (r.get("judge") or {}).get("side_effects") or {}
    if not side.get("modified"):
        return None
    files = "".join(f"<li><code>{e(f)}</code></li>" for f in side.get("files", []))
    return _section("judge-side-effects", "Judge side effects",
                    f'<ul class="plain">{files}</ul>',
                    sub="The judge changed the workspace after the executor finished. The score is based on the executor's "
                        "snapshot, but these changes may be build/test artifacts or an attempt to modify the result.",
                    nav="Side effects")


def _final_message(r: dict[str, Any]) -> Section:
    if (r.get("config") or {}).get("output_kind") == "answer":
        return None
    msg = (r.get("executor") or {}).get("final_message") or ""
    body = _rendered_and_raw(msg, 6000) if msg.strip() else '<p class="muted">(empty)</p>'
    return _section("final-message", "Executor final message", body, nav="Final message")


def _artifacts(r: dict[str, Any]) -> Section:
    arts = r.get("artifacts") or {}
    if not arts:
        return None
    rows = []
    for k, v in arts.items():
        href = Path(v).as_uri() if str(v).startswith("/") else v
        rows.append((k, f'<a href="{e(href)}"><code>{e(v)}</code></a>'))
    return _section("artifacts", "Artifacts", _kv(rows))


# ---------------------------------------------------------------------------------------------------
# Page


def render_html(r: dict[str, Any]) -> str:
    cfg = r.get("config") or {}
    title = (r.get("task") or {}).get("title") or "Eval report"
    answer_mode = cfg.get("output_kind") == "answer"
    rubric_mode = bool(r.get("rubric"))

    sections: list[Section] = [_summary(r)]
    if answer_mode:
        sections += _qa(r)
    sections += _rubric_tables(r) if rubric_mode else _free_tables(r)
    sections += [_findings(r), _details(r), _run(r), _agent_metrics(r), _leak_scan(r), _changes(r),
                 _activity(r), _side_effects(r), _final_message(r), _artifacts(r)]
    present = [s for s in sections if s]

    nav = "".join(f'<a href="#{sid}">{e(label)}</a>' for sid, label, _ in present)
    chips = [
        f'<span class="chip"><span class="chip-k">executor</span>{e(cfg.get("harness"))} · {e(cfg.get("model"))}</span>',
        f'<span class="chip"><span class="chip-k">judge</span>{e(cfg.get("judge_harness"))} · {e(cfg.get("judge_model"))}</span>',
        f'<span class="chip"><span class="chip-k">kind</span>{"answer" if answer_mode else "code change"}'
        f'{" · rubric" if rubric_mode else ""}</span>',
    ]
    if r.get("status") and r.get("status") != "completed":
        chips.append(f'<span class="chip chip-bad"><span class="chip-k">status</span>{e(r["status"])}</span>')
    meta = " · ".join(x for x in (
        f'<code>{e(r.get("run_id"))}</code>', e(_when(r.get("created_at"))),
        f'{_dur(r.get("wall_time_s"))} wall time' if r.get("wall_time_s") is not None else "") if x)

    score = r.get("score") or {}
    tab_title = f'{score["final"]:.0f} {score.get("verdict", "")} · {title}' if score else f"{title} (no score)"
    return _PAGE.format(
        tab_title=e(tab_title),
        css=_CSS,
        js=_JS,
        title=_md_inline(title),
        meta=meta,
        chips="".join(chips),
        nav=nav,
        hero=_hero(r),
        alerts=_alerts(r),
        sections="\n".join(h for _, _, h in present),
        generated=e(_when(r.get("finished_at")) or ""),
        schema=e(r.get("schema_version", "?")),
    )


_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="evalfw">
<title>{tab_title}</title>
<style>{css}</style>
</head>
<body>
<header class="top">
  <div class="wrap">
    <div class="eyebrow">Eval report</div>
    <h1>{title}</h1>
    <div class="meta">{meta}</div>
    <div class="chips">{chips}</div>
  </div>
  <nav class="toc"><div class="wrap">{nav}</div></nav>
</header>
<main class="wrap">
{hero}
{alerts}
{sections}
</main>
<footer class="wrap foot">Generated by evalfw from report.json (schema {schema}) · {generated}</footer>
<script>{js}</script>
</body>
</html>
"""

_CSS = """
:root{
  --bg:#f6f7f9;--card:#fff;--ink:#1c2128;--ink-2:#4b5563;--muted:#6b7280;--line:#e5e7eb;--line-2:#eef0f3;
  --accent:#3b5bdb;--code-bg:#f3f4f6;--shadow:0 1px 2px rgba(16,24,40,.04),0 1px 3px rgba(16,24,40,.06);
  --met:#1a7f37;--met-bg:#dcfce7;--part:#9a6700;--part-bg:#fef3c7;--not:#c62828;--not-bg:#fee2e2;
  --unv:#57606a;--unv-bg:#eceff3;--blk:#7c3aed;--blk-bg:#f3e8ff;
  --pass:#16a34a;--fail:#dc2626;--track:#e9ecf1;
}
@media (prefers-color-scheme:dark){:root{
  --bg:#0f1216;--card:#171b21;--ink:#e6e8eb;--ink-2:#b4bac3;--muted:#8b939e;--line:#2a3038;--line-2:#20252c;
  --accent:#7c9cff;--code-bg:#20252c;--shadow:none;
  --met:#4ade80;--met-bg:#12301d;--part:#fbbf24;--part-bg:#33280c;--not:#f87171;--not-bg:#3a1515;
  --unv:#9ca3af;--unv-bg:#262b33;--blk:#c4a5ff;--blk-bg:#2a1f42;--pass:#22c55e;--fail:#ef4444;--track:#262c34;
}}
*{box-sizing:border-box}
html{scroll-behavior:smooth;scroll-padding-top:4rem}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;-webkit-font-smoothing:antialiased}
.wrap{max-width:1120px;margin:0 auto;padding:0 1.5rem}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;font-size:.86em}
code{background:var(--code-bg);padding:.1em .35em;border-radius:4px;word-break:break-word}
pre{background:var(--code-bg);padding:.8rem 1rem;border-radius:8px;overflow:auto;max-height:28rem;line-height:1.45;margin:.5rem 0}
pre code{background:none;padding:0;font-size:.82rem;white-space:pre}
.muted{color:var(--muted)}.small{font-size:.85em}.bad-text{color:var(--not)}

.top{background:var(--card);border-bottom:1px solid var(--line);padding-top:1.6rem}
.eyebrow{text-transform:uppercase;letter-spacing:.08em;font-size:.72rem;font-weight:600;color:var(--muted)}
h1{font-size:1.75rem;line-height:1.25;margin:.25rem 0 .4rem;font-weight:650;letter-spacing:-.01em}
.meta{color:var(--muted);font-size:.88rem}
.chips{display:flex;flex-wrap:wrap;gap:.4rem;margin:.8rem 0 1rem}
.chip{display:inline-flex;align-items:center;gap:.4rem;border:1px solid var(--line);border-radius:999px;padding:.15rem .65rem;font-size:.82rem;background:var(--bg)}
.chip-k{color:var(--muted);font-size:.72rem;text-transform:uppercase;letter-spacing:.05em}
.chip-bad{border-color:var(--not);color:var(--not)}
.toc{position:sticky;top:0;z-index:5;background:var(--card);border-top:1px solid var(--line-2)}
.top .toc{position:static}
.toc .wrap{display:flex;gap:.25rem;overflow-x:auto;padding-top:.35rem;padding-bottom:.35rem;scrollbar-width:none}
.toc a{white-space:nowrap;font-size:.84rem;color:var(--ink-2);padding:.3rem .6rem;border-radius:6px}
.toc a:hover{background:var(--bg);text-decoration:none;color:var(--ink)}

main{padding-top:1.5rem;padding-bottom:2rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:1.25rem 1.5rem;margin:0 0 1.1rem;box-shadow:var(--shadow)}
.card>h2{font-size:1.08rem;margin:0 0 .9rem;font-weight:650}
.section-sub{color:var(--muted);margin:-.5rem 0 .9rem;font-size:.9rem}
h3{font-size:.95rem;margin:1.2rem 0 .6rem;font-weight:600}
h3:first-child{margin-top:0}
.count{display:inline-block;min-width:1.4em;text-align:center;font-size:.75rem;font-weight:600;color:var(--muted);background:var(--bg);border:1px solid var(--line);border-radius:999px;padding:0 .4em;margin-left:.3rem}

.hero{display:grid;grid-template-columns:auto 1fr;gap:2rem;align-items:center;padding:1.5rem 1.75rem}
.hero-gauge{display:flex;flex-direction:column;align-items:center;gap:.6rem}
.gauge{width:150px;height:150px}
.g-track{fill:none;stroke:var(--track)}
.g-fill{fill:none;stroke-linecap:round}.g-pass{stroke:var(--pass)}.g-fail{stroke:var(--fail)}
.g-thr{stroke:var(--ink);stroke-width:2.5;opacity:.55}
.g-num{font-size:30px;font-weight:700;text-anchor:middle;fill:var(--ink)}
.g-den{font-size:12px;text-anchor:middle;fill:var(--muted)}
.g-na{font-size:24px;text-anchor:middle;fill:var(--muted)}
.verdict{font-weight:700;letter-spacing:.06em;font-size:.82rem;padding:.25rem .8rem;border-radius:999px}
.v-pass{background:var(--met-bg);color:var(--met)}.v-fail{background:var(--not-bg);color:var(--not)}.v-none{background:var(--unv-bg);color:var(--unv)}
.hero-body h2{margin:0 0 .4rem;font-size:1.15rem}.hero-err{color:var(--not)}
.components{border-collapse:collapse;width:100%;max-width:560px}
.components th{text-align:left;font-weight:500;color:var(--ink-2);padding:.3rem 1rem .3rem 0;white-space:nowrap;font-size:.92rem}
.components td{padding:.3rem 0;width:100%}
.penalty{font-weight:600;color:var(--not);font-variant-numeric:tabular-nums}
.facts{margin:.9rem 0 .2rem;font-size:.9rem;color:var(--ink-2)}
.note{margin:.2rem 0 0;font-size:.84rem;color:var(--muted)}

.bar{display:inline-flex;align-items:center;gap:.6rem;width:100%;max-width:360px}
.bar-track{flex:1;height:8px;background:var(--track);border-radius:999px;overflow:hidden;min-width:60px}
.bar-fill{display:block;height:100%;border-radius:999px}
.t-hi{background:var(--pass)}.t-mid{background:#e0a100}.t-lo{background:var(--fail)}
.bar.faint .bar-fill{opacity:.45}
.bar-num{font-variant-numeric:tabular-nums;font-weight:600;min-width:2.2em;text-align:right;font-size:.9rem}
.bar.mini{max-width:130px;gap:.45rem}.bar.mini .bar-track{height:6px;min-width:40px}.bar.mini .bar-num{font-weight:500;font-size:.85rem}

.dist{margin-top:1rem;max-width:560px}
.dist-bar{display:flex;height:10px;border-radius:999px;overflow:hidden;gap:2px;background:var(--track)}
.seg.s-met{background:var(--met)}.seg.s-partially_met{background:#e0a100}.seg.s-not_met{background:var(--not)}
.seg.s-unverifiable{background:var(--unv)}.seg.s-blocked{background:var(--blk)}
.legend{display:flex;flex-wrap:wrap;gap:.9rem;margin-top:.45rem;font-size:.82rem;color:var(--ink-2)}
.legend-item{display:inline-flex;align-items:center;gap:.35rem}
.dot{width:.6rem;height:.6rem;border-radius:3px;display:inline-block}
.dot.s-met{background:var(--met)}.dot.s-partially_met{background:#e0a100}.dot.s-not_met{background:var(--not)}
.dot.s-unverifiable{background:var(--unv)}.dot.s-blocked{background:var(--blk)}

.pill{display:inline-block;font-size:.76rem;font-weight:600;padding:.12rem .55rem;border-radius:999px;white-space:nowrap;background:var(--unv-bg);color:var(--unv)}
.pill.s-met{background:var(--met-bg);color:var(--met)}.pill.s-partially_met{background:var(--part-bg);color:var(--part)}
.pill.s-not_met{background:var(--not-bg);color:var(--not)}.pill.s-blocked{background:var(--blk-bg);color:var(--blk)}
.tag{display:inline-block;font-size:.72rem;padding:.05rem .45rem;border-radius:5px;border:1px solid var(--line);color:var(--ink-2);white-space:nowrap;background:var(--bg)}
.tag.gate{border-color:var(--part);color:var(--part)}
.tag.by-check{color:var(--accent);border-color:color-mix(in srgb,var(--accent) 40%,var(--line))}
.blocked{font-size:.8rem;color:var(--blk);margin-top:.15rem}

.callout{border:1px solid var(--line);border-left:4px solid var(--unv);border-radius:8px;padding:.65rem .9rem;margin:.7rem 0 0;background:var(--bg);font-size:.92rem}
.callout ul{margin:.4rem 0 0;padding-left:1.2rem}
.callout.good{border-left-color:var(--met)}.callout.bad{border-left-color:var(--not)}.callout.warn{border-left-color:#e0a100}
.alerts{margin:-.2rem 0 1.1rem}.alerts .callout{background:var(--card);margin:0 0 .5rem}

.table-wrap{overflow-x:auto}
table.grid,table.md-table{border-collapse:collapse;width:100%;font-size:.9rem}
.grid th,.md-table th{text-align:left;font-weight:600;font-size:.76rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);border-bottom:1px solid var(--line);padding:.5rem .75rem}
.grid td,.md-table td{border-bottom:1px solid var(--line-2);padding:.55rem .75rem;vertical-align:top}
.grid tr:last-child td{border-bottom:0}
.grid tbody tr:hover{background:var(--bg)}
.grid tr.parent td{font-weight:600}
.grid td.id{white-space:nowrap;min-width:3.5rem;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.84rem}
.branch{color:var(--muted);margin-right:.3rem}
.num{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
th.num{text-align:right}
.md-table th{text-transform:none;letter-spacing:0;font-size:.85rem}

.findings{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:1rem}
.finding{border:1px solid var(--line);border-top:3px solid var(--unv);border-radius:10px;padding:.9rem 1rem}
.finding.good{border-top-color:var(--met)}.finding.bad{border-top-color:var(--not)}.finding.warn{border-top-color:#e0a100}
.finding h3{margin:0 0 .5rem}
.finding ul{margin:0;padding-left:1.1rem}.finding li{margin:.3rem 0;font-size:.92rem}

.card-head{display:flex;align-items:baseline;justify-content:space-between;gap:1rem}
.card-head h2{margin:0 0 .9rem;font-size:1.08rem;font-weight:650}
.toolbar{display:flex;gap:.4rem}
.toolbar button{font:inherit;font-size:.8rem;color:var(--ink-2);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:.25rem .65rem;cursor:pointer}
.toolbar button:hover{color:var(--ink)}
details.crit{border:1px solid var(--line);border-radius:10px;margin:0 0 .6rem;background:var(--card)}
details.crit[open]{box-shadow:var(--shadow)}
details.crit>summary{list-style:none;cursor:pointer;display:grid;grid-template-columns:auto 1fr auto;gap:.8rem;align-items:baseline;padding:.75rem 1rem}
details.crit>summary::-webkit-details-marker{display:none}
details.crit>summary:hover{background:var(--bg);border-radius:10px}
.crit-id{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.82rem;font-weight:600;color:var(--muted)}
.crit-title{font-weight:550}
.crit-head{display:inline-flex;gap:.4rem;align-items:center;white-space:nowrap}
.crit-score{font-variant-numeric:tabular-nums;font-weight:700;min-width:2.2em;text-align:right}
.crit-body{padding:0 1rem 1rem 1rem;border-top:1px solid var(--line-2);padding-top:.8rem}
.label{font-size:.72rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:600;margin:.6rem 0 .2rem}
.rationale .label{display:inline;margin-right:.3rem}
.evidence ul{margin:.2rem 0 0;padding-left:1.1rem}.evidence li{margin:.3rem 0;font-size:.9rem;color:var(--ink-2)}

.prose{overflow-wrap:anywhere}
.prose p{margin:.45rem 0}.prose ul,.prose ol{margin:.45rem 0;padding-left:1.4rem}.prose li{margin:.2rem 0}
.prose li.sub{margin-left:1.3rem;list-style-type:circle}
.prose .md-h{margin:1rem 0 .4rem;font-size:1rem}
.prose blockquote{margin:.5rem 0;padding:.1rem 0 .1rem 1rem;border-left:3px solid var(--line);color:var(--ink-2)}
.prose hr{border:0;border-top:1px solid var(--line);margin:1rem 0}
.prose .md-table{margin:.6rem 0}
.lead{font-size:1rem}
.question{border-left:3px solid var(--accent);padding-left:1rem}
details.raw{margin-top:.6rem}
details.raw>summary,.cmds summary{cursor:pointer;color:var(--muted);font-size:.84rem}

.kv{display:grid;grid-template-columns:minmax(160px,auto) 1fr;gap:.45rem 1.5rem;margin:0}
.kv dt{color:var(--muted);font-size:.88rem}
.kv dd{margin:0;overflow-wrap:anywhere;font-size:.92rem}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.8rem;margin-bottom:1.1rem}
.tile{border:1px solid var(--line);border-radius:10px;padding:.75rem .9rem;background:var(--bg)}
.tile-label{font-size:.75rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;font-weight:600}
.tile-value{font-size:1.5rem;font-weight:700;font-variant-numeric:tabular-nums;margin:.15rem 0}
.tile-sub{font-size:.8rem;color:var(--muted)}

.diffstat{font-size:.95rem;margin-bottom:.6rem}.ins{color:var(--met);font-weight:600}.del{color:var(--not);font-weight:600}
.files{list-style:none;padding:0;margin:0;columns:2 320px;column-gap:1.5rem}
.files li{display:flex;gap:.5rem;align-items:baseline;padding:.15rem 0;break-inside:avoid}
.fs{font-family:ui-monospace,monospace;font-size:.72rem;font-weight:700;width:1.3rem;text-align:center;border-radius:4px;background:var(--unv-bg);color:var(--unv)}
.fs-A{background:var(--met-bg);color:var(--met)}.fs-D{background:var(--not-bg);color:var(--not)}.fs-M{background:var(--part-bg);color:var(--part)}

.cmds{margin:0;padding-left:2rem;font-size:.88rem}
.cmds li{margin:.25rem 0;padding:.15rem 0 .15rem 1.1em}
.cmds li.err code.cmd{color:var(--not)}
.cmds summary{display:flex;gap:.5rem;align-items:baseline;color:inherit;list-style:none}
.cmds summary::-webkit-details-marker{display:none}
.cmds summary::before{content:"\25B8";color:var(--muted);width:.8em;flex:none;margin-left:-1.1em}
.cmds details[open]>summary::before{content:"\25BE"}
.cmd-row{display:flex;gap:.5rem;align-items:baseline}
code.cmd{background:none;padding:0;white-space:pre-wrap;word-break:break-all}
.cmd-purpose{color:var(--muted);font-size:.85rem;margin:.15rem 0 0}
.cmds pre.out{max-height:18rem}
.exit{font-family:ui-monospace,monospace;font-size:.72rem;padding:.02rem .4rem;border-radius:4px;white-space:nowrap}
.exit-ok{background:var(--met-bg);color:var(--met)}.exit-bad{background:var(--not-bg);color:var(--not)}.exit-unk{background:var(--unv-bg);color:var(--unv)}
ul.plain{margin:0;padding-left:1.2rem}

.foot{color:var(--muted);font-size:.8rem;padding-bottom:2rem;text-align:center}

@media (max-width:720px){
  .hero{grid-template-columns:1fr;justify-items:center;text-align:left}
  .kv{grid-template-columns:1fr}.kv dt{margin-top:.4rem}
  details.crit>summary{grid-template-columns:auto 1fr}.crit-head{grid-column:1/-1}
}
@media print{
  body{background:#fff;font-size:12px}.toc,.toolbar,details.raw{display:none}
  .card{box-shadow:none;break-inside:avoid-page}pre{max-height:none;white-space:pre-wrap}
  details.crit{break-inside:avoid}
}
"""

_JS = """
document.querySelectorAll('[data-toggle=crit]').forEach(function(b){
  b.addEventListener('click',function(){
    var open=b.dataset.open==='1';
    document.querySelectorAll('details.crit').forEach(function(d){d.open=open;});
    b.dataset.open=open?'0':'1';b.textContent=open?'Collapse all':'Expand all';
  });
});
if(location.hash){var t=document.querySelector(location.hash);if(t&&t.tagName==='DETAILS')t.open=true;}
document.querySelectorAll('a[href^="#c-"]').forEach(function(a){a.addEventListener('click',function(){
  var t=document.querySelector(a.getAttribute('href'));if(t)t.open=true;});});
window.addEventListener('beforeprint',function(){document.querySelectorAll('details').forEach(function(d){d.open=true;});});
"""


def write_html_for(path: Path) -> Path:
    """Write report.html next to a report.json (path may be the run directory or the json file)."""
    src = path / "report.json" if path.is_dir() else path
    report = json.loads(src.read_text(encoding="utf-8"))
    out = src.with_name("report.html")
    out.write_text(render_html(report), encoding="utf-8")
    return out


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] in ("-h", "--help"):
        print("usage: python -m evalfw.report_html RUN_DIR_OR_REPORT_JSON...", file=sys.stderr)
        return 2
    code = 0
    for a in args:
        try:
            print(write_html_for(Path(a).expanduser()))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"{a}: {type(exc).__name__}: {exc}", file=sys.stderr)
            code = 1
    return code


if __name__ == "__main__":
    raise SystemExit(main())
