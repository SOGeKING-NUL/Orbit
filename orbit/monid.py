"""Monid tool gateway (https://monid.ai). HTTP with MONID_API_KEY; on a dev machine
without that variable it goes through the installed monid CLI, which holds its own key."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from datetime import datetime, timezone

API = os.environ.get("MONID_API_BASE_URL", "https://api.monid.ai")
DONE = {"COMPLETED", "FAILED", "BLOCKED", "STOPPED", "TIMED_OUT"}
who = "-"  # whose turn is running, for the cost ledger. ponytail: a Lambda runs one event at a time; a context var if that changes


def run(provider, endpoint, body=None, query=None, timeout=60, path=None, service="monid"):
    key = os.environ.get("MONID_API_KEY")
    r = _http(key, provider, endpoint, body, query, timeout, path) if key else _cli(provider, endpoint, body, query, timeout, path)
    usd = float((r.get("cost") or {}).get("value") or 0)
    if usd:
        try:
            from . import store
            store.add_cost(datetime.now(timezone.utc), service, usd, who)
        except Exception:
            pass  # the ledger is for the admin page; a lookup must not fail over it
    if r.get("status") != "COMPLETED":
        raise RuntimeError(f"monid {provider}{endpoint}: {r.get('status')}")
    out = r.get("output") or {}
    link = (out.get("data") or {}).get("download_link") if isinstance(out.get("data"), dict) else None
    if link:  # a big result comes back as a file
        with urllib.request.urlopen(link, timeout=30) as resp:
            return json.load(resp)
    return out


def _call(key, method, path, payload=None):
    req = urllib.request.Request(API + path, method=method, data=json.dumps(payload).encode() if payload else None,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def discover(query, limit=10):
    """Search Monid's catalog of data tools by what they do."""
    key = os.environ.get("MONID_API_KEY")
    if key:
        return _call(key, "POST", "/v1/discover", {"query": query, "limit": limit}).get("results", [])
    return _cli_json(["discover", "-q", query, "-l", str(limit), "-j"]).get("results", [])


def inspect(provider, endpoint):
    """One tool's input schema, method and price."""
    key = os.environ.get("MONID_API_KEY")
    if key:
        return _call(key, "POST", "/v1/inspect", {"provider": provider, "endpoint": endpoint})
    return _cli_json(["inspect", "-p", provider, "-e", endpoint, "-j"])


def _cli_json(args):
    script = os.path.join(os.path.dirname(shutil.which("monid")), "node_modules", "@monid-ai", "cli", "dist", "index.js")
    out = subprocess.run([shutil.which("node"), script, *args], capture_output=True, timeout=90, text=True, encoding="utf-8")
    return json.loads(out.stdout or "{}")


def _http(key, provider, endpoint, body, query, timeout, path=None):
    inp = {k: v for k, v in (("body", body), ("queryParams", query), ("pathParams", path)) if v}
    r = _call(key, "POST", "/v1/run", {"provider": provider, "endpoint": endpoint, **({"input": inp} if inp else {})})
    end = time.monotonic() + timeout
    while r.get("status") not in DONE:
        if time.monotonic() > end:
            raise TimeoutError(f"monid {provider}{endpoint} still {r.get('status')}")
        time.sleep(1.5)
        r = _call(key, "GET", f"/v1/runs/{r['runId']}")
    return r


def _cli(provider, endpoint, body, query, timeout, path=None):
    # node + the CLI's script directly: a .cmd shim would mangle the JSON arguments on Windows
    script = os.path.join(os.path.dirname(shutil.which("monid")), "node_modules", "@monid-ai", "cli", "dist", "index.js")
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "run.json")
        cmd = [shutil.which("node"), script, "run", "-p", provider, "-e", endpoint, "-w", str(timeout), "--save", out]
        if body:
            cmd += ["-i", json.dumps(body)]
        if query:
            cmd += ["--query", json.dumps(query)]
        if path:
            cmd += ["--path", json.dumps(path)]
        subprocess.run(cmd, capture_output=True, timeout=timeout + 30)
        if not os.path.exists(out):
            raise RuntimeError(f"monid {provider}{endpoint}: no result")
        with open(out, encoding="utf-8") as f:
            return json.load(f)


def balance():
    key = os.environ.get("MONID_API_KEY")
    return _call(key, "GET", "/v1/wallet/balance") if key else _cli_json(["balance", "-j"])
