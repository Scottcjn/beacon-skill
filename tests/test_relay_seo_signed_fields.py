"""SEO updates sign exactly the fields they carry (signature format 2).

Format 1 always signed both fields, so a client updating one field signed ""
for the other. "Field omitted" (keep the stored value) and "field sent empty"
(clear it) then had the same signature, and a signed description-only update
could be re-sent with `"seo_url": ""` added to clear the URL.
"""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from atlas import beacon_chat
from beacon_skill.transports.relay import RelayClient

try:
    from nacl.signing import SigningKey
    HAS_NACL = True
except Exception:  # pragma: no cover
    HAS_NACL = False

TOKEN = "relay_valid_token"
STORED_URL = "https://stored.example/"


@unittest.skipUnless(HAS_NACL, "pynacl not installed")
class TestRelaySeoSignedFields(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = beacon_chat.DB_PATH
        self._env = mock.patch.dict(os.environ, {"RC_ADMIN_KEY": "test-admin-key"})
        self._env.start()
        os.environ.pop("RELAY_SEO_ALLOW_LEGACY_SIG", None)
        beacon_chat.DB_PATH = f"{self._tmp.name}/atlas.db"
        beacon_chat.ATLAS_RATE_LIMITER._entries.clear()
        beacon_chat.ATLAS_RATE_LIMITER._last_cleanup = 0.0
        beacon_chat.init_db()
        beacon_chat.app.config["TESTING"] = True
        self.client = beacon_chat.app.test_client()

        self.key = SigningKey.generate()
        pubkey_hex = self.key.verify_key.encode().hex()
        self.agent_id = beacon_chat.agent_id_from_pubkey_hex(pubkey_hex)
        now = time.time()
        with beacon_chat.app.app_context():
            db = beacon_chat.get_db()
            db.execute(
                """
                INSERT INTO relay_agents (
                    agent_id, pubkey_hex, model_id, provider, capabilities, webhook_url,
                    relay_token, token_expires, name, status, beat_count, registered_at,
                    last_heartbeat, metadata, origin_ip, seo_url, seo_description
                ) VALUES (?, ?, 'm', 'beacon', '[]', '', ?, ?, 'SEO Agent', 'active', 1, ?, ?,
                          '{}', '127.0.0.1', ?, 'Stored description')
                """,
                (self.agent_id, pubkey_hex, TOKEN, now + 3600, now, now, STORED_URL),
            )
            db.commit()

    def tearDown(self) -> None:
        beacon_chat.DB_PATH = self._orig_db_path
        self._env.stop()
        self._tmp.cleanup()

    # -- helpers -----------------------------------------------------------
    def _client_body(self, **fields):
        """The exact request body RelayClient.heartbeat_seo sends."""
        identity = mock.Mock()
        identity.agent_id = self.agent_id
        identity.sign_hex = lambda data: self.key.sign(data).signature.hex()
        sent = {}

        def fake_post(url, json=None, headers=None, timeout=None):
            sent["body"] = json
            return mock.Mock(json=lambda: {})

        with mock.patch("beacon_skill.transports.relay.requests.post", fake_post):
            RelayClient("https://relay.test").heartbeat_seo(identity, TOKEN, **fields)
        return sent["body"]

    def _legacy_body(self, **fields):
        """What a pre-format-2 client sends: "" signed for an omitted field."""
        body = {"agent_id": self.agent_id, "status": "alive", "ts": int(time.time()),
                "nonce": f"seo-{time.time_ns()}", **fields}
        body["signature"] = self.key.sign(beacon_chat.build_relay_seo_signature_payload(
            self.agent_id, fields.get("seo_url", ""), fields.get("seo_description", ""),
            body["ts"], body["nonce"],
        )).signature.hex()
        return body

    def _post(self, body):
        return self.client.post("/relay/heartbeat/seo", json=body,
                                headers={"Authorization": f"Bearer {TOKEN}"})

    def _stored(self):
        with beacon_chat.app.app_context():
            row = beacon_chat.get_db().execute(
                "SELECT seo_url, seo_description FROM relay_agents WHERE agent_id = ?",
                (self.agent_id,),
            ).fetchone()
        return row["seo_url"], row["seo_description"]

    # -- format 2 ----------------------------------------------------------
    def test_client_signs_only_the_fields_it_sends(self) -> None:
        body = self._client_body(seo_description="New description")
        self.assertNotIn("seo_url", body)
        signed = json.loads(RelayClient.build_seo_signature_payload_v2(
            self.agent_id, {"seo_description": "New description"}, body["ts"], body["nonce"]))
        self.assertEqual(signed["v"], 2)
        self.assertNotIn("seo_url", signed)

    def test_partial_update_from_the_client_is_accepted(self) -> None:
        resp = self._post(self._client_body(seo_description="New description"))
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._stored(), (STORED_URL, "New description"))

    def test_signed_description_update_cannot_be_resent_to_clear_the_url(self) -> None:
        body = self._client_body(seo_description="New description")
        tampered = {**body, "seo_url": ""}

        resp = self._post(tampered)

        self.assertEqual(resp.status_code, 403, resp.get_json())
        self.assertEqual(self._stored(), (STORED_URL, "Stored description"))

    def test_signed_clear_cannot_be_resent_as_keep(self) -> None:
        body = self._client_body(seo_url="", seo_description="New description")
        tampered = {k: v for k, v in body.items() if k != "seo_url"}

        resp = self._post(tampered)

        self.assertEqual(resp.status_code, 403, resp.get_json())
        self.assertEqual(self._stored(), (STORED_URL, "Stored description"))

    def test_explicit_clear_from_the_client_still_works(self) -> None:
        resp = self._post(self._client_body(seo_url=""))
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._stored(), ("", "Stored description"))

    def test_both_fields_from_the_client_are_accepted(self) -> None:
        resp = self._post(self._client_body(seo_url="https://new.example/", seo_description="Both"))
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._stored(), ("https://new.example/", "Both"))

    # -- format 1 during the transition ------------------------------------
    def test_older_clients_are_still_accepted_by_default(self) -> None:
        resp = self._post(self._legacy_body(seo_description="From an old client"))
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._stored(), (STORED_URL, "From an old client"))

    def test_older_format_can_be_switched_off(self) -> None:
        with mock.patch.dict(os.environ, {"RELAY_SEO_ALLOW_LEGACY_SIG": "0"}):
            old = self._post(self._legacy_body(seo_description="From an old client"))
            new = self._post(self._client_body(seo_description="From a new client"))
        self.assertEqual(old.status_code, 403, old.get_json())
        self.assertEqual(new.status_code, 200, new.get_json())
        self.assertEqual(self._stored(), (STORED_URL, "From a new client"))


if __name__ == "__main__":
    unittest.main()
