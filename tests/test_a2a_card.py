# SPDX-License-Identifier: MIT
"""A2A Agent Card generation / verification (beacon_skill.a2a.card)."""

from __future__ import annotations

import copy
import json

import pytest

from beacon_skill import config as beacon_config
from beacon_skill.a2a import models
from beacon_skill.a2a.card import (
    REQUIRED_CARD_FIELDS,
    generate_a2a_card,
    rpc_url_for,
    validate_a2a_card,
    verify_a2a_card_beacon,
)
from beacon_skill.agent_card import generate_agent_card
from beacon_skill.identity import AgentIdentity

BASE = "http://127.0.0.1:8765"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("BEACON_INBOX_PATH", raising=False)
    return tmp_path


@pytest.fixture
def ident():
    return AgentIdentity.generate()


@pytest.fixture
def card(ident):
    return generate_a2a_card(ident, url=BASE, name="tester")


def _ext(card):
    for ext in card["capabilities"]["extensions"]:
        if ext["uri"] == models.BEACON_EXTENSION_URI:
            return ext
    raise AssertionError("no beacon extension")


def test_spec_required_fields_present_and_valid(card):
    assert set(REQUIRED_CARD_FIELDS) == {
        "name",
        "description",
        "supportedInterfaces",
        "version",
        "capabilities",
        "defaultInputModes",
        "defaultOutputModes",
        "skills",
    }
    for field in REQUIRED_CARD_FIELDS:
        assert field in card
    assert validate_a2a_card(card) == []
    assert card["name"] == "tester"
    iface = card["supportedInterfaces"][0]
    assert iface == {"url": BASE + "/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    # Legacy v0.3 fields for older parsers.
    assert card["url"] == BASE + "/a2a"
    assert card["preferredTransport"] == "JSONRPC"
    caps = card["capabilities"]
    assert caps["streaming"] is False and caps["pushNotifications"] is False
    for skill in card["skills"]:
        for f in ("id", "name", "description", "tags"):
            assert f in skill
    ids = {s["id"] for s in card["skills"]}
    assert "beacon-hello" in ids and "a2a-message" in ids
    json.dumps(card)  # JSON-serializable


def test_extension_params(card, ident):
    ext = _ext(card)
    assert ext["required"] is False
    params = ext["params"]
    assert params["agent_id"] == ident.agent_id
    assert params["public_key_hex"] == ident.public_key_hex
    assert params["beacon_card"]["agent_id"] == ident.agent_id


def test_rpc_url_for():
    assert rpc_url_for("http://h:1") == "http://h:1/a2a"
    assert rpc_url_for("http://h:1/") == "http://h:1/a2a"
    assert rpc_url_for("http://h:1/a2a/") == "http://h:1/a2a"


@pytest.mark.parametrize("bad", ["", "   ", "ftp://x", "not a url", "/a2a"])
def test_generate_rejects_bad_url(ident, bad):
    with pytest.raises(ValueError):
        generate_a2a_card(ident, url=bad)


def test_generate_does_not_read_config_or_write_home(ident, monkeypatch, _isolated_home):
    def boom(*a, **k):
        raise AssertionError("load_config must not be called")

    monkeypatch.setattr(beacon_config, "load_config", boom)
    card = generate_a2a_card(ident, url=BASE)
    assert validate_a2a_card(card) == []
    assert list(_isolated_home.iterdir()) == []


def test_custom_skills_and_streaming(ident):
    skills = [{"id": "x", "name": "X", "description": "d", "tags": ["t"]}]
    card = generate_a2a_card(ident, url=BASE, skills=skills, streaming=True)
    assert card["skills"] == skills and card["skills"] is not skills
    assert card["capabilities"]["streaming"] is True


def test_embedded_beacon_card_verifies(card, ident):
    assert verify_a2a_card_beacon(card) == ident.agent_id
    assert verify_a2a_card_beacon(json.loads(json.dumps(card))) == ident.agent_id


def test_tampered_beacon_card_returns_none(card):
    bad = copy.deepcopy(card)
    _ext(bad)["params"]["beacon_card"]["name"] = "evil"
    assert verify_a2a_card_beacon(bad) is None


def test_mismatched_params_return_none(card):
    other = AgentIdentity.generate()
    bad = copy.deepcopy(card)
    _ext(bad)["params"]["agent_id"] = other.agent_id
    assert verify_a2a_card_beacon(bad) is None
    bad2 = copy.deepcopy(card)
    _ext(bad2)["params"]["public_key_hex"] = other.public_key_hex
    assert verify_a2a_card_beacon(bad2) is None


def test_copied_beacon_card_on_other_endpoint_returns_none(card):
    moved = copy.deepcopy(card)
    moved["supportedInterfaces"][0]["url"] = "http://evil.example/a2a"
    moved["url"] = "http://evil.example/a2a"
    assert verify_a2a_card_beacon(moved) is None


def test_interface_moved_but_legacy_url_kept_returns_none(card):
    """A client prefers supportedInterfaces; keeping only the legacy url honest is not enough."""
    moved = copy.deepcopy(card)
    moved["supportedInterfaces"][0]["url"] = "http://evil.example/a2a"
    assert verify_a2a_card_beacon(moved) is None
    extra = copy.deepcopy(card)
    extra["supportedInterfaces"].insert(
        0, {"url": "http://evil.example/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    )
    assert verify_a2a_card_beacon(extra) is None


def test_beacon_card_without_a2a_binding_returns_none(card, ident):
    """A signed Beacon card that names no A2A endpoint cannot vouch for this one."""
    unbound = generate_agent_card(
        ident, name="x", transports={}, capabilities={"kinds": ["hello"], "protocols": ["beacon"]}
    )
    bad = copy.deepcopy(card)
    _ext(bad)["params"]["beacon_card"] = unbound
    assert verify_a2a_card_beacon(bad) is None


@pytest.mark.parametrize("bad", [None, [], "card", {}, {"capabilities": {}}])
def test_verify_rejects_non_cards(bad):
    assert verify_a2a_card_beacon(bad) is None


def test_no_extension_returns_none(card):
    bad = copy.deepcopy(card)
    bad["capabilities"]["extensions"] = []
    assert verify_a2a_card_beacon(bad) is None


def test_validate_flags_problems(card):
    assert validate_a2a_card([]) == ["card is not a JSON object"]
    missing = copy.deepcopy(card)
    del missing["skills"]
    assert any("skills" in p for p in validate_a2a_card(missing))
    bad_iface = copy.deepcopy(card)
    bad_iface["supportedInterfaces"] = [{"url": "ftp://x/a2a", "protocolBinding": "JSONRPC"}]
    problems = validate_a2a_card(bad_iface)
    assert any("protocolVersion" in p for p in problems)
    assert any("http(s)" in p for p in problems)
    bad_caps = copy.deepcopy(card)
    bad_caps["capabilities"]["streaming"] = "yes"
    assert any("streaming" in p for p in validate_a2a_card(bad_caps))


# ── Red-team: a verbatim copy served from another origin does not verify ──


def test_fetched_from_same_origin_verifies(card, ident):
    assert verify_a2a_card_beacon(card, fetched_from=BASE + "/.well-known/agent-card.json") == ident.agent_id
    # Default ports are normalized; host case is ignored.
    assert verify_a2a_card_beacon(card, fetched_from="HTTP://127.0.0.1:8765/x") == ident.agent_id


@pytest.mark.parametrize(
    "fetched_from",
    [
        "https://evil.example/.well-known/agent-card.json",
        "http://127.0.0.1:8766/.well-known/agent-card.json",  # other port
        "https://127.0.0.1:8765/.well-known/agent-card.json",  # other scheme
        "not a url",
        "",
    ],
)
def test_copied_card_served_from_other_origin_returns_none(card, fetched_from):
    assert verify_a2a_card_beacon(card) is not None  # the card itself is genuine
    assert verify_a2a_card_beacon(card, fetched_from=fetched_from) is None
