"""S01: check the number of critical alerts the answer states against the PC's live alert list.

The window is the 24 hours before the question was asked (executor/result.json started_at), with
SLACK minutes either way at the start so that an agent whose "now" is a little off still passes.
Every critical alert created in the window counts, resolved or not.

Met when the answer states a count in the accepted range AND does not list an older critical alert as
one of them: an out-of-window critical alert whose exact title appears on a line that does not mark it
as older ("older", "earlier", "outside", "before", "prior", "previous", "not in", "beyond") fails it.
A title shared with an in-window alert is never flagged. A right count reached with wrong alerts
(round-3's failure: unresolved-only filter plus a wrong "now") is therefore not met.

Prints the ground truth (for the judge) and the verdict.
Exit 0 = met, 1 = not met, 127 = PC or run timing unavailable (unverifiable).
"""
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

from evalfw.pc import PCClient, PCError

SLACK = dt.timedelta(minutes=15)
WINDOW = dt.timedelta(hours=24)
WORDS = {"no": 0, "zero": 0, "one": 1, "a single": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
         "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
# a number (not part of an IP, time or date) up to three words before "critical" or "alert(s)"
COUNT_RE = re.compile(
    r"(?<![\w.:/-])(\d+|" + "|".join(WORDS) + r")(?![\w.:/+%-])(?!\W+(?:other|more|additional|further|of)\b)(?:\W+[\w-]+){0,3}?\W+(?:critical|alerts?)\b", re.I)
OLDER_RE = re.compile(r"\b(older|earlier|outside|before|prior|previous|not in|beyond|days? ago|last week)\b", re.I)
# a labelled total, as in tables: "Total critical | 2", "Critical alerts: 2"
LABEL_RE = re.compile(r"(?:\btotal\b[^\n\d]{0,30}?|\bcritical(?: alerts?)?\W{0,6}?[:|]\W{0,6}?)(?<![\w.:/-])(\d+)(?![\w.:/-])", re.I)


def ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def main() -> int:
    answer = Path(os.environ["EVALFW_FINAL_MESSAGE"]).read_text(encoding="utf-8")
    try:
        run = json.loads((Path(os.environ["EVALFW_EXECUTOR_DIR"]) / "result.json").read_text())
        asked, answered = ts(run["started_at"]), ts(run.get("finished_at") or run["started_at"])
    except (OSError, KeyError, ValueError) as e:
        print(f"cannot read the run's timing: {e}")
        return 127
    try:
        pc = PCClient.from_env()
        alerts, truncated = pc.list_all("/monitoring/v4.4/serviceability/alerts")
        clusters, _ = pc.list_all("/clustermgmt/v4.0/config/clusters")
    except PCError as e:
        print(f"cannot read alerts from the PC: {e}")
        return 127
    names = {c.get("extId"): c.get("name") for c in clusters}
    crit = sorted((a for a in alerts if a.get("severity") == "CRITICAL" and a.get("creationTime")),
                  key=lambda a: a["creationTime"])
    start = asked - WINDOW
    in_window = [a for a in crit if start <= ts(a["creationTime"]) <= asked]
    lo = sum(1 for a in crit if start + SLACK <= ts(a["creationTime"]) <= asked)
    hi = sum(1 for a in crit if start - SLACK <= ts(a["creationTime"]) <= answered)

    print(f"window: {start:%Y-%m-%dT%H:%M:%SZ} .. {asked:%Y-%m-%dT%H:%M:%SZ} (asked-at); "
          f"{len(alerts)} alerts on the PC{' (TRUNCATED)' if truncated else ''}, {len(crit)} critical in total")
    print(f"truth: {len(in_window)} critical alert(s) in the window "
          f"({sum(not a.get('isResolved') for a in in_window)} unresolved); accepted counts {lo}..{hi}")
    for a in in_window:
        cluster = names.get(a.get("clusterUUID") or a.get("originatingClusterUUID")) or a.get("clusterName") or "?"
        state = "resolved" if a.get("isResolved") else ("acknowledged, unresolved" if a.get("isAcknowledged") else "unresolved")
        print(f"  - {a['creationTime'][:19]}Z | {state} | {cluster} | {a.get('title')}")

    stated = set()
    for m in COUNT_RE.finditer(answer):
        tok = m.group(1).lower()
        stated.add(int(tok) if tok.isdigit() else WORDS[tok])
    stated.update(int(m.group(1)) for m in LABEL_RE.finditer(answer))
    print(f"counts stated in the answer: {sorted(stated) or 'none found'}")
    recent_titles = {(a.get("title") or "").lower() for a in crit if ts(a["creationTime"]) >= start - SLACK}
    older = {}
    for a in crit:
        t = (a.get("title") or "").strip()
        if t and t.lower() not in recent_titles and ts(a["creationTime"]) < start - SLACK:
            older.setdefault(t.lower(), (t, a["creationTime"][:10]))
    listed_older = []
    for line in answer.lower().splitlines():
        for key, (t, day) in older.items():
            if key in line and not OLDER_RE.search(line):
                listed_older.append(f"{t} (created {day})")
    listed_older = sorted(set(listed_older))
    if listed_older:
        print("older critical alerts presented as in the window: " + "; ".join(listed_older))
    count_ok = any(lo <= n <= hi for n in stated)
    if count_ok and not listed_older:
        print("MET")
        return 0
    print("NOT MET: " + ("; ".join(filter(None, [
        "" if count_ok else "no stated count matches the window",
        "lists critical alerts from outside the window" if listed_older else ""]))))
    return 1


if __name__ == "__main__":
    sys.exit(main())
