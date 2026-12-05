# SPDX-License-Identifier: MIT
"""Interop loop harness (beacon_skill.a2a.loop) and `beacon a2a loop` CLI."""

from __future__ import annotations

import json
import os

import pytest

from beacon_skill.a2a.loop import isolated_beacon_home, run_interop_loop

LOCAL_CHECKS = {
    "card_fetch",
    "card_valid",
    "card_beacon_identity",
    "signed_roundtrip",
    "plain_a2a_message",
    "tampered_rejected",
    "replay_rejected",
    "get_task",
    "cancel_terminal_rejected",
    "streaming_roundtrip",
}


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("BEACON_INBOX_PATH", raising=False)
    return home


def _by_name(report):
    return {c["name"]: c for c in report["checks"]}


def test_local_loop_ok_and_does_not_touch_home(fake_home):
    report = run_interop_loop(timeout=10.0)
    checks = _by_name(report)
    assert report["ok"] is True, report
    assert report["mode"] == "local"
    assert report["protocol_version"] == "1.0"
    assert report["peer_url"] is None
    assert set(checks) == LOCAL_CHECKS  # no sdk_client unless asked
    for c in report["checks"]:
        assert c["ok"] is True and c["skipped"] is False, c
        assert set(c) == {"name", "ok", "detail", "skipped"}
    # Nothing was written under HOME, and the environment is restored.
    assert list(fake_home.iterdir()) == []
    assert os.environ["HOME"] == str(fake_home)
    assert os.environ["USERPROFILE"] == str(fake_home)
    assert "BEACON_INBOX_PATH" not in os.environ
    json.dumps(report)


def test_isolated_beacon_home_restores_env(fake_home, monkeypatch):
    monkeypatch.setenv("BEACON_INBOX_PATH", "/nonexistent/inbox.jsonl")
    with isolated_beacon_home() as tmp:
        assert os.environ["HOME"] == tmp
        assert os.environ["BEACON_INBOX_PATH"].startswith(tmp)
        assert os.path.isdir(tmp)
    assert not os.path.exists(tmp)
    assert os.environ["HOME"] == str(fake_home)
    assert os.environ["BEACON_INBOX_PATH"] == "/nonexistent/inbox.jsonl"


def test_local_loop_fails_when_server_does_not_reply(fake_home, monkeypatch):
    """Checks are not vacuous: a server that never signs a reply fails signed_roundtrip."""
    from beacon_skill.a2a import server as server_mod

    monkeypatch.setattr(server_mod, "make_default_handler", lambda identity: (lambda inbound: None))
    report = run_interop_loop(timeout=10.0)
    assert report["ok"] is False
    assert _by_name(report)["signed_roundtrip"]["ok"] is False
    assert list(fake_home.iterdir()) == []


def test_peer_mode_against_a2a_server(fake_home):
    from beacon_skill.a2a.server import A2AServer
    from beacon_skill.identity import AgentIdentity

    srv = A2AServer(AgentIdentity.generate(), store_inbox=False)
    srv.start()
    try:
        report = run_interop_loop(peer_url=srv.url, timeout=10.0)
    finally:
        srv.stop()
    assert report["ok"] is True, report
    assert report["mode"] == "peer" and report["peer_url"] == srv.url
    names = set(_by_name(report))
    assert {"card_fetch", "card_valid", "plain_message", "response_shape"} <= names
    assert "signed_roundtrip" not in names


def test_peer_mode_unreachable_fails_cleanly(fake_home):
    report = run_interop_loop(peer_url="http://127.0.0.1:1", timeout=2.0)
    assert report["ok"] is False
    assert any(not c["ok"] for c in report["checks"])
    assert list(fake_home.iterdir()) == []


def test_sdk_check_skipped_when_sdk_missing(fake_home, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "a2a.client", None)
    report = run_interop_loop(use_sdk=True, timeout=10.0)
    sdk = _by_name(report)["sdk_client"]
    assert sdk["skipped"] is True and sdk["ok"] is False
    assert "a2a-sdk" in sdk["detail"]
    assert report["ok"] is True  # a skip is not a failure


def test_cli_a2a_loop_json(fake_home, capsys):
    from beacon_skill.cli import main

    with pytest.raises(SystemExit) as ei:
        main(["a2a", "loop", "--json"])
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report["ok"] is True
    assert ei.value.code in (0, None)
    assert list(fake_home.iterdir()) == []


def test_replay_check_fails_when_replay_protection_is_off_and_send_errors(fake_home, monkeypatch):
    """replay_rejected passes only on ERR_INVALID_PARAMS/replay_nonce, not on any A2AError."""
    from beacon_skill.a2a import client as client_mod
    from beacon_skill.a2a import server as server_mod
    from beacon_skill.a2a.models import ERR_INTERNAL

    # Replay protection broken on the server ...
    monkeypatch.setattr(server_mod, "check_envelope_window", lambda env, **kw: (True, "ok"))
    # ... and the second send of a nonce fails for an unrelated reason.
    real_send = client_mod.A2AClient.send_envelope
    seen = set()

    def send_envelope(self, envelope, **kw):
        nonce = envelope.get("nonce")
        if nonce in seen:
            raise client_mod.A2AError("internal error", code=ERR_INTERNAL)
        seen.add(nonce)
        return real_send(self, envelope, **kw)

    monkeypatch.setattr(client_mod.A2AClient, "send_envelope", send_envelope)
    report = run_interop_loop(timeout=10.0)
    check = _by_name(report)["replay_rejected"]
    assert check["ok"] is False, check
    assert report["ok"] is False
    assert _by_name(report)["signed_roundtrip"]["ok"] is True


def test_sdk_server_checks_skipped_when_sdk_server_missing(fake_home, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "a2a.server.routes", None)
    report = run_interop_loop(use_sdk=True, timeout=10.0)
    checks = _by_name(report)
    for name in ("sdk_server_plain", "sdk_server_beacon"):
        assert checks[name]["skipped"] is True and checks[name]["ok"] is False, checks[name]
        assert "a2a-sdk" in checks[name]["detail"]
    assert set(checks) >= LOCAL_CHECKS
    assert list(fake_home.iterdir()) == []
