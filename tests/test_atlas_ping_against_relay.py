"""Run the packaged ``atlas_ping`` client against the real relay handler.

The client and the relay live in the same repository but were only ever
tested apart, which let the client fall behind: the relay started to require
``nonce`` and ``ts`` on /relay/ping and the client kept sending neither.
"""

import importlib
import tempfile

import pytest

from atlas import beacon_chat
from beacon_skill import AgentIdentity

pytest.importorskip("nacl")

# ``beacon_skill.atlas_ping`` is also the name of the function the package
# exports, so fetch the module itself by its full name.
atlas_ping_module = importlib.import_module("beacon_skill.atlas_ping")

BASE = "http://relay.test"


class _Reply:
    def __init__(self, response):
        self.status_code = response.status_code
        self.ok = 200 <= response.status_code < 300
        self.text = response.get_data(as_text=True)
        self._response = response

    def json(self):
        return self._response.get_json()


@pytest.fixture()
def relay(monkeypatch):
    """A relay on an empty database, reached through ``requests.post``."""
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(beacon_chat, "DB_PATH", f"{tmp}/atlas.db")
        beacon_chat.ATLAS_RATE_LIMITER._entries.clear()
        beacon_chat.init_db()
        beacon_chat.app.config["TESTING"] = True
        monkeypatch.setitem(beacon_chat.app.config, "RATE_LIMIT_WRITE_PER_MIN", 1000)
        client = beacon_chat.app.test_client()
        sent = []

        def post(url, json=None, timeout=None, **_):
            assert url.startswith(BASE)
            sent.append(dict(json))
            return _Reply(client.post(url[len(BASE):], json=json))

        monkeypatch.setattr(atlas_ping_module.requests, "post", post)
        monkeypatch.setattr(atlas_ping_module, "_relay_token", None)
        yield sent


def _ping(identity):
    return atlas_ping_module.atlas_ping(
        identity.agent_id, "ping-client-test", atlas_url=BASE, identity=identity
    )


def test_first_ping_registers_a_new_agent(relay):
    identity = AgentIdentity.generate()

    result = _ping(identity)

    assert result.get("ok") is True, result
    assert result["agent_id"] == identity.agent_id
    assert result.get("relay_token")


def test_later_pings_are_accepted_as_heartbeats(relay):
    identity = AgentIdentity.generate()

    first = _ping(identity)
    second = _ping(identity)
    third = _ping(identity)

    assert first.get("ok") and second.get("ok") and third.get("ok"), (first, second, third)
    assert third["beat_count"] > first["beat_count"]
    assert "relay_token" in relay[1] and "signature" not in relay[1]


def test_every_ping_carries_a_fresh_nonce_and_a_timestamp(relay):
    identity = AgentIdentity.generate()

    for _ in range(3):
        _ping(identity)

    nonces = [body["nonce"] for body in relay]
    assert len(set(nonces)) == 3 and all(nonces)
    assert all(isinstance(body["ts"], int) for body in relay)


def test_relay_refuses_a_ping_without_a_nonce(relay):
    """Guards the server side of the contract this client depends on."""
    response = beacon_chat.app.test_client().post(
        "/relay/ping", json={"agent_id": "bcn_0123456789ab", "name": "no-nonce"}
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "nonce required"
