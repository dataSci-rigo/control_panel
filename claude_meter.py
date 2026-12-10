#!/usr/bin/env python3
"""
Claude API meter: a local pass-through proxy that records every Anthropic API call (which
service or script made it, model, tokens, dollars) in a SQLite file. Runs on the VM (unit
app-claude-meter, page /claude/ in the panel) and on the laptop (user unit claude-meter, page
http://127.0.0.1:8791/_meter/), each with its own database.

The apps don't change. The Anthropic SDKs read ANTHROPIC_BASE_URL, and the meter sets it to
http://127.0.0.1:8791 for them:
  VM:     a systemd drop-in (`sudo venv/bin/python claude_meter.py dropin on`, once) for every
          app-*.service and fidata-*.service.
  laptop: a startup hook (`python claude_meter.py hook on`) in each conda env that has the
          anthropic package. Python runs it at startup; it points ANTHROPIC_BASE_URL at the meter
          unless it already points at this machine (the portal's budget proxy, a test's fake
          server), even while the meter is down, so blocked models can't be reached directly.

Blocking: `block add claude-opus-5-5 claude-fable` writes data/claude_meter_policy.json; any
request naming a model that starts with a blocked prefix (its own model, or any request in a
batch) gets a 403 permission_error, is never forwarded, and is recorded as "blocked: <model>".
The SDKs don't retry a 403, so a bot fails fast instead of looping. `block status` also lists
processes talking to api.anthropic.com directly, i.e. around the meter.
Whole apps can be blocked too, whatever the model: `block add-app ~/Documents/apply2jobs jobbot.service`
refuses every request from a process whose working directory or script lies in that folder, or that runs
in that systemd unit (same 403, recorded as "blocked app: <rule>"). For a project whose API spend should
stay at zero while the key has credit for others.
The meter forwards each request unchanged to api.anthropic.com, streams the answer back, and
reads the usage block off the response. The caller is found from the TCP connection itself
(peer port -> socket inode -> pid -> /proc/<pid>/cgroup -> systemd unit), so nothing has to
identify itself; a script run from a shell shows as "claude-code" (a Claude Code session ran it)
or "terminal", plus the script name.

While routed, the apps' Claude calls go through this process: if it dies they fail (the SDK
retries twice, then errors). The units restart always; `dropin off` / `hook off` take the meter
(and with it the blocking) out of the path. API keys pass through and are never stored; the only prompt text kept is the
first 60 characters of the system prompt, as a label for which feature made the call.

Not metered: Message Batches (billed later, at batch rates), and Claude Code itself (not Python,
and on the subscription). Costs are list prices from
https://platform.claude.com/docs/en/about-claude/pricing (read 2026-10-28).

Usage:
  python claude_meter.py serve                    # the proxy (what the units run)
  python claude_meter.py report [--days 7]        # spend by service, model and feature
  python claude_meter.py calls [-n 30]            # most recent calls
  sudo venv/bin/python claude_meter.py dropin on [--restart] | off [--restart] | status   # VM
  python claude_meter.py hook on [--env NAME ...] | off | status                         # laptop
  python claude_meter.py block add MODEL ... | remove MODEL ... | status
  python claude_meter.py block add-app FOLDER|UNIT ... | remove-app FOLDER|UNIT ...
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
DB = Path(os.environ.get("CLAUDE_METER_DB", HERE / "data" / "claude_meter.db"))
PORT = int(os.environ.get("CLAUDE_METER_PORT", 8791))
UPSTREAM = os.environ.get("CLAUDE_METER_UPSTREAM", "https://api.anthropic.com")
KEEP_DAYS = 400
POLICY = Path(os.environ.get("CLAUDE_METER_POLICY", HERE / "data" / "claude_meter_policy.json"))

# systemd drop-ins: a directory named "<prefix>.service.d" applies to every unit whose name
# starts with that prefix (systemd.unit(5), dash truncation), so one file covers all app-* units.
DROPIN_ROOT = Path("/etc/systemd/system")
DROPIN_PREFIXES = ("app-", "fidata-")
DROPIN_FILE = "claude-meter.conf"
NO_RESTART = {"app-claude-meter.service", "app-panel.service"}   # the meter itself; the panel calls no model

# laptop: a .pth file in a conda env's site-packages runs its "import" line at every Python start
# (site module), which loads the hook module next to it.
CONDA_ROOT = Path(os.environ.get("CLAUDE_METER_CONDA", Path.home() / "anaconda3"))
HOOK_PTH = "claude_meter_hook.pth"
HOOK_MOD = "_claude_meter_hook.py"
HOOK_SOURCE = '''"""Route this Python's Anthropic SDK calls through the local Claude API meter.

Written by {script} (hook on); remove with: hook off.
Points ANTHROPIC_BASE_URL at the meter unless it already points at this machine (the portal's
budget proxy, a test's fake server). Even while the meter is down: the meter blocks some models,
and a direct fallback would get around that, so with the meter stopped Claude calls fail.
"""
import os


def _route(port={port}):
    url = os.environ.get("ANTHROPIC_BASE_URL", "")
    host = url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0].strip("[]")
    if host not in ("127.0.0.1", "localhost", "::1"):
        os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:%d" % port


_route()
del _route
'''

# $/MTok: input, 5-min cache write, 1-h cache write, cache read, output. Longest prefix wins.
PRICES = {
    "claude-fable-5-1":   (10.0, 12.5, 20.0, 0.25, 50.0),
    "claude-mythos-5-1":  (10.0, 12.5, 20.0, 0.25, 50.0),
    "claude-fable-5":     (10.0, 12.5, 20.0, 1.00, 50.0),
    "claude-mythos-5":    (10.0, 12.5, 20.0, 1.00, 50.0),
    "claude-opus-5-5":    (4.0, 5.0, 8.0, 0.20, 20.0),
    "claude-opus-5":      (5.0, 6.25, 10.0, 0.50, 25.0),
    "claude-opus-4-8":    (5.0, 6.25, 10.0, 0.50, 25.0),
    "claude-opus-4-7":    (5.0, 6.25, 10.0, 0.50, 25.0),
    "claude-opus-4-6":    (5.0, 6.25, 10.0, 0.50, 25.0),
    "claude-opus-4-5":    (5.0, 6.25, 10.0, 0.50, 25.0),
    "claude-opus-4-1":    (15.0, 18.75, 30.0, 1.50, 75.0),
    "claude-opus-4-2":    (15.0, 18.75, 30.0, 1.50, 75.0),     # claude-opus-4-20250514
    "claude-sonnet-5-5":  (2.0, 2.5, 4.0, 0.10, 10.0),
    "claude-sonnet-5":    (2.0, 2.5, 4.0, 0.20, 10.0),
    "claude-sonnet-4":    (3.0, 3.75, 6.0, 0.30, 15.0),        # 4.6, 4.5 and 4
    "claude-haiku-5-5":   (0.10, 0.125, 0.20, 0.01, 0.50),
    "claude-haiku-4-5":   (1.0, 1.25, 2.0, 0.10, 5.0),
    "claude-3-5-haiku":   (0.80, 1.0, 1.6, 0.08, 4.0),
}
HAIKU55_LONG = (0.50, 0.625, 1.0, 0.05, 2.50)    # Haiku 5.5 prompts over 100,000 tokens
DEFAULT_PRICE = PRICES["claude-opus-5"]           # unknown model: assume Opus rates
FAST_MODE = 2.0                                   # speed="fast" on Opus 5.5 / 5 / 4.8
US_ONLY = 1.1                                     # inference_geo="us"
WEB_SEARCH_USD = 0.01                             # $10 per 1,000 searches

_DROP_REQ = {"host", "connection", "keep-alive", "proxy-connection", "proxy-authorization",
             "te", "trailer", "transfer-encoding", "upgrade", "content-length", "accept-encoding"}
_DROP_RESP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
              "te", "trailer", "transfer-encoding", "upgrade", "content-length"}

_db_lock = threading.Lock()


# ── pricing ───────────────────────────────────────────────────────────────────

def price_of(model: str) -> tuple:
    best = ""
    for prefix in PRICES:
        if model.startswith(prefix) and len(prefix) > len(best):
            best = prefix
    return PRICES[best] if best else DEFAULT_PRICE


def split_usage(usage: dict) -> dict:
    """Token counts out of a Messages `usage` block (missing fields count as 0)."""
    cc = usage.get("cache_creation") or {}
    w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    if w5 is None and w1 is None:          # older responses: only the total, all 5-minute
        w5, w1 = usage.get("cache_creation_input_tokens") or 0, 0
    return {
        "input_tokens": usage.get("input_tokens") or 0,
        "output_tokens": usage.get("output_tokens") or 0,
        "cache_write_5m": w5 or 0,
        "cache_write_1h": w1 or 0,
        "cache_read": usage.get("cache_read_input_tokens") or 0,
        "web_searches": (usage.get("server_tool_use") or {}).get("web_search_requests") or 0,
    }


def cost_usd(model: str, t: dict, fast: bool = False, us_only: bool = False) -> float:
    p = price_of(model)
    prompt = t["input_tokens"] + t["cache_write_5m"] + t["cache_write_1h"] + t["cache_read"]
    if model.startswith("claude-haiku-5-5") and prompt > 100_000:
        p = HAIKU55_LONG
    usd = (t["input_tokens"] * p[0] + t["cache_write_5m"] * p[1] + t["cache_write_1h"] * p[2]
           + t["cache_read"] * p[3] + t["output_tokens"] * p[4]) / 1e6
    usd *= (FAST_MODE if fast else 1.0) * (US_ONLY if us_only else 1.0)
    return usd + t["web_searches"] * WEB_SEARCH_USD


# ── storage ───────────────────────────────────────────────────────────────────

_COLS = ("ts", "unit", "proc", "method", "endpoint", "model", "status", "stream", "input_tokens",
         "output_tokens", "cache_write_5m", "cache_write_1h", "cache_read", "web_searches", "cost",
         "ms", "req_bytes", "feature", "error")


_wal_set: set = set()


def _db(path: Path | None = None) -> sqlite3.Connection:
    """Writer connection (the meter). Readers use _reader() so they never take a write lock."""
    path = Path(path or DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10)
    con.execute("""CREATE TABLE IF NOT EXISTS calls(
        ts REAL, unit TEXT, proc TEXT, method TEXT, endpoint TEXT, model TEXT, status INT,
        stream INT, input_tokens INT, output_tokens INT, cache_write_5m INT, cache_write_1h INT,
        cache_read INT, web_searches INT, cost REAL, ms INT, req_bytes INT, feature TEXT,
        error TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts)")
    con.commit()
    if str(path) not in _wal_set:
        try:                    # lets the panel read while calls are being recorded
            con.execute("PRAGMA journal_mode=WAL")
            _wal_set.add(str(path))
        except sqlite3.OperationalError:
            pass                # a reader held the file just then: try again on the next call
    return con


def _reader(path: Path | None = None) -> sqlite3.Connection | None:
    path = Path(path or DB)
    if not path.exists():
        return None
    con = sqlite3.connect(str(path), timeout=10)
    con.row_factory = sqlite3.Row
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='calls'").fetchone():
        con.close()
        return None
    return con


def record(row: dict) -> None:
    """Store one call. Never raises: a metering failure must not break the app's call."""
    try:
        with _db_lock:
            con = _db()
            try:
                con.execute(f"INSERT INTO calls({','.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})",
                            [row.get(c) for c in _COLS])
                con.commit()
            finally:
                con.close()
    except Exception as e:                       # noqa: BLE001
        print(f"claude_meter: could not record a call: {e}", file=sys.stderr, flush=True)


def prune(days: int = KEEP_DAYS) -> None:
    try:
        with _db_lock:
            con = _db()
            con.execute("DELETE FROM calls WHERE ts < ?", (time.time() - days * 86400,))
            con.commit()
            con.close()
    except Exception as e:                       # noqa: BLE001
        print(f"claude_meter: prune failed: {e}", file=sys.stderr, flush=True)


# ── who is calling ────────────────────────────────────────────────────────────

def _peer_inode(peer_port: int, local_port: int) -> str:
    """Inode of the client's end of a loopback TCP connection (/proc/net/tcp*)."""
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                next(f)
                for line in f:
                    p = line.split()
                    if (int(p[1].rsplit(":", 1)[1], 16) == peer_port
                            and int(p[2].rsplit(":", 1)[1], 16) == local_port):
                        return p[9]
        except (OSError, ValueError, IndexError, StopIteration):
            continue
    return ""


def _owns_socket(pid: int, target: str) -> bool:
    fd_dir = f"/proc/{pid}/fd"
    try:
        fds = os.listdir(fd_dir)
    except OSError:
        return False
    for fd in fds:
        try:
            if os.readlink(f"{fd_dir}/{fd}") == target:
                return True
        except OSError:
            pass
    return False


_recent_pids: list[int] = []      # callers seen before are checked first


def _pid_for_inode(inode: str) -> int:
    target = f"socket:[{inode}]"
    for pid in list(_recent_pids):
        if _owns_socket(pid, target):
            return pid
    for name in os.listdir("/proc"):
        if name.isdigit() and _owns_socket(int(name), target):
            pid = int(name)
            _recent_pids.insert(0, pid)
            del _recent_pids[20:]
            return pid
    return 0


def unit_of(pid: int) -> str:
    """systemd unit (or scope) a process runs in, from /proc/<pid>/cgroup."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            text = f.read()
    except OSError:
        return ""
    for line in text.splitlines():
        for part in reversed(line.split(":", 2)[-1].split("/")):
            if part.endswith((".service", ".scope")):
                return part
    return ""


def proc_name(pid: int) -> str:
    """Script name: `-m module`, else the first *.py argument, else the executable."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
    except OSError:
        return ""
    if "-m" in argv[:-1]:
        return argv[argv.index("-m") + 1]
    for a in argv[1:]:
        if a.endswith(".py"):
            return os.path.basename(a)
    return os.path.basename(argv[0]) if argv else ""


def _ancestor_comms(pid: int, depth: int = 12) -> list[str]:
    """Process names from `pid` up through its parents (/proc/<pid>/stat)."""
    comms = []
    for _ in range(depth):
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
            comms.append(stat[stat.index("(") + 1:stat.rindex(")")])   # the name may hold spaces
            pid = int(stat[stat.rindex(")") + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            break
        if pid <= 1:
            break
    return comms


def caller_unit(pid: int) -> str:
    """The service, or for a script started from a shell (a .scope), who started it."""
    unit = unit_of(pid)
    if not unit.endswith(".scope"):
        return unit
    return "claude-code" if "claude" in _ancestor_comms(pid)[1:] else "terminal"


def proc_paths(pid: int) -> tuple[str, ...]:
    """Real paths of a process's working directory and of its script (first *.py argument), for app blocks."""
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return ()
    paths = [cwd]
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
    except OSError:
        argv = []
    script = next((a for a in argv[1:] if a.endswith(".py")), "")
    if script:
        paths.append(os.path.realpath(os.path.join(cwd, script)))
    return tuple(paths)


def caller(peer_port: int, local_port: int) -> tuple[str, str, tuple[str, ...]]:
    """(systemd unit, script name, (cwd, script path)) of the process on the other end of a connection."""
    try:
        inode = _peer_inode(peer_port, local_port)
        pid = _pid_for_inode(inode) if inode else 0
        return (caller_unit(pid), proc_name(pid), proc_paths(pid)) if pid else ("", "", ())
    except Exception:                            # noqa: BLE001
        return "", "", ()


# ── request / response details ────────────────────────────────────────────────

def feature_label(req: dict) -> str:
    """First 60 characters of the system prompt: tells features of one app apart."""
    system = req.get("system")
    if isinstance(system, list):
        system = next((b.get("text", "") for b in system if isinstance(b, dict) and b.get("text")), "")
    return " ".join(str(system or "").split())[:60]


def api_error(data: dict) -> str:
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        return f"{err.get('type', 'error')}: {str(err.get('message', ''))[:160]}"
    return ""


def _model_name(v) -> str:
    if isinstance(v, dict):                     # {"id": ...} model objects
        v = v.get("id") or v.get("name")
    return v if isinstance(v, str) else ""


def request_models(req: dict) -> list[str]:
    """Every model a request names: its own, and each request's in a Message Batch."""
    models = [_model_name(req.get("model"))]
    for r in req.get("requests") or []:
        if isinstance(r, dict) and isinstance(r.get("params"), dict):
            models.append(_model_name(r["params"].get("model")))
    return sorted({m for m in models if m})


def _norm_model(m: str) -> str:
    return m.strip().lower().replace(".", "-")


_policy = {"key": None, "blocked": (), "apps": ()}


def _load_policy() -> dict:
    """Blocked model prefixes and apps from POLICY, re-read when the file changes. A missing file blocks
    nothing; an unreadable one keeps the last good lists rather than unblocking."""
    try:
        st = POLICY.stat()
    except OSError:
        _policy.update(key=None, blocked=(), apps=())
        return _policy
    key = (st.st_ino, st.st_mtime_ns, st.st_size)   # _write_policy renames, so each save is a new inode
    if key != _policy["key"]:
        _policy["key"] = key
        try:
            data = json.loads(POLICY.read_text())
            models = tuple(sorted({_norm_model(str(m)) for m in data.get("blocked", []) if str(m).strip()}))
            apps = tuple(sorted({str(a).strip() for a in data.get("apps", []) if str(a).strip()}))
            _policy.update(blocked=models, apps=apps)
        except (OSError, ValueError, AttributeError) as e:
            print(f"claude_meter: unreadable {POLICY} ({e}); keeping the last block list", file=sys.stderr)
    return _policy


def blocked_prefixes() -> tuple[str, ...]:
    return _load_policy()["blocked"]


def blocked_apps() -> tuple[str, ...]:
    """App rules: an absolute folder (cwd or script inside it) or a systemd unit name."""
    return _load_policy().get("apps", ())


def blocked_model(req: dict) -> str:
    """The first model in the request that a blocked prefix matches, or ""."""
    rules = blocked_prefixes()
    return next((m for m in request_models(req) if _norm_model(m).startswith(rules)), "") if rules else ""


def _app_matches(rule: str, unit: str, paths) -> bool:
    if rule.startswith("/"):
        root = rule.rstrip("/") or "/"
        return any(p == root or p.startswith(root.rstrip("/") + "/") for p in paths)
    return bool(unit) and unit in (rule, rule + ".service")


def blocked_app(unit: str, paths) -> str:
    """The first app rule the caller matches, or ""."""
    return next((r for r in blocked_apps() if _app_matches(r, unit, paths)), "")


class SSEHarvest:
    """Model and final usage out of a Messages event stream, fed chunk by chunk."""

    def __init__(self):
        self.buf = b""
        self.model = ""
        self.usage: dict = {}
        self.error = ""

    def feed(self, chunk: bytes) -> None:
        self.buf += chunk
        *lines, self.buf = self.buf.split(b"\n")
        for line in lines:
            if not line.startswith(b"data:"):
                continue
            head = line[:80]
            if b"message_start" not in head and b"message_delta" not in head and b"error" not in head:
                continue
            try:
                ev = json.loads(line[5:])
            except ValueError:
                continue
            kind = ev.get("type")
            if kind == "message_start":
                msg = ev.get("message") or {}
                self.model = msg.get("model") or self.model
                self._merge(msg.get("usage") or {})
            elif kind == "message_delta":
                self._merge(ev.get("usage") or {})
            elif kind == "error":
                self.error = api_error(ev)

    def _merge(self, usage: dict) -> None:
        for k, v in usage.items():          # message_delta counts are cumulative
            if v is not None:
                self.usage[k] = v


# ── the proxy ─────────────────────────────────────────────────────────────────

class MeterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "claude-meter"
    timeout = 300                   # idle keep-alive connections close after this

    def log_message(self, fmt, *args):      # calls go to the DB, not the journal
        pass

    def setup(self):
        super().setup()
        self._who = None

    def _caller(self) -> tuple[str, str, tuple[str, ...]]:
        if self._who is None:               # once per connection
            self._who = caller(self.client_address[1], self.server.server_address[1])
        return self._who

    def _refuse(self, row: dict, t0: float, error: str, message: str) -> None:
        """Answer 403 permission_error (the SDKs don't retry it), never forward, record the attempt."""
        row.update({k: 0 for k in split_usage({})}, status=403, cost=0.0, error=error)
        self._send_json(403, {"type": "error", "error": {"type": "permission_error", "message": message}})
        row["ms"] = int((time.monotonic() - t0) * 1000)
        row.pop("_fast", None)
        row.pop("_us", None)
        record(row)

    def _read_body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            parts = []
            while True:
                size = int(self.rfile.readline(65537).split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline(65537) not in (b"\r\n", b"\n", b""):
                        pass
                    return b"".join(parts)
                parts.append(self.rfile.read(size))
                self.rfile.readline()
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data).encode()
        self.send_response_only(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_page(self) -> None:
        html = (HERE / "templates" / "claude_usage.html").read_text()
        body = html.replace(BACK_LINK, "").encode()        # no control panel behind this one
        self.send_response_only(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _proxy(self):
        if self.path.startswith("/_meter/health"):
            return self._send_json(200, {"ok": True, "db": str(DB)})
        if self.command == "GET" and self.path.startswith("/_meter"):
            self._read_body()
            path, _, query = self.path.partition("?")
            if path.rstrip("/") == "/_meter":
                return self._send_page()
            if path == "/_meter/api/usage":
                return self._send_json(200, usage_payload(dict(
                    kv.split("=", 1) for kv in query.split("&") if "=" in kv).get("days"), True))
            return self._send_json(404, {"error": "not found"})
        t0 = time.monotonic()
        body = self._read_body()
        endpoint = self.path.split("?", 1)[0]
        req = {}
        if self.command == "POST" and endpoint.startswith("/v1/") and body.lstrip()[:1] == b"{":
            try:
                req = json.loads(body)
            except ValueError:
                req = {}
            req = req if isinstance(req, dict) else {}
        unit, proc, where = self._caller()
        row = {"ts": time.time(), "unit": unit, "proc": proc, "method": self.command,
               "endpoint": endpoint, "model": _model_name(req.get("model")), "status": 0,
               "stream": int(bool(req.get("stream"))), "req_bytes": len(body),
               "feature": feature_label(req), "error": "",
               "_fast": req.get("speed") == "fast", "_us": req.get("inference_geo") == "us"}

        app = blocked_app(unit, where)
        if app:                             # the whole app is off the API, whatever the model
            return self._refuse(row, t0, f"blocked app: {app}", (
                f"Claude API calls from {short_unit(unit, proc)} ({app}) are blocked on this machine by its "
                "owner (Claude API meter policy)."))
        blocked = blocked_model(req)
        if blocked:                         # never forwarded; 403 so the SDK doesn't retry
            row["model"] = row["model"] or blocked
            return self._refuse(row, t0, f"blocked: {blocked}", (
                f"{blocked} is blocked on this machine by its owner (Claude API meter policy). "
                "Use a different model."))

        up = urlsplit(UPSTREAM)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _DROP_REQ}
        headers["Host"] = up.netloc
        if up.scheme == "https":
            conn = http.client.HTTPSConnection(up.hostname, up.port or 443, timeout=600,
                                               context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(up.hostname, up.port or 80, timeout=600)
        try:
            try:
                conn.request(self.command, self.path, body=body or None, headers=headers)
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException) as e:
                row.update(status=502, error=f"upstream unreachable: {e}"[:200])
                return self._send_json(502, {"type": "error", "error": {
                    "type": "api_error", "message": "claude_meter: api.anthropic.com unreachable"}})
            row["status"] = resp.status
            self.send_response_only(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in _DROP_RESP:
                    self.send_header(k, v)
            if "text/event-stream" in (resp.getheader("Content-Type") or ""):
                self._relay_stream(resp, row)
            else:
                data = resp.read()
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                self._harvest_json(data, row)
        except OSError as e:                # the app hung up, or upstream stalled, mid-answer
            row["error"] = row["error"] or f"connection dropped mid-answer: {e}"[:200]
            self.close_connection = True
        finally:
            conn.close()
            row["ms"] = int((time.monotonic() - t0) * 1000)
            if row.get("input_tokens") is None:
                row.update({k: 0 for k in split_usage({})}, cost=0.0)
            record(row)

    def _relay_stream(self, resp, row):
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        harvest = SSEHarvest()
        try:
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                harvest.feed(chunk)
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.write(b"0\r\n\r\n")
        finally:                            # partial streams are billed too: keep what arrived
            self._fill(row, harvest.model, harvest.usage, harvest.error)

    def _harvest_json(self, data: bytes, row):
        try:
            j = json.loads(data) if data[:1] == b"{" else {}
        except ValueError:
            j = {}
        self._fill(row, j.get("model") or "", j.get("usage") or {}, api_error(j))

    @staticmethod
    def _fill(row, model, usage, error):
        model = model or row["model"]
        t = split_usage(usage)
        row.update(t, model=model, error=row["error"] or error)
        req_fast = row.pop("_fast", False)
        row["cost"] = round(cost_usd(model, t, fast=req_fast or usage.get("speed") == "fast",
                                     us_only=row.pop("_us", False)), 6) if usage else 0.0

    do_POST = do_GET = do_DELETE = do_PUT = do_PATCH = _proxy


def make_server(port: int = PORT, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), MeterHandler)
    srv.daemon_threads = True
    return srv


def serve(port: int = PORT) -> None:
    prune()
    srv = make_server(port)
    print(f"claude_meter: listening on 127.0.0.1:{port} -> {UPSTREAM}, db {DB}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ── reports (CLI + panel) ─────────────────────────────────────────────────────

BACK_LINK = '<p class="sub"><a href="/">← Control panel</a></p>'


def short_unit(unit: str, proc: str = "") -> str:
    """app-todo.service -> todo; a shell caller keeps its script name: claude-code · tailor.py"""
    u = unit or "?"
    if u.endswith(".service"):
        u = u[:-len(".service")]
        return u[len("app-"):] if u.startswith("app-") else u
    return f"{u} · {proc}" if proc else u


def summary(days: float = 7, db: Path | None = None) -> dict:
    """Spend over the last `days`, grouped for the panel page and the CLI report."""
    since = time.time() - days * 86400
    con = _reader(db)
    host = socket.gethostname()
    if con is None:             # the meter hasn't recorded anything yet
        return {"days": days, "host": host, "calls": 0, "cost": 0.0, "tracking_since": None, "blocked_calls": 0,
                "by_service": [], "by_day": [], "features": [], "errors": []}
    try:
        q = lambda sql, *a: [dict(r) for r in con.execute(sql, (since, *a)).fetchall()]   # noqa: E731
        by_service = q("""SELECT unit, proc, model, COUNT(*) calls, SUM(status>=400 OR status=0) errors,
            SUM(input_tokens) input, SUM(output_tokens) output, SUM(cache_read) cache_read,
            SUM(cache_write_5m + cache_write_1h) cache_write, SUM(web_searches) searches,
            ROUND(SUM(cost), 4) cost FROM calls WHERE ts >= ? GROUP BY unit, proc, model ORDER BY cost DESC""")
        by_day = q("""SELECT date(ts, 'unixepoch', 'localtime') day, COUNT(*) calls,
            ROUND(SUM(cost), 4) cost FROM calls WHERE ts >= ? GROUP BY day ORDER BY day DESC""")
        features = q("""SELECT unit, proc, feature, model, COUNT(*) calls, ROUND(SUM(cost), 4) cost,
            CAST(ROUND(AVG(input_tokens + cache_read + cache_write_5m + cache_write_1h)) AS INT) avg_in,
            CAST(ROUND(AVG(output_tokens)) AS INT) avg_out
            FROM calls WHERE ts >= ? AND status < 400 GROUP BY unit, proc, feature, model
            ORDER BY cost DESC LIMIT 30""")
        errors = q("""SELECT unit, proc, model, status, error, COUNT(*) n, MAX(ts) last_ts FROM calls
            WHERE ts >= ? AND (status >= 400 OR status = 0 OR error != '')
            GROUP BY unit, proc, model, status, error ORDER BY last_ts DESC LIMIT 15""")
        total = con.execute("SELECT COUNT(*), COALESCE(SUM(cost), 0), "
                            "COALESCE(SUM(error LIKE 'blocked%'), 0) FROM calls WHERE ts >= ?",
                            (since,)).fetchone()
        first = con.execute("SELECT MIN(ts) FROM calls").fetchone()[0]
    finally:
        con.close()
    for r in by_service + features + errors:
        r["service"] = short_unit(r.pop("unit"), r.get("proc", ""))
    return {"days": days, "host": host, "calls": total[0], "cost": round(total[1], 4),
            "blocked_calls": total[2], "tracking_since": first, "by_service": by_service,
            "by_day": by_day, "features": features, "errors": errors}


def usage_payload(days, metering: bool | None = None) -> dict:
    """What the usage page fetches: the summary for `days` (0.04..400, default 7) plus the latest calls."""
    try:
        days = min(max(float(days if days is not None else 7), 0.04), 400)
    except ValueError:
        days = 7
    return {**summary(days), "recent": recent(25), "blocked": list(blocked_prefixes()),
            "blocked_apps": list(blocked_apps()),
            "metering": meter_listening() if metering is None else metering}


def recent(n: int = 30, db: Path | None = None) -> list[dict]:
    con = _reader(db)
    if con is None:
        return []
    try:
        rows = [dict(r) for r in con.execute("SELECT * FROM calls ORDER BY ts DESC LIMIT ?", (n,))]
    finally:
        con.close()
    return rows


def _table(rows: list[dict], cols: list[tuple[str, str]]) -> str:
    if not rows:
        return "  (none)\n"
    cells = [[str(r.get(k) if r.get(k) is not None else "") for k, _ in cols] for r in rows]
    widths = [max(len(h), *(len(c[i]) for c in cells)) for i, (_, h) in enumerate(cols)]
    out = "  " + "  ".join(h.ljust(w) for (_, h), w in zip(cols, widths)) + "\n"
    for c in cells:
        out += "  " + "  ".join(v.ljust(w) for v, w in zip(c, widths)) + "\n"
    return out


def report_cmd(days: float) -> None:
    s = summary(days)
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(s["tracking_since"])) if s["tracking_since"] else "never"
    print(f"Claude API, last {days:g} day(s): {s['calls']} calls, ${s['cost']:.2f}   (tracking since {since})\n")
    print("By service and model")
    print(_table(s["by_service"], [("service", "service"), ("model", "model"), ("calls", "calls"),
                                   ("errors", "err"), ("input", "in"), ("cache_read", "cache rd"),
                                   ("output", "out"), ("searches", "search"), ("cost", "$")]))
    print("By feature (system prompt start)")
    print(_table(s["features"], [("service", "service"), ("feature", "feature"), ("model", "model"),
                                 ("calls", "calls"), ("avg_in", "avg in"), ("avg_out", "avg out"),
                                 ("cost", "$")]))
    print("By day")
    print(_table(s["by_day"], [("day", "day"), ("calls", "calls"), ("cost", "$")]))
    if s["errors"]:
        print("Errors")
        print(_table(s["errors"], [("service", "service"), ("model", "model"), ("status", "status"),
                                   ("n", "n"), ("error", "error")]))


def calls_cmd(n: int) -> None:
    rows = recent(n)
    for r in rows:
        r["when"] = time.strftime("%m-%d %H:%M:%S", time.localtime(r["ts"]))
        r["service"] = short_unit(r["unit"])          # the proc column follows
        r["cost"] = f"{r['cost']:.4f}"
    print(_table(rows, [("when", "when"), ("service", "service"), ("proc", "proc"), ("model", "model"),
                        ("status", "st"), ("input_tokens", "in"), ("cache_read", "cache rd"),
                        ("output_tokens", "out"), ("cost", "$"), ("ms", "ms"), ("feature", "feature")]))


# ── systemd drop-in: route the apps through the meter ─────────────────────────

def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=120)


def meter_listening(port: int | None = None) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port or PORT), timeout=3) as s:
            s.sendall(b"GET /_meter/health HTTP/1.1\r\nHost: meter\r\nConnection: close\r\n\r\n")
            return b"200" in s.recv(64)
    except OSError:
        return False


def _matching_units() -> list[str]:
    units = []
    for prefix in DROPIN_PREFIXES:
        r = _systemctl("list-units", "--type=service", "--state=active", "--plain", "--no-legend",
                       f"{prefix}*")
        units += [line.split()[0] for line in r.stdout.splitlines() if line.strip()]
    return [u for u in units if u not in NO_RESTART]


def dropin_cmd(action: str, restart: bool) -> int:
    paths = [DROPIN_ROOT / f"{p}.service.d" / DROPIN_FILE for p in DROPIN_PREFIXES]
    if action == "status":
        for p in paths:
            print(f"{'on ' if p.exists() else 'off'}  {p}")
        print(f"meter on 127.0.0.1:{PORT}: {'answering' if meter_listening() else 'NOT answering'}")
        for u in _matching_units():
            env = _systemctl("show", u, "-p", "Environment").stdout
            print(f"  {u:<34} {'metered' if f'127.0.0.1:{PORT}' in env else 'direct (restart to pick up)'}")
        return 0
    if os.geteuid() != 0:
        print("dropin on/off writes to /etc/systemd/system: run it with sudo.", file=sys.stderr)
        return 1
    if action == "on":
        if not meter_listening():
            print(f"The meter isn't answering on 127.0.0.1:{PORT}; start app-claude-meter first "
                  "(python env_sync.py service_load claude-meter), or every app's Claude calls would fail.",
                  file=sys.stderr)
            return 1
        body = (f"# Written by {Path(__file__).resolve()} (dropin on). Remove with: dropin off\n"
                f"[Service]\nEnvironment=ANTHROPIC_BASE_URL=http://127.0.0.1:{PORT}\n")
        for p in paths:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
            print(f"wrote {p}")
    else:
        for p in paths:
            if p.exists():
                p.unlink()
                print(f"removed {p}")
            try:
                p.parent.rmdir()
            except OSError:
                pass
    _systemctl("daemon-reload")
    units = _matching_units()
    if restart:
        for u in units:            # one at a time: the e2-micro thrashes if they all start at once
            r = _systemctl("restart", u)
            print(f"restarted {u}" + ("" if r.returncode == 0 else f"  FAILED: {r.stderr.strip()[:120]}"))
            time.sleep(5)
    else:
        print("Running services pick this up when they restart (add --restart to do it now, one by one):")
        print("  " + " ".join(units))
    return 0


# ── laptop: startup hook in the conda envs ────────────────────────────────────

def _conda_sites() -> list[tuple[str, Path]]:
    """(env name, site-packages) for base and every env: the lib/pythonX.Y whose bin/pythonX.Y is the
    real interpreter (conda's bin/python3.1 is a symlink to python3.12; lib/python3.1 is a stray)."""
    roots = [("base", CONDA_ROOT)] + [(p.name, p) for p in sorted((CONDA_ROOT / "envs").glob("*")) if p.is_dir()]
    return [(name, sp) for name, root in roots for sp in sorted(root.glob("lib/python3.*/site-packages"))
            if (root / "bin" / sp.parent.name).exists()
            and (root / "bin" / sp.parent.name).resolve().name == sp.parent.name]


def _hook_files(sp: Path) -> list[Path]:
    """The hook's files in one site-packages, including compiled copies: a rewrite with the same size in
    the same second would otherwise keep running the old .pyc."""
    return [p for p in (sp / HOOK_PTH, sp / HOOK_MOD) if p.exists()] + \
        sorted(sp.glob(f"__pycache__/{Path(HOOK_MOD).stem}.*.pyc"))


def hook_cmd(action: str, envs: list[str] | None = None) -> int:
    sites = _conda_sites()
    if not sites:
        print(f"No conda envs under {CONDA_ROOT}.", file=sys.stderr)
        return 1
    if envs:
        unknown = set(envs) - {name for name, _ in sites}
        if unknown:
            print(f"No such env: {', '.join(sorted(unknown))}", file=sys.stderr)
            return 1
    if action == "status":
        print(f"meter on 127.0.0.1:{PORT}: {'answering' if meter_listening() else 'NOT answering'}")
        for name, sp in sites:
            has_sdk = (sp / "anthropic").is_dir()
            state = "hooked" if (sp / HOOK_PTH).exists() else ("not hooked" if has_sdk else "-")
            print(f"  {name:<22} {state:<11} {'anthropic' if has_sdk else 'no anthropic'}  {sp}")
        return 0
    if action == "on":
        chosen = [(n, sp) for n, sp in sites if (n in envs if envs else (sp / "anthropic").is_dir())]
        source = HOOK_SOURCE.format(script=Path(__file__).resolve(), port=PORT)
        for name, sp in chosen:
            for p in _hook_files(sp):
                p.unlink()
            (sp / HOOK_MOD).write_text(source)
            (sp / HOOK_PTH).write_text("import _claude_meter_hook\n")
            print(f"hooked {name:<22} {sp}")
        print("Python processes started from now on go through the meter (and can't reach Claude while "
              "it's down); running ones pick it up when restarted.")
    else:
        for name, sp in sites:
            if envs and name not in envs:
                continue
            gone = _hook_files(sp)
            for p in gone:
                p.unlink()
            if gone:
                print(f"unhooked {name:<22} {sp}")
    return 0


# ── blocking ──────────────────────────────────────────────────────────────────

API_HOST, API_PORT = "api.anthropic.com", 443
# claude.ai and platform.claude.com resolve to the same address as the API (seen 2026-10-30), so a
# browser on claude.ai looks like a direct API connection. Process names, truncated to 15 chars.
BROWSERS = {"firefox", "firefox-bin", "Socket Process", "Web Content", "Isolated Web Co", "chrome",
            "chromium", "chromium-browse", "msedge", "brave"}


def _write_policy(blocked, apps=None) -> None:
    """Save the model block list, and the app list (None = keep the current one)."""
    apps = blocked_apps() if apps is None else apps
    data = {"blocked": sorted(set(blocked))}
    if apps:
        data["apps"] = sorted(set(apps))
    POLICY.parent.mkdir(parents=True, exist_ok=True)
    tmp = POLICY.with_name(POLICY.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(POLICY)                         # atomic: the meter never reads half a file


def _app_rule(arg: str) -> str:
    """A folder (anything path-like) becomes its absolute real path; anything else is a systemd unit name."""
    arg = arg.strip()
    if arg.startswith(("/", "~", ".")) or "/" in arg:
        return os.path.realpath(os.path.expanduser(arg))
    return arg


def _tcp_ip(hexaddr: str) -> str:
    """/proc/net/tcp* address (little-endian 32-bit words in hex) -> textual IP."""
    raw = bytes.fromhex(hexaddr)
    raw = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
    ip = socket.inet_ntop(socket.AF_INET if len(raw) == 4 else socket.AF_INET6, raw)
    return ip[len("::ffff:"):] if ip.startswith("::ffff:") and "." in ip else ip


def _anthropic_addrs() -> set[str]:
    try:
        return {ai[4][0] for ai in socket.getaddrinfo(API_HOST, API_PORT, proto=socket.IPPROTO_TCP)}
    except OSError:
        return set()


def direct_connections(addrs: set[str], port: int) -> list[tuple[int, str]]:
    """(pid, caller) for processes with an open connection to addrs:port, i.e. around the meter. Left
    out: the meter itself, Claude Code (comm "claude"), which uses the subscription, not the key, and
    browsers (claude.ai shares the API's address)."""
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                next(f)
                for line in f:
                    p = line.split()
                    ip, _, rport = p[2].rpartition(":")
                    if p[3] == "01" and int(rport, 16) == port and _tcp_ip(ip) in addrs:
                        inodes.add(f"socket:[{p[9]}]")
        except (OSError, ValueError, IndexError, StopIteration):
            continue
    found = []
    for name in os.listdir("/proc") if inodes else []:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"/proc/{pid}/comm") as f:
                comm = f.read().strip()
        except OSError:
            continue
        if comm == "claude" or comm in BROWSERS or proc_name(pid) == "claude_meter.py":
            continue
        if any(_owns_socket(pid, ino) for ino in inodes):
            found.append((pid, short_unit(caller_unit(pid), proc_name(pid))))
    return found


def block_cmd(action: str, models: list[str]) -> int:
    current = set(blocked_prefixes())
    if action in ("add-app", "remove-app"):
        if not models:
            print(f"block {action}: name at least one folder or systemd unit, e.g. ~/Documents/apply2jobs",
                  file=sys.stderr)
            return 1
        wanted = {_app_rule(a) for a in models if a.strip()}
        apps = set(blocked_apps())
        _write_policy(current, apps | wanted if action == "add-app" else apps - wanted)
        for r in sorted(wanted):
            if r.startswith("/") and not os.path.isdir(r):
                print(f"note: {r} is not a folder here, so only a process running from it would match")
        print(f"{'blocked' if action == 'add-app' else 'unblocked'} apps: {', '.join(sorted(wanted))}")
    elif action in ("add", "remove"):
        if not models:
            print(f"block {action}: name at least one model (prefix), e.g. claude-opus-5-5", file=sys.stderr)
            return 1
        wanted = {_norm_model(m) for m in models if m.strip()}
        _write_policy(current | wanted if action == "add" else current - wanted)
        current = set(blocked_prefixes())               # read back: what the meter will see
        for m in sorted(wanted):
            if not m.startswith("claude-"):
                print(f"note: {m!r} doesn't start with claude-, so it may never match a model id")
        print(f"{'blocked' if action == 'add' else 'unblocked'}: {', '.join(sorted(wanted))}")
    current = set(blocked_prefixes())
    print(f"Blocked on this machine ({POLICY}): {', '.join(sorted(current)) or 'nothing'}")
    print(f"Blocked apps (any model): {', '.join(blocked_apps()) or 'none'}")
    if action != "status":
        print("The meter applies this to the next request; no restart needed.")
        return 0
    print(f"meter on 127.0.0.1:{PORT}: {'answering' if meter_listening() else 'NOT answering'}")
    for name, sp in _conda_sites():
        mod = sp / HOOK_MOD
        if not (sp / "anthropic").is_dir():
            continue
        if not mod.exists():
            print(f"  {name}: NOT hooked; its Python reaches Anthropic directly (run: hook on)")
        elif "create_connection" in mod.read_text():
            print(f"  {name}: old fail-open hook; goes direct while the meter is down (run: hook on)")
    con = _reader(None)
    if con is not None:
        try:
            hits = con.execute("""SELECT unit, proc, model, COUNT(*) n, MAX(ts) last FROM calls
                WHERE ts >= ? AND error LIKE 'blocked%' GROUP BY unit, proc, model ORDER BY last DESC""",
                               (time.time() - 7 * 86400,)).fetchall()
        finally:
            con.close()
        print(f"Blocked attempts, last 7 days: {sum(r['n'] for r in hits)}")
        for r in hits:
            print(f"  {r['n']:>4}  {short_unit(r['unit'], r['proc']):<40} {r['model']:<22} "
                  f"last {time.strftime('%m-%d %H:%M', time.localtime(r['last']))}")
    addrs = _anthropic_addrs()
    direct = direct_connections(addrs, API_PORT) if addrs else []
    print(f"Open connections to {API_HOST} around the meter: "
          + ("none" if addrs and not direct else "unknown (DNS failed)" if not addrs else ""))
    for pid, who in direct:
        print(f"  pid {pid}  {who}")
    print("  (left out: Claude Code, which uses the subscription, not the API key, and browsers, since "
          "claude.ai shares the API's address)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("serve", help="run the proxy")
    p.add_argument("--port", type=int, default=PORT)
    p = sub.add_parser("report", help="spend by service, model, feature and day")
    p.add_argument("--days", type=float, default=7)
    p = sub.add_parser("calls", help="most recent calls")
    p.add_argument("-n", type=int, default=30)
    p = sub.add_parser("dropin", help="route app-*/fidata-* services through the meter (sudo)")
    p.add_argument("action", choices=["on", "off", "status"])
    p.add_argument("--restart", action="store_true", help="restart the affected services one by one")
    p = sub.add_parser("hook", help="laptop: route conda envs' Python through the meter")
    p.add_argument("action", choices=["on", "off", "status"])
    p.add_argument("--env", nargs="+", metavar="NAME",
                   help="only these envs (default: on = every env with the anthropic package, off = all)")
    p = sub.add_parser("block", help="refuse requests for some models (prefixes, e.g. claude-fable), "
                                     "or every request from an app (add-app FOLDER|UNIT)")
    p.add_argument("action", choices=["add", "remove", "add-app", "remove-app", "status"])
    p.add_argument("models", nargs="*", metavar="MODEL|APP")
    args = ap.parse_args()
    if args.cmd == "serve":
        serve(args.port)
    elif args.cmd == "report":
        report_cmd(args.days)
    elif args.cmd == "calls":
        calls_cmd(args.n)
    elif args.cmd == "dropin":
        return dropin_cmd(args.action, args.restart)
    elif args.cmd == "hook":
        return hook_cmd(args.action, args.env)
    elif args.cmd == "block":
        return block_cmd(args.action, args.models)
    else:
        ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
