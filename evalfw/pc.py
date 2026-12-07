"""Minimal, GET-only Prism Central v4 client.

Used by the niva-agent harness (reachability probe before a run) and by the
judge, which checks the agent's answer against the PC's live data:

    python -m evalfw.pc get /monitoring/v4.4/serviceability/alerts --all \
        --param '$filter=severity eq Monitoring.Severity'"'"'CRITICAL'"'"'' > /tmp/alerts.json

There is deliberately no way to send anything but GET.

Connection settings come from the environment:

- ``PC_HOST`` (required), ``PC_PORT`` (default 9440), ``PC_INSECURE`` (default
  true: skip TLS verification, as the agent's MCP server does).
- Credentials: ``PC_API_KEY``, or ``PC_USERNAME`` + ``PC_PASSWORD``. When the
  CLI runs (i.e. for the judge), ``PC_JUDGE_API_KEY`` or ``PC_JUDGE_USERNAME`` +
  ``PC_JUDGE_PASSWORD`` take precedence, so the judge can use a read-only
  (viewer) account.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_PORT = "9440"
PROBE_PATH = "/clustermgmt/v4.0/config/clusters"


class PCError(Exception):
    pass


class PCClient:
    def __init__(self, host: str, port: str = DEFAULT_PORT, *, username: str | None = None, password: str | None = None,
                 api_key: str | None = None, insecure: bool = True, timeout_s: float = 60) -> None:
        if not host:
            raise PCError("PC_HOST is not set")
        if not api_key and not (username and password):
            raise PCError("no Prism Central credentials: set PC_API_KEY, or PC_USERNAME and PC_PASSWORD")
        self.base = f"https://{host}:{port}/api"
        self.headers = {"Accept": "application/json"}
        if api_key:
            self.headers["X-ntnx-api-key"] = api_key
        else:
            tok = base64.b64encode(f"{username}:{password}".encode()).decode()
            self.headers["Authorization"] = "Basic " + tok
        self.ctx = ssl._create_unverified_context() if insecure else ssl.create_default_context()  # noqa: S323
        self.timeout_s = timeout_s

    @classmethod
    def from_env(cls, *, prefer_judge: bool = False, timeout_s: float = 60) -> "PCClient":
        env = os.environ
        judge = prefer_judge and (env.get("PC_JUDGE_API_KEY") or (env.get("PC_JUDGE_USERNAME") and env.get("PC_JUDGE_PASSWORD")))
        p = "PC_JUDGE_" if judge else "PC_"
        return cls(
            env.get("PC_HOST", ""),
            env.get("PC_PORT") or DEFAULT_PORT,
            username=env.get(p + "USERNAME"),
            password=env.get(p + "PASSWORD"),
            api_key=env.get(p + "API_KEY"),
            insecure=env.get("PC_INSECURE", "true").lower() != "false",
            timeout_s=timeout_s,
        )

    def url(self, path: str, params: dict[str, Any] | None = None) -> str:
        if not path.startswith("/"):
            path = "/" + path
        if path.startswith("/api/"):
            path = path[4:]
        url = self.base + path
        if params:
            url += "?" + "&".join(f"{k}={urllib.parse.quote(str(v), safe='$,:()/')}" for k, v in params.items())
        return url

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        req = urllib.request.Request(self.url(path, params), headers=self.headers, method="GET")
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout_s) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:600]
            raise PCError(f"HTTP {e.code} for GET {path}: {body}") from None
        except (urllib.error.URLError, OSError) as e:
            raise PCError(f"cannot reach {self.base}: {getattr(e, 'reason', e)}") from None

    def list_all(self, path: str, params: dict[str, Any] | None = None, *, limit: int = 100,
                 max_pages: int = 200) -> tuple[list[Any], bool]:
        """Every page of a v4 list call. Returns (items, truncated)."""
        out: list[Any] = []
        page = 0
        while True:
            p = dict(params or {})
            p.update({"$limit": limit, "$page": page})
            d = self.get(path, p)
            data = d.get("data") or []
            out.extend(data)
            total = (d.get("metadata") or {}).get("totalAvailableResults")
            if len(data) < limit or (total is not None and len(out) >= total):
                return out, False
            page += 1
            if page >= max_pages:
                return out, True

    def probe(self) -> None:
        """Raise PCError with an actionable message unless the v4 API answers."""
        try:
            self.get(PROBE_PATH, {"$limit": 1})
        except PCError as e:
            msg = str(e)
            if msg.startswith(("HTTP 401", "HTTP 403")):
                raise PCError(f"Prism Central rejected the credentials ({msg[:8]})") from None
            if msg.startswith(("HTTP 502", "HTTP 503", "HTTP 504")):
                raise PCError(f"Prism Central is not ready ({msg[:8]}); after a reboot the v4 APIs return 503 "
                              "for several minutes, try again later") from None
            raise


def _parse_params(items: list[str]) -> dict[str, str]:
    out = {}
    for it in items:
        if "=" not in it:
            raise SystemExit(f"--param {it!r} must look like key=value")
        k, v = it.split("=", 1)
        out[k] = v
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evalfw.pc", description="Read-only (GET) Prism Central v4 API access.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get", help="GET a v4 path, e.g. /monitoring/v4.4/serviceability/alerts")
    g.add_argument("path")
    g.add_argument("--param", action="append", default=[], metavar="KEY=VALUE",
                   help="query parameter, repeatable, e.g. '$filter=...', '$select=...', '$orderby=...'")
    g.add_argument("--all", action="store_true", help="follow pagination and print {total, truncated, data}")
    g.add_argument("--max-pages", type=int, default=200)
    a = ap.parse_args(argv)
    try:
        pc = PCClient.from_env(prefer_judge=True)
        params = _parse_params(a.param)
        if a.all:
            data, truncated = pc.list_all(a.path, params, max_pages=a.max_pages)
            out: Any = {"total": len(data), "truncated": truncated, "data": data}
        else:
            out = pc.get(a.path, params)
    except PCError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    json.dump(out, sys.stdout, indent=1, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
