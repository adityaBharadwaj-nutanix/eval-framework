"""Check the agent's answer against the PC's live cluster list.

usage: check_clusters.py count|names    (reads $EVALFW_FINAL_MESSAGE; PC_* from the environment)
Exit 0 = met, 1 = not met, 127 = could not reach the PC (unverifiable).
"""
import os
import re
import sys

from evalfw.pc import PCClient, PCError

WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


def main() -> int:
    mode = sys.argv[1]
    answer = open(os.environ["EVALFW_FINAL_MESSAGE"], encoding="utf-8").read()
    try:
        clusters, _ = PCClient.from_env().list_all("/clustermgmt/v4.0/config/clusters")
    except PCError as e:
        print(f"cannot read clusters from the PC: {e}")
        return 127
    pe = [c["name"] for c in clusters if "PRISM_CENTRAL" not in ((c.get("config") or {}).get("clusterFunction") or [])]
    names = [c["name"] for c in clusters]
    print(f"truth: {len(names)} clusters {names}; Prism Element: {pe}")
    if mode == "count":
        stated = set()
        for m in re.finditer(r"\b(\d+|" + "|".join(WORDS) + r")\b(?:\W+\w+){0,3}?\W+clusters?\b", answer, re.I):
            tok = m.group(1).lower()
            stated.add(int(tok) if tok.isdigit() else WORDS[tok])
        print(f"counts stated: {sorted(stated)}")
        return 0 if len(names) in stated or (pe and len(pe) in stated) else 1
    missing = [n for n in pe if n not in answer]
    print(f"missing names: {missing}")
    return 0 if pe and not missing else 1


if __name__ == "__main__":
    sys.exit(main())
