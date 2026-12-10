"""claude_meter.py against a fake api.anthropic.com, driven by the real anthropic SDK.

Sandboxed: the meter's DB, upstream, block policy, systemd drop-in folder and conda root all point into
tmp_path, systemctl and DNS are stubbed, and the only sockets are loopback ones the test opens itself.

Run:  conda run -n p312 python -m pytest test_claude_meter.py -q
"""
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import anthropic
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_meter as cm  # noqa: E402

HAIKU = "claude-haiku-4-5-20251001"
SYSTEM = "You are the food bot's meal parser. Extract every item, its portion and calories."


def _sse(name, data):
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()


class FakeAnthropic(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list = []

    def log_message(self, *a):
        pass

    def _json(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        FakeAnthropic.seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                   "body": body})
        if self.path.startswith("/v1/messages/count_tokens"):
            return self._json(200, {"input_tokens": 42})
        model = body.get("model", "")
        if "/" in model:
            return self._json(404, {"type": "error", "error": {"type": "not_found_error",
                                                               "message": f"model: {model}"}})
        if body.get("stream"):
            events = [
                _sse("message_start", {"type": "message_start", "message": {
                    "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
                    "stop_reason": None, "stop_sequence": None,
                    "usage": {"input_tokens": 1000, "cache_read_input_tokens": 500,
                              "cache_creation_input_tokens": 200, "output_tokens": 1,
                              "cache_creation": {"ephemeral_5m_input_tokens": 200,
                                                 "ephemeral_1h_input_tokens": 0}}}}),
                _sse("content_block_start", {"type": "content_block_start", "index": 0,
                                             "content_block": {"type": "text", "text": ""}}),
                _sse("ping", {"type": "ping"}),
                _sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                                             "delta": {"type": "text_delta", "text": "hello "}}),
                _sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                                             "delta": {"type": "text_delta", "text": "world"}}),
                _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
                _sse("message_delta", {"type": "message_delta",
                                       "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                       "usage": {"output_tokens": 300}}),
                _sse("message_stop", {"type": "message_stop"}),
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for payload in events:                 # split each event so lines straddle chunks
                for part in (payload[:7], payload[7:]):
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.write(b"0\r\n\r\n")
            return None
        return self._json(200, {"id": "msg_2", "type": "message", "role": "assistant", "model": model,
                                "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                "stop_sequence": None,
                                "usage": {"input_tokens": 1200, "output_tokens": 80,
                                          "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                                          "server_tool_use": {"web_search_requests": 2}}})


def _serve(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def meter(tmp_path, monkeypatch):
    FakeAnthropic.seen = []
    up = _serve(ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic))
    monkeypatch.setattr(cm, "DB", tmp_path / "meter.db")
    monkeypatch.setattr(cm, "UPSTREAM", f"http://127.0.0.1:{up.server_address[1]}")
    monkeypatch.setattr(cm, "DROPIN_ROOT", tmp_path / "systemd")
    monkeypatch.setattr(cm, "CONDA_ROOT", tmp_path / "conda")
    monkeypatch.setattr(cm, "POLICY", tmp_path / "policy.json")
    monkeypatch.setattr(cm, "_policy", {"key": None, "blocked": ()})
    monkeypatch.setattr(cm, "_anthropic_addrs", lambda: {"192.0.2.1"})    # TEST-NET: no DNS lookups
    monkeypatch.setattr(cm, "_systemctl", lambda *a: pytest.fail(f"unstubbed systemctl {a}"))
    srv = _serve(cm.make_server(0))
    port = srv.server_address[1]
    monkeypatch.setattr(cm, "PORT", port)
    client = anthropic.Anthropic(api_key="sk-test-not-a-key", base_url=f"http://127.0.0.1:{port}",
                                 max_retries=0)
    yield SimpleNamespace(port=port, url=f"http://127.0.0.1:{port}", up=up, db=tmp_path / "meter.db",
                          client=client, tmp=tmp_path)
    srv.shutdown()
    up.shutdown()


def rows(db, n=1):
    """The meter records a call just after answering it, so wait for the rows to land."""
    deadline = time.time() + 10
    while True:
        got = [r for r in reversed(cm.recent(100, db))] if Path(db).exists() else []
        if len(got) >= n or time.time() > deadline:
            return got
        time.sleep(0.05)


def test_plain_call_is_forwarded_and_priced(meter):
    r = meter.client.messages.create(model=HAIKU, max_tokens=50, system=SYSTEM,
                                     messages=[{"role": "user", "content": "2 eggs"}])
    assert r.content[0].text == "ok"
    (row,) = rows(meter.db)
    assert (row["model"], row["status"], row["stream"], row["endpoint"]) == (HAIKU, 200, 0, "/v1/messages")
    assert (row["input_tokens"], row["output_tokens"], row["web_searches"]) == (1200, 80, 2)
    assert row["cost"] == pytest.approx(1200 * 1 / 1e6 + 80 * 5 / 1e6 + 2 * 0.01)
    assert row["feature"] == SYSTEM[:60]
    assert row["unit"] == cm.caller_unit(os.getpid()) and row["proc"] == cm.proc_name(os.getpid()) != ""
    sent = FakeAnthropic.seen[0]["headers"]
    assert sent["x-api-key"] == "sk-test-not-a-key"
    assert sent.get("accept-encoding", "identity") == "identity"   # so the answer comes back readable
    assert sent["host"] == cm.UPSTREAM.split("//")[1]


def test_stream_is_relayed_and_priced(meter):
    with meter.client.messages.stream(model="claude-sonnet-4-6", max_tokens=50,
                                      messages=[{"role": "user", "content": "hi"}]) as s:
        text = "".join(s.text_stream)
        final = s.get_final_message()
    assert text == "hello world" and final.usage.output_tokens == 300
    (row,) = rows(meter.db)
    assert (row["stream"], row["input_tokens"], row["cache_read"], row["cache_write_5m"],
            row["output_tokens"]) == (1, 1000, 500, 200, 300)
    assert row["cost"] == pytest.approx((1000 * 3 + 200 * 3.75 + 500 * 0.30 + 300 * 15) / 1e6)


def test_api_error_is_recorded_unpriced(meter):
    with pytest.raises(anthropic.NotFoundError):
        meter.client.messages.create(model="anthropic/claude-opus-5.5", max_tokens=10,
                                     messages=[{"role": "user", "content": "x"}])
    (row,) = rows(meter.db)
    assert row["status"] == 404 and row["error"].startswith("not_found_error") and row["cost"] == 0


def test_other_endpoints_pass_through(meter):
    n = meter.client.messages.count_tokens(model=HAIKU, messages=[{"role": "user", "content": "x"}])
    assert n.input_tokens == 42
    (row,) = rows(meter.db)
    assert row["endpoint"] == "/v1/messages/count_tokens" and row["cost"] == 0


def test_upstream_down_gives_502_and_a_row(meter, monkeypatch):
    meter.up.shutdown()
    meter.up.server_close()
    with pytest.raises(anthropic.APIStatusError) as e:
        meter.client.messages.create(model=HAIKU, max_tokens=10, messages=[{"role": "user", "content": "x"}])
    assert e.value.status_code == 502
    (row,) = rows(meter.db)
    assert row["status"] == 502 and "unreachable" in row["error"]


def test_other_process_is_attributed_by_script_name(meter):
    script = meter.tmp / "fake_food_bot.py"
    script.write_text(
        "import json, sys, urllib.request\n"
        "req = urllib.request.Request(sys.argv[1] + '/v1/messages', method='POST', data=json.dumps("
        "{'model': 'claude-haiku-4-5', 'max_tokens': 5, 'messages': []}).encode(),"
        " headers={'content-type': 'application/json', 'x-api-key': 'k'})\n"
        "print(urllib.request.urlopen(req).status)\n")
    out = subprocess.run([sys.executable, str(script), meter.url], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "200", out.stderr
    (row,) = rows(meter.db)
    assert row["proc"] == "fake_food_bot.py"


def test_api_key_is_never_stored(meter):
    meter.client.messages.create(model=HAIKU, max_tokens=5, messages=[{"role": "user", "content": "x"}])
    assert rows(meter.db)
    blob = b"".join(p.read_bytes() for p in meter.db.parent.glob("meter.db*"))
    assert blob and b"sk-test-not-a-key" not in blob


def test_summary_and_cli(meter):
    meter.client.messages.create(model=HAIKU, max_tokens=5, system=SYSTEM,
                                 messages=[{"role": "user", "content": "x"}])
    with meter.client.messages.stream(model="claude-sonnet-4-6", max_tokens=5,
                                      messages=[{"role": "user", "content": "x"}]) as s:
        s.get_final_message()
    rows(meter.db, 2)
    s = cm.summary(1, meter.db)
    assert s["calls"] == 2 and s["cost"] == pytest.approx(0.0216 + 0.0084, abs=1e-4)
    assert {r["model"] for r in s["by_service"]} == {HAIKU, "claude-sonnet-4-6"}
    env = {**os.environ, "CLAUDE_METER_DB": str(meter.db)}
    here = Path(cm.__file__).parent
    for args in (["report", "--days", "1"], ["calls", "-n", "5"], ["--help"]):
        out = subprocess.run([sys.executable, "claude_meter.py", *args], cwd=here, env=env,
                             capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
    assert "claude-sonnet-4-6" in out.stdout or "Claude API meter" in out.stdout


def test_pricing():
    t = dict(input_tokens=0, output_tokens=0, cache_write_5m=0, cache_write_1h=0, cache_read=0, web_searches=0)
    assert cm.price_of("claude-opus-5-5") == (4.0, 5.0, 8.0, 0.20, 20.0)
    assert cm.price_of("claude-opus-5") == (5.0, 6.25, 10.0, 0.50, 25.0)
    assert cm.price_of("claude-sonnet-4-6")[0] == 3.0
    assert cm.price_of("claude-opus-4-20250514")[0] == 15.0
    assert cm.price_of("something-new") == cm.DEFAULT_PRICE
    assert cm.cost_usd("claude-haiku-5-5", {**t, "input_tokens": 100_000}) == pytest.approx(0.01)
    assert cm.cost_usd("claude-haiku-5-5", {**t, "input_tokens": 50_000, "cache_read": 60_000}) == \
        pytest.approx((50_000 * 0.50 + 60_000 * 0.05) / 1e6)              # over 100k: long-prompt prices
    assert cm.cost_usd("claude-opus-5-5", {**t, "output_tokens": 1_000_000}, fast=True) == pytest.approx(40.0)
    assert cm.cost_usd("claude-sonnet-5", {**t, "cache_write_1h": 1_000_000}, us_only=True) == pytest.approx(4.4)
    assert cm.split_usage({"cache_creation_input_tokens": 7})["cache_write_5m"] == 7


def test_sse_harvest_byte_by_byte():
    h = cm.SSEHarvest()
    blob = (_sse("message_start", {"type": "message_start", "message": {"model": "m", "usage": {"input_tokens": 9}}})
            + _sse("message_delta", {"type": "message_delta", "usage": {"output_tokens": 4, "input_tokens": None}}))
    for i in range(len(blob)):
        h.feed(blob[i:i + 1])
    assert h.model == "m" and h.usage == {"input_tokens": 9, "output_tokens": 4}


def test_dropin_on_off(meter, monkeypatch):
    calls = []

    def fake_systemctl(*args):
        calls.append(args)
        out = ""
        if args[0] == "list-units" and args[-1] == "app-*":
            out = "app-stm.service loaded active running STM\napp-claude-meter.service loaded active running M\n"
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(cm, "_systemctl", fake_systemctl)
    monkeypatch.setattr(cm.time, "sleep", lambda s: None)
    monkeypatch.setattr(cm.os, "geteuid", lambda: 1000)
    assert cm.dropin_cmd("on", False) == 1                                 # not root
    monkeypatch.setattr(cm.os, "geteuid", lambda: 0)
    assert cm.dropin_cmd("on", True) == 0
    files = [cm.DROPIN_ROOT / f"{p}.service.d" / cm.DROPIN_FILE for p in cm.DROPIN_PREFIXES]
    assert all(f"ANTHROPIC_BASE_URL=http://127.0.0.1:{meter.port}" in f.read_text() for f in files)
    restarted = [a[1] for a in calls if a[0] == "restart"]
    assert restarted == ["app-stm.service"]                                # never the meter itself
    assert ("daemon-reload",) in calls
    assert cm.dropin_cmd("off", False) == 0
    assert not any(f.exists() or f.parent.exists() for f in files)


def test_dropin_refuses_when_meter_is_down(meter, monkeypatch):
    monkeypatch.setattr(cm, "_systemctl", lambda *a: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(cm.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cm, "PORT", 1)                                     # nothing listens there
    assert cm.dropin_cmd("on", False) == 1
    assert not cm.DROPIN_ROOT.exists()


def test_shell_callers_are_named_by_who_started_them(monkeypatch):
    comms = cm._ancestor_comms(os.getpid())
    assert comms[0] == Path("/proc/self/comm").read_text().strip() and len(comms) > 1
    monkeypatch.setattr(cm, "unit_of", lambda pid: "snap.code.code-1234.scope")
    monkeypatch.setattr(cm, "_ancestor_comms", lambda pid: ["python", "bash", "claude", "code"])
    assert cm.caller_unit(1) == "claude-code"
    monkeypatch.setattr(cm, "_ancestor_comms", lambda pid: ["python", "bash", "code"])
    assert cm.caller_unit(1) == "terminal"
    monkeypatch.setattr(cm, "unit_of", lambda pid: "jobbot.service")
    assert cm.caller_unit(1) == "jobbot.service"
    assert cm.short_unit("app-todo.service", "run_bots.py") == "todo"
    assert cm.short_unit("claude-code", "jobbot_tailor.py") == "claude-code · jobbot_tailor.py"


def test_meter_serves_its_own_page(meter):
    import urllib.error
    import urllib.request
    meter.client.messages.create(model=HAIKU, max_tokens=5, messages=[{"role": "user", "content": "x"}])
    rows(meter.db)
    page = urllib.request.urlopen(meter.url + "/_meter/").read().decode()
    assert "Claude API usage" in page and cm.BACK_LINK not in page
    assert cm.BACK_LINK in (Path(cm.__file__).parent / "templates" / "claude_usage.html").read_text()
    data = json.loads(urllib.request.urlopen(meter.url + "/_meter/api/usage?days=1").read())
    assert data["calls"] == 1 and data["metering"] is True and data["host"] and len(data["recent"]) == 1
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(meter.url + "/_meter/nope")
    assert e.value.code == 404
    assert len(rows(meter.db)) == 1                     # page views aren't recorded as calls


def _fake_env(root, ver, sdk):
    sp = root / "lib" / f"python{ver}" / "site-packages"
    sp.mkdir(parents=True)
    (root / "bin").mkdir(exist_ok=True)
    (root / "bin" / f"python{ver}").touch()
    if sdk:
        (sp / "anthropic").mkdir()
    return sp


def test_hook_on_off_status(meter, capsys):
    base = _fake_env(cm.CONDA_ROOT, "3.9", sdk=True)
    a = _fake_env(cm.CONDA_ROOT / "envs" / "a", "3.12", sdk=True)
    b = _fake_env(cm.CONDA_ROOT / "envs" / "b", "3.14", sdk=False)
    stray = cm.CONDA_ROOT / "envs" / "a" / "lib" / "python3.1" / "site-packages"   # conda's leftover
    (stray / "anthropic").mkdir(parents=True)
    (cm.CONDA_ROOT / "envs" / "a" / "bin" / "python3.1").symlink_to("python3.12")
    assert [n for n, _ in cm._conda_sites()] == ["base", "a", "b"]
    assert cm.hook_cmd("on") == 0
    assert all((sp / cm.HOOK_PTH).exists() for sp in (base, a)) and not (b / cm.HOOK_PTH).exists()
    assert not (stray / cm.HOOK_PTH).exists()
    assert (a / cm.HOOK_PTH).read_text() == "import _claude_meter_hook\n"
    assert cm.hook_cmd("on", ["b"]) == 0 and (b / cm.HOOK_PTH).exists()
    assert cm.hook_cmd("on", ["nope"]) == 1
    capsys.readouterr()
    assert cm.hook_cmd("status") == 0
    out = capsys.readouterr().out
    assert "answering" in out and out.count("hooked") == 3
    assert cm.hook_cmd("off", ["a"]) == 0
    assert not (a / cm.HOOK_PTH).exists() and not (a / cm.HOOK_MOD).exists() and (base / cm.HOOK_PTH).exists()
    assert cm.hook_cmd("off") == 0
    assert not list(cm.CONDA_ROOT.rglob("*claude_meter_hook*"))


def test_hook_routes_even_when_the_meter_is_down(meter, monkeypatch):
    sp = _fake_env(cm.CONDA_ROOT / "envs" / "a", "3.12", sdk=True)
    clean = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_BASE_URL", "CLAUDE_METER_BYPASS")}

    def base_url(port, **env):
        monkeypatch.setattr(cm, "PORT", port)
        cm.hook_cmd("on")                               # rewritten in place, as after a port change
        code = (f"import sys; sys.path.insert(0, {str(sp)!r}); import _claude_meter_hook, os; "
                "print(os.environ.get('ANTHROPIC_BASE_URL', ''))")
        out = subprocess.run([sys.executable, "-S", "-c", code], env={**clean, **env},   # -S: not this env's hook
                             capture_output=True, text=True, timeout=60)
        assert out.returncode == 0 and out.stderr == "", out.stderr
        return out.stdout.strip()

    assert base_url(meter.port) == meter.url
    assert base_url(1) == "http://127.0.0.1:1"          # nothing listens: calls fail rather than go direct
    assert base_url(meter.port, ANTHROPIC_BASE_URL="http://127.0.0.1:8100/_anthropic") == \
        "http://127.0.0.1:8100/_anthropic"              # the portal backends keep their own setting
    assert base_url(meter.port, ANTHROPIC_BASE_URL="http://localhost:9999") == "http://localhost:9999"
    assert base_url(meter.port, ANTHROPIC_BASE_URL="http://[::1]:9999/") == "http://[::1]:9999/"
    assert base_url(meter.port, ANTHROPIC_BASE_URL="https://api.anthropic.com") == meter.url   # around the meter
    assert base_url(meter.port, CLAUDE_METER_BYPASS="1") == meter.url                       # no bypass


MSG = [{"role": "user", "content": "x"}]


def test_blocked_models_are_refused_and_never_forwarded(meter):
    assert cm.block_cmd("add", ["claude-opus-5-5", "Claude-Fable"]) == 0
    assert json.loads(cm.POLICY.read_text()) == {"blocked": ["claude-fable", "claude-opus-5-5"]}
    for model in ("claude-opus-5-5", "claude-fable-5-1", "claude-fable-5-20260101"):
        with pytest.raises(anthropic.PermissionDeniedError) as e:
            meter.client.messages.create(model=model, max_tokens=5, messages=MSG)
        assert f"{model} is blocked on this machine" in str(e.value)
    with pytest.raises(anthropic.PermissionDeniedError):
        with meter.client.messages.stream(model="claude-opus-5-5", max_tokens=5, messages=MSG) as s:
            s.get_final_message()
    with pytest.raises(anthropic.PermissionDeniedError):
        meter.client.messages.count_tokens(model="claude-opus-5-5", messages=MSG)
    retrying = anthropic.Anthropic(api_key="sk-test-not-a-key", base_url=meter.url)     # default retries
    with pytest.raises(anthropic.PermissionDeniedError):
        retrying.messages.create(model="claude-fable-5", max_tokens=5, messages=MSG)
    assert FakeAnthropic.seen == []                     # nothing reached "Anthropic"
    blocked = rows(meter.db, 6)
    assert len(blocked) == 6                            # one row per attempt: the 403 wasn't retried
    assert all(r["status"] == 403 and r["error"] == f"blocked: {r['model']}" and r["cost"] == 0 for r in blocked)
    assert meter.client.messages.create(model="claude-opus-5", max_tokens=5, messages=MSG).content[0].text == "ok"
    assert meter.client.messages.create(model="claude-sonnet-5-5", max_tokens=5, messages=MSG).content[0].text == "ok"
    assert len(FakeAnthropic.seen) == 2                 # Opus 5 isn't Opus 5.5
    s = cm.summary(1, meter.db)
    assert s["blocked_calls"] == 6 and s["calls"] == 8
    assert cm.usage_payload(1, True)["blocked"] == ["claude-fable", "claude-opus-5-5"]


def test_a_batch_naming_a_blocked_model_is_refused(meter):
    import urllib.error
    import urllib.request
    cm.block_cmd("add", ["claude-fable"])
    body = {"requests": [{"custom_id": "a", "params": {"model": "claude-haiku-4-5", "max_tokens": 5, "messages": MSG}},
                         {"custom_id": "b", "params": {"model": "claude-fable-5-1", "max_tokens": 5, "messages": MSG}}]}
    req = urllib.request.Request(meter.url + "/v1/messages/batches", method="POST", data=b"  " + json.dumps(body).encode(),
                                 headers={"content-type": "application/json", "x-api-key": "k"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 403 and json.loads(e.value.read())["error"]["type"] == "permission_error"
    assert FakeAnthropic.seen == [] and rows(meter.db)[0]["error"] == "blocked: claude-fable-5-1"
    assert cm.request_models({"model": {"id": "claude-fable-5"}}) == ["claude-fable-5"]


def test_block_list_changes_apply_without_a_restart(meter, capsys):
    cm.block_cmd("add", ["claude-opus-5-5"])
    with pytest.raises(anthropic.PermissionDeniedError):
        meter.client.messages.create(model="claude-opus-5-5", max_tokens=5, messages=MSG)
    cm.block_cmd("remove", ["claude-opus-5-5"])
    assert meter.client.messages.create(model="claude-opus-5-5", max_tokens=5, messages=MSG).content[0].text == "ok"
    cm.block_cmd("add", ["claude-opus-5-5"])
    cm.POLICY.write_text("{not json")                   # a broken file keeps the last good list
    assert cm.blocked_prefixes() == ("claude-opus-5-5",)
    cm.POLICY.unlink()                                  # no file: nothing blocked
    assert cm.blocked_prefixes() == ()
    assert cm.block_cmd("add", []) == 1
    capsys.readouterr()
    cm.block_cmd("add", ["claude-fable"])
    with pytest.raises(anthropic.PermissionDeniedError):
        meter.client.messages.create(model="claude-fable-5", max_tokens=5, messages=MSG)
    rows(meter.db, 3)
    capsys.readouterr()
    assert cm.block_cmd("status", []) == 0
    out = capsys.readouterr().out
    assert "Blocked on this machine" in out and "claude-fable" in out and "answering" in out
    assert "Blocked attempts, last 7 days: 2" in out and "around the meter: none" in out


CALL_SCRIPT = (
    "import json, sys, urllib.error, urllib.request\n"
    "req = urllib.request.Request(sys.argv[1] + '/v1/messages', method='POST', data=json.dumps("
    "{'model': 'claude-haiku-4-5', 'max_tokens': 5, 'messages': []}).encode(),"
    " headers={'content-type': 'application/json', 'x-api-key': 'k'})\n"
    "try:\n"
    "    print(urllib.request.urlopen(req).status)\n"
    "except urllib.error.HTTPError as e:\n"
    "    print(e.code, json.loads(e.read())['error']['message'])\n")


def test_blocked_apps_are_refused_whatever_the_model(meter, capsys):
    app = (meter.tmp / "job_app").resolve()
    app.mkdir()
    inside, outside = app / "fake_job_bot.py", meter.tmp / "fake_other_bot.py"
    inside.write_text(CALL_SCRIPT)
    outside.write_text(CALL_SCRIPT)
    run = lambda script, cwd: subprocess.run([sys.executable, str(script), meter.url], cwd=cwd,  # noqa: E731
                                             capture_output=True, text=True, timeout=60).stdout.strip()
    cm.block_cmd("add", ["claude-fable"])
    assert cm.block_cmd("add-app", [str(app), "jobbot.service"]) == 0
    assert json.loads(cm.POLICY.read_text()) == {"blocked": ["claude-fable"], "apps": sorted([str(app), "jobbot.service"])}
    assert run(inside, meter.tmp).startswith("403 Claude API calls from")        # its script is in the folder
    assert run(outside, app).startswith("403 Claude API calls from")             # it runs from the folder
    assert meter.client.messages.create(model=HAIKU, max_tokens=5, messages=MSG).content[0].text == "ok"
    assert run(outside, meter.tmp) == "200"                                       # other apps are untouched
    assert len(FakeAnthropic.seen) == 2                                           # the two refusals never left
    got = rows(meter.db, 4)
    refused = [r for r in got if r["status"] == 403]
    assert len(refused) == 2 and all(r["error"] == f"blocked app: {app}" and r["cost"] == 0 for r in refused)
    assert cm.summary(1, meter.db)["blocked_calls"] == 2
    assert cm._app_matches("jobbot.service", "jobbot.service", ()) and cm._app_matches("jobbot", "jobbot.service", ())
    assert not cm._app_matches("jobbot.service", "", ())
    assert not cm._app_matches(str(app), "x.service", (str(app) + "-other",))   # a sibling folder doesn't match
    cm.block_cmd("remove-app", [str(app), "jobbot.service"])
    assert json.loads(cm.POLICY.read_text()) == {"blocked": ["claude-fable"]}
    assert run(inside, meter.tmp) == "200"
    cm.block_cmd("add-app", [str(app)])
    cm.block_cmd("add", ["claude-opus-5-5"])                                      # model edits keep the apps
    assert json.loads(cm.POLICY.read_text())["apps"] == [str(app)]
    assert cm.usage_payload(1, True)["blocked_apps"] == [str(app)]
    assert cm.block_cmd("add-app", []) == 1
    capsys.readouterr()
    assert cm.block_cmd("status", []) == 0
    out = capsys.readouterr().out
    assert f"Blocked apps (any model): {app}" in out and "Blocked attempts, last 7 days: 2" in out


def test_direct_connections_are_found(meter):
    import socket
    up_port = meter.up.server_address[1]
    with socket.create_connection(("127.0.0.1", up_port)) as s:
        s.sendall(b"")
        found = cm.direct_connections({"127.0.0.1"}, up_port)
    assert os.getpid() in [pid for pid, _ in found]
    assert cm.direct_connections({"192.0.2.1"}, up_port) == []
    assert cm._tcp_ip("0100007F") == "127.0.0.1"
    assert cm._tcp_ip("0000000000000000FFFF00000100007F") == "127.0.0.1"
