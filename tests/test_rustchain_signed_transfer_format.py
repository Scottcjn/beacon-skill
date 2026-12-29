"""sign_transfer must produce a signature the RustChain node will verify.

The node rebuilds the signed bytes from the request body at
POST /wallet/transfer/signed. `_node_message` below mirrors that code
(node `_wallet_transfer_signed_messages`, legacy form used when fee is 0):
sorted-key compact JSON, nonce as a string, chain_id included when sent.
"""

import json

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from beacon_skill.transports.rustchain import (
    DEFAULT_CHAIN_ID,
    RustChainClient,
    RustChainError,
    RustChainKeypair,
)

TO = "RTC" + "b" * 40


def _node_message(body: dict) -> bytes:
    tx = {
        "from": str(body["from_address"]).strip(),
        "to": str(body["to_address"]).strip(),
        "amount": float(body["amount_rtc"]),
        "memo": str(body.get("memo", "")),
        "nonce": str(int(str(body["nonce"]))),
    }
    chain_id = str(body.get("chain_id", "")).strip()
    if chain_id:
        tx["chain_id"] = chain_id
    return json.dumps(tx, sort_keys=True, separators=(",", ":")).encode()


def _verifies(body: dict) -> bool:
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(body["public_key"]))
    try:
        key.verify(bytes.fromhex(body["signature"]), _node_message(body))
        return True
    except InvalidSignature:
        return False


def _sign(client=None, **kwargs):
    client = client or RustChainClient(base_url="https://example.invalid")
    kp = RustChainKeypair.generate()
    args = dict(private_key_hex=kp.private_key_hex, to_address=TO, amount_rtc=1.5,
                memo="hello", nonce=1733420000000)
    args.update(kwargs)
    return client.sign_transfer(**args)


def test_signature_verifies_against_the_node_message(monkeypatch):
    monkeypatch.delenv("RUSTCHAIN_CHAIN_ID", raising=False)
    body = _sign()

    assert body["chain_id"] == DEFAULT_CHAIN_ID == "rustchain-mainnet-v2"
    assert body["nonce"] == 1733420000000  # sent as an integer, signed as a string
    assert _verifies(json.loads(json.dumps(body)))


def test_signature_is_bound_to_the_chain_id(monkeypatch):
    monkeypatch.delenv("RUSTCHAIN_CHAIN_ID", raising=False)
    body = _sign()

    assert not _verifies({**body, "chain_id": "rustchain-testnet-v2"})
    without = {k: v for k, v in body.items() if k != "chain_id"}
    assert not _verifies(without)


@pytest.mark.parametrize("source", ["argument", "client", "env"])
def test_chain_id_can_be_set_three_ways(monkeypatch, source):
    monkeypatch.delenv("RUSTCHAIN_CHAIN_ID", raising=False)
    testnet = "rustchain-testnet-v2"
    if source == "argument":
        body = _sign(chain_id=testnet)
    elif source == "client":
        body = _sign(RustChainClient(base_url="https://example.invalid", chain_id=testnet))
    else:
        monkeypatch.setenv("RUSTCHAIN_CHAIN_ID", testnet)
        body = _sign()

    assert body["chain_id"] == testnet
    assert _verifies(body)


def test_malformed_chain_id_is_refused():
    with pytest.raises(RustChainError):
        RustChainClient(base_url="https://example.invalid", chain_id="main net!")
    with pytest.raises(RustChainError):
        _sign(chain_id="x" * 65)


@pytest.mark.parametrize("bad", [1.9, 1.0, "7", 0, -5, True])
def test_nonce_must_be_a_positive_integer(bad):
    with pytest.raises(RustChainError):
        _sign(nonce=bad)
