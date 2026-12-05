# SPDX-License-Identifier: MIT
"""Beacon A2A <-> the official JavaScript SDK (@a2a-js/sdk), both directions.

Optional: needs Node.js >= 20 and ``npm ci`` in ``tests/interop/js``. Skipped
cleanly (with the hint) when either is missing.

(1) JS SDK client -> Beacon ``A2AServer`` (``tests/interop/js/client.mjs``).
(2) Beacon ``A2AClient`` -> JS SDK server, a plain echo agent with no Beacon
    awareness (``tests/interop/js/server.mjs``). There is no JavaScript port of
    Beacon's Ed25519 envelope signing, so a Beacon-aware JS agent is out of
    scope: the JS server can only echo, and its "reply" must never count as
    verified.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from beacon_skill import codec, storage
from beacon_skill.a2a import models
from beacon_skill.a2a.card import validate_a2a_card, verify_a2a_card_beacon
from beacon_skill.a2a.client import A2AClient, A2AError, _bind_reply
from beacon_skill.a2a.mapping import envelope_to_message, extract_reply_envelope
from beacon_skill.a2a.server import A2AServer, make_default_handler
from beacon_skill.guard import clear_nonce_cache
from beacon_skill.identity import AgentIdentity

JS_DIR = Path(__file__).resolve().parent / "interop" / "js"
HOLD_TEXT = "beacon-js-peer:hold"  # must match server.mjs
NODE_TIMEOUT = 60.0


def _expected_sdk_version(js_dir=JS_DIR):
    """The pinned @a2a-js/sdk version. Read lazily: never at import time, so a
    tree without ``tests/interop/js`` (an unpacked sdist ships only
    ``tests/test*.py``) skips instead of failing collection."""
    return json.loads((js_dir / "package.json").read_text("utf-8"))["dependencies"]["@a2a-js/sdk"]


def _node_skip_reason(js_dir=JS_DIR):
    if not (js_dir / "package.json").is_file():
        return "JS interop harness not present (%s/package.json missing)" % js_dir
    node = shutil.which("node")
    if node is None:
        return "node not found on PATH (needs Node.js >= 20 for @a2a-js/sdk)"
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10)
        major = int(re.match(r"v(\d+)", out.stdout.strip()).group(1))
    except Exception as exc:  # broken node install
        return "could not run `node --version`: %s" % (exc,)
    if major < 20:
        return "@a2a-js/sdk needs Node.js >= 20, found %s" % out.stdout.strip()
    if not (js_dir / "node_modules" / "@a2a-js" / "sdk" / "package.json").is_file():
        return "JS interop deps not installed: run `npm ci` in %s" % js_dir
    return None


_SKIP = _node_skip_reason()
pytestmark = pytest.mark.skipif(_SKIP is not None, reason=_SKIP or "")
NODE = shutil.which("node") or "node"


@pytest.fixture(autouse=True)
def beacon_dir(tmp_path, monkeypatch):
    d = tmp_path / ".beacon"
    d.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("BEACON_INBOX_PATH", raising=False)
    monkeypatch.setattr(storage, "_dir", lambda: d)
    clear_nonce_cache()
    return d


def _signed(identity, **extra):
    payload = {"kind": "hello", "text": "hello from beacon via a2a-js", "ts": int(time.time())}
    payload.update(extra)
    wire = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=True)
    return json.loads(wire.split("\n", 1)[1])


def _inbox(beacon_dir):
    path = beacon_dir / "inbox.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


@pytest.fixture
def sender():
    return AgentIdentity.generate()


# ── (1) JS SDK client -> Beacon A2AServer ──


@pytest.fixture
def beacon_server():
    """Beacon B serving A2A on 127.0.0.1:0; records every inbound its handler sees."""
    ident = AgentIdentity.generate()
    seen = []
    default = make_default_handler(ident)

    def handler(inbound):
        seen.append(inbound)
        return default(inbound)

    srv = A2AServer(ident, handler=handler, store_inbox=True)
    srv.start()
    try:
        yield srv, ident, seen
    finally:
        srv.stop()


def _run_js_client(base_url, message, tmp_path, *flags):
    msg_file = tmp_path / "message.json"
    msg_file.write_text(json.dumps(message), "utf-8")
    proc = subprocess.run(
        [NODE, str(JS_DIR / "client.mjs"), base_url, str(msg_file), *flags],
        cwd=str(JS_DIR),
        capture_output=True,
        text=True,
        timeout=NODE_TIMEOUT,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, "client.mjs printed nothing (rc=%s) stderr=%s" % (proc.returncode, proc.stderr[-2000:])
    return proc.returncode, json.loads(lines[-1])


def test_js_client_signed_envelope_verifies_both_ways(beacon_server, sender, tmp_path, beacon_dir):
    srv, ident_b, seen = beacon_server
    env = _signed(sender)
    rc, out = _run_js_client(srv.url, envelope_to_message(env), tmp_path, "--get", "--cancel")
    assert rc == 0, out

    # The JS client resolved our card, picked JSON-RPC and speaks 1.0.
    assert out["sdk_version"] == _expected_sdk_version()
    assert out["transport"] == "JSONRPC"
    assert out["protocol_version"] == models.A2A_PROTOCOL_VERSION
    card = out["card"]  # parsed by the JS SDK and re-serialized with its toJSON
    assert validate_a2a_card(card) == []
    assert verify_a2a_card_beacon(card, fetched_from=srv.url + models.AGENT_CARD_PATH) == ident_b.agent_id

    # Server side: B verified A's envelope and recorded it.
    assert len(seen) == 1
    inbound = seen[0]
    assert inbound["verified"] is True and inbound["source"] == "a2a"
    assert inbound["agent_id"] == sender.agent_id
    assert inbound["envelope"]["nonce"] == env["nonce"]
    rec = _inbox(beacon_dir)
    assert len(rec) == 1
    assert rec[0]["platform"] == "a2a" and rec[0]["verified"] is True

    # Result as the JS SDK hands it back: wrapped 1.0 Task, enum names, metadata.
    task = out["result"]["task"]
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED
    assert task["status"]["message"]["role"] == models.ROLE_AGENT
    assert task["metadata"]["beacon"]["inbound_verified"] is True
    assert task["metadata"]["beacon"]["inbound_agent_id"] == sender.agent_id

    # B's signed reply survives the JS SDK (no int -> float change in JS) and
    # satisfies the Beacon client's reply-binding rules.
    reply = extract_reply_envelope(task)
    assert reply is not None
    assert isinstance(reply["ts"], int)
    assert codec.verify_envelope(reply) is True
    bound = _bind_reply(env, task, None)
    assert bound["reply_verified"] is True, bound
    assert bound["reply_signature"] == "valid"
    assert bound["reply_agent_id"] == ident_b.agent_id
    assert reply["re"] == env["nonce"] and reply["to"] == sender.agent_id

    # GetTask / CancelTask from the JS client.
    assert out["get_task"]["ok"] is True
    assert out["get_task"]["task"]["id"] == task["id"]
    assert out["get_task"]["task"]["status"]["state"] == models.TASK_STATE_COMPLETED
    assert out["cancel"]["ok"] is False
    assert out["cancel"]["error"]["code"] == models.ERR_TASK_NOT_CANCELABLE
    assert out["cancel"]["error"]["name"] == "TaskNotCancelableError"


def test_js_client_plain_text_is_unverified(beacon_server, tmp_path, beacon_dir):
    srv, ident_b, seen = beacon_server
    msg = models.make_message(models.ROLE_USER, [models.text_part("plain hello from a2a-js")])
    rc, out = _run_js_client(srv.url, msg, tmp_path)
    assert rc == 0, out

    assert len(seen) == 1
    assert seen[0]["verified"] is False
    assert seen[0]["envelope"] is None and seen[0]["kind"] == "a2a_message"
    rec = _inbox(beacon_dir)
    assert len(rec) == 1 and rec[0]["verified"] is False and rec[0]["from"] == "a2a"

    task = out["result"]["task"]
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED
    assert task["metadata"]["beacon"]["inbound_verified"] is False
    assert task["metadata"]["beacon"]["inbound_agent_id"] is None
    # B signs only its own fixed ack, addressed to the unauthenticated "a2a"
    # sender; nothing the JS client wrote ends up under B's signature.
    reply = extract_reply_envelope(task)
    assert codec.verify_envelope(reply) is True
    assert reply["agent_id"] == ident_b.agent_id
    assert reply["to"] == "a2a" and reply["text"] == "ack"
    assert reply["re"].startswith("sha256:")
    assert "plain hello" not in json.dumps(reply)


def test_js_client_tampered_envelope_rejected(beacon_server, sender, tmp_path, beacon_dir):
    srv, _, seen = beacon_server
    env = _signed(sender, text="original")
    env["text"] = "tampered"
    rc, out = _run_js_client(srv.url, envelope_to_message(env), tmp_path)
    assert rc == 1
    err = out["error"]
    assert err["stage"] == "send"
    assert err["code"] == models.ERR_INVALID_PARAMS
    assert seen == [] and _inbox(beacon_dir) == []


# ── (2) Beacon A2AClient -> JS SDK server ──


@pytest.fixture
def js_server():
    proc = subprocess.Popen(
        [NODE, str(JS_DIR / "server.mjs")],
        cwd=str(JS_DIR),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = _readline_with_timeout(proc, 30.0)
        info = json.loads(line)
        assert info["ready"] is True, info
        yield info
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:
                pass


def _readline_with_timeout(proc, timeout):
    import threading

    box = {}

    def read():
        box["line"] = proc.stdout.readline()

    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive() or not box.get("line"):
        proc.kill()
        err = proc.stderr.read() if proc.stderr else ""
        raise AssertionError("server.mjs did not report ready: %s" % err[-2000:])
    return box["line"]


def test_beacon_client_reads_js_card(js_server):
    assert js_server["sdk_version"] == _expected_sdk_version()
    with A2AClient(js_server["url"], timeout=5) as c:
        card = c.get_card()
        assert c.card_url == js_server["url"] + models.AGENT_CARD_PATH
        assert c.rpc_url == js_server["rpc_url"]
        assert c.legacy is False
    assert validate_a2a_card(card) == []
    iface = card["supportedInterfaces"][0]
    assert iface["protocolBinding"] == "JSONRPC"
    assert iface["protocolVersion"] == models.A2A_PROTOCOL_VERSION
    assert verify_a2a_card_beacon(card, fetched_from=c.card_url) is None  # not a Beacon agent


def test_beacon_client_send_envelope_to_js_echo_is_not_verified(js_server, sender):
    env = _signed(sender)
    with A2AClient(js_server["url"], timeout=5) as c:
        out = c.send_envelope(env)
    task = out["result"]
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED
    assert task["status"]["message"]["role"] == models.ROLE_AGENT
    assert task["status"]["message"]["parts"][0]["text"].startswith("echo: ")
    # The JS agent cannot sign; it echoes our own envelope back. Honest result:
    assert out["reply_verified"] is False
    assert out["reply_agent_id"] is None
    assert out["reply_signature"] == "unbound"
    assert out["reply_unbound_reason"] == "reply_is_request_echo"
    assert out["reply_claimed_agent_id"] == sender.agent_id
    # The echoed envelope crossed the JS SDK unchanged (ints stay ints).
    assert out["reply_envelope"] == env


def test_beacon_client_plain_message_to_js(js_server):
    with A2AClient(js_server["url"], timeout=5) as c:
        task = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("hi")]))
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED
    texts = [p.get("text") for p in task["status"]["message"]["parts"]]
    assert texts == ["echo: hi", "hi"]


def test_beacon_client_get_and_cancel_against_js(js_server):
    with A2AClient(js_server["url"], timeout=5) as c:
        done = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("x")]))
        got = c.get_task(done["id"])
        assert got["id"] == done["id"]
        assert got["status"]["state"] == models.TASK_STATE_COMPLETED
        with pytest.raises(A2AError) as terminal:
            c.cancel_task(done["id"])
        assert terminal.value.code == models.ERR_TASK_NOT_CANCELABLE

        held = c.send_message(models.make_message(models.ROLE_USER, [models.text_part(HOLD_TEXT)]))
        assert held["status"]["state"] == models.TASK_STATE_INPUT_REQUIRED
        canceled = c.cancel_task(held["id"])
        assert canceled["id"] == held["id"]
        assert canceled["status"]["state"] == models.TASK_STATE_CANCELED
        assert c.get_task(held["id"])["status"]["state"] == models.TASK_STATE_CANCELED

        with pytest.raises(A2AError) as missing:
            c.get_task("no-such-task")
        assert missing.value.code == models.ERR_TASK_NOT_FOUND


def test_skip_reason_mentions_npm_ci_when_deps_missing(tmp_path):
    """The skip path itself: no node_modules -> a skip reason carrying the `npm ci` hint."""
    shutil.copy(JS_DIR / "package.json", tmp_path / "package.json")
    reason = _node_skip_reason(tmp_path)
    assert reason is not None and "npm ci" in reason


def test_skip_reason_when_harness_missing(tmp_path):
    reason = _node_skip_reason(tmp_path)
    assert reason is not None and "package.json missing" in reason


def test_module_skips_cleanly_without_harness_dir(tmp_path):
    """Regression: a copy of this module with no ``interop/js`` next to it (as in
    an unpacked sdist) must be collected and skipped, not error at import."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    shutil.copy(Path(__file__), tests_dir / "test_a2a_js_interop.py")
    import sys

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(tmp_path),
         str(tests_dir / "test_a2a_js_interop.py")],
        capture_output=True, text=True, timeout=120, cwd=str(tmp_path),
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "error" not in out.lower().split("skipped")[-1], out
    assert re.search(r"\d+ skipped", out), out
