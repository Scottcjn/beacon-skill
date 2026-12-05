"""A2A Agent Card generated from a Beacon identity.

The card is a spec-valid A2A 1.0 ``AgentCard`` (see ``docs/a2a/SPEC_NOTES.md`` §4).
It declares the Beacon envelope extension in ``capabilities.extensions`` and embeds
a signed Beacon agent card (``agent_card.generate_agent_card``) in the extension's
``params`` so a peer can bind the A2A endpoint to an Ed25519 Beacon identity.

Card generation never reads ``~/.beacon``: capabilities are always passed
explicitly to ``generate_agent_card``.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from .. import __version__ as _PACKAGE_VERSION
from ..agent_card import generate_agent_card, verify_agent_card
from .mapping import _int_floats
from .models import (
    A2A_PROTOCOL_VERSION,
    BEACON_ENVELOPE_MEDIA_TYPE,
    BEACON_EXTENSION_URI,
    PROTOCOL_BINDING_JSONRPC,
)

# Path of the JSON-RPC endpoint served by ``server.create_a2a_app``.
A2A_RPC_PATH = "/a2a"

# Same defaults ``generate_agent_card`` uses when no config exists.
DEFAULT_BEACON_KINDS = ("like", "want", "bounty", "ad", "hello", "link", "event")

DEFAULT_INPUT_MODES = ("text/plain", "application/json", BEACON_ENVELOPE_MEDIA_TYPE)
DEFAULT_OUTPUT_MODES = ("text/plain", "application/json", BEACON_ENVELOPE_MEDIA_TYPE)

# REQUIRED AgentCard fields (SPEC_NOTES §4).
REQUIRED_CARD_FIELDS = (
    "name",
    "description",
    "supportedInterfaces",
    "version",
    "capabilities",
    "defaultInputModes",
    "defaultOutputModes",
    "skills",
)
_REQUIRED_INTERFACE_FIELDS = ("url", "protocolBinding", "protocolVersion")
_REQUIRED_SKILL_FIELDS = ("id", "name", "description", "tags")
_KNOWN_BINDINGS = ("JSONRPC", "HTTP+JSON", "GRPC")


def rpc_url_for(url: str) -> str:
    """Return the JSON-RPC endpoint URL for an agent base URL.

    ``url`` may be the agent's base URL (``http://host:port``) or the RPC URL itself
    (already ending in ``/a2a``); both give ``http://host:port/a2a``.
    """
    base = url.rstrip("/")
    if base.endswith(A2A_RPC_PATH):
        return base
    return base + A2A_RPC_PATH


def _default_skills(kinds: List[str]) -> List[Dict[str, Any]]:
    skills: List[Dict[str, Any]] = []
    for kind in kinds:
        skills.append({
            "id": f"beacon-{kind}",
            "name": f"Beacon {kind}",
            "description": (
                f"Accepts a signed Beacon '{kind}' envelope (Ed25519) carried in an A2A "
                f"data part and answers with a signed Beacon reply envelope."
            ),
            "tags": ["beacon", kind],
            "inputModes": [BEACON_ENVELOPE_MEDIA_TYPE, "application/json"],
            "outputModes": [BEACON_ENVELOPE_MEDIA_TYPE, "application/json"],
        })
    skills.append({
        "id": "a2a-message",
        "name": "Plain A2A message",
        "description": (
            "Accepts a plain A2A message with no Beacon envelope. It is recorded as "
            "unverified and acknowledged with a signed Beacon reply."
        ),
        "tags": ["a2a", "message"],
        "examples": ["hello from an A2A agent"],
        "inputModes": ["text/plain", "application/json"],
        "outputModes": ["text/plain", BEACON_ENVELOPE_MEDIA_TYPE],
    })
    return skills


def generate_a2a_card(
    identity: Any,
    *,
    url: str,
    name: str = "",
    description: str = "",
    version: str = _PACKAGE_VERSION,
    skills: Optional[list] = None,
    values_mgr: Any = None,
    streaming: bool = False,
) -> Dict[str, Any]:
    """Build an A2A 1.0 AgentCard for a Beacon identity.

    ``url`` is the agent's public base URL (or its ``/a2a`` RPC URL); the card
    advertises ``rpc_url_for(url)`` as its JSONRPC interface.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url is required")
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"url must be an absolute http(s) URL, got {url!r}")

    rpc_url = rpc_url_for(url.strip())
    agent_id = identity.agent_id
    display_name = name or f"beacon-{agent_id}"
    kinds = list(DEFAULT_BEACON_KINDS)

    # Explicit capabilities: generate_agent_card must not fall back to load_config().
    beacon_card = generate_agent_card(
        identity,
        name=display_name,
        transports={"a2a": {"url": rpc_url, "protocol_version": A2A_PROTOCOL_VERSION}},
        capabilities={"kinds": kinds, "protocols": ["beacon", "a2a"]},
        values_mgr=values_mgr,
    )

    card: Dict[str, Any] = {
        "name": display_name,
        "description": description or (
            f"Beacon agent {agent_id}. Speaks A2A {A2A_PROTOCOL_VERSION} over JSON-RPC; "
            "signed Beacon envelopes ride in data parts and are verified end to end."
        ),
        "version": str(version),
        "supportedInterfaces": [{
            "url": rpc_url,
            "protocolBinding": PROTOCOL_BINDING_JSONRPC,
            "protocolVersion": A2A_PROTOCOL_VERSION,
        }],
        "capabilities": {
            "streaming": bool(streaming),
            "pushNotifications": False,
            "extensions": [{
                "uri": BEACON_EXTENSION_URI,
                "description": (
                    "Beacon envelope extension v1: a signed Beacon envelope travels in a "
                    f"data part ({BEACON_ENVELOPE_MEDIA_TYPE}) and is verified with Ed25519."
                ),
                "required": False,
                "params": {
                    "agent_id": agent_id,
                    "public_key_hex": identity.public_key_hex,
                    "beacon_card": beacon_card,
                },
            }],
        },
        "defaultInputModes": list(DEFAULT_INPUT_MODES),
        "defaultOutputModes": list(DEFAULT_OUTPUT_MODES),
        "skills": copy.deepcopy(skills) if skills is not None else _default_skills(kinds),
        # Legacy v0.3 fields; 1.0 parsers ignore them (SPEC_NOTES §4).
        "url": rpc_url,
        "preferredTransport": PROTOCOL_BINDING_JSONRPC,
        "protocolVersion": A2A_PROTOCOL_VERSION,
    }
    return card


def _beacon_extension(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    caps = card.get("capabilities")
    if not isinstance(caps, dict):
        return None
    exts = caps.get("extensions")
    if not isinstance(exts, list):
        return None
    for ext in exts:
        if isinstance(ext, dict) and ext.get("uri") == BEACON_EXTENSION_URI:
            return ext
    return None


def _card_rpc_urls(card: Dict[str, Any]) -> List[str]:
    urls: List[str] = []
    ifaces = card.get("supportedInterfaces")
    if isinstance(ifaces, list):
        for iface in ifaces:
            if isinstance(iface, dict) and isinstance(iface.get("url"), str):
                urls.append(iface["url"].rstrip("/"))
    if isinstance(card.get("url"), str):
        urls.append(card["url"].rstrip("/"))
    return urls


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _url_origin(url: Any) -> Optional[tuple]:
    """``(scheme, host, port)`` of an http(s) URL, or None if it is not one."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    return scheme, host, port if port is not None else _DEFAULT_PORTS[scheme]


def verify_a2a_card_beacon(
    card: Dict[str, Any], *, fetched_from: Optional[str] = None
) -> Optional[str]:
    """Return the Beacon agent_id bound to this A2A card, or None.

    ``fetched_from``: the URL the card was actually fetched from. When given,
    the signed A2A URL must have the same origin (scheme, host, port), so a
    verbatim copy of someone else's card served from another host does not
    verify as them. Callers that fetched the card over the network should
    always pass it.

    Checks that the embedded ``beacon_card`` verifies (``verify_agent_card``), that the
    extension's ``agent_id``/``public_key_hex`` match it, and that the signed Beacon
    card names an A2A URL equal to every URL the A2A card advertises (so a signed
    Beacon card copied onto someone else's endpoint does not verify).

    Tolerates the protobuf ``Value`` hop of the official SDK, which turns integers into
    floats: if verification fails as received, it is retried once with integral floats
    turned back into ints (still a full Ed25519 check).
    """
    if not isinstance(card, dict):
        return None
    ext = _beacon_extension(card)
    if ext is None:
        return None
    params = ext.get("params")
    if not isinstance(params, dict):
        return None
    beacon_card = params.get("beacon_card")
    if not isinstance(beacon_card, dict):
        return None

    verified: Optional[Dict[str, Any]] = None
    for candidate in (beacon_card, _int_floats(beacon_card)):
        try:
            if verify_agent_card(candidate):
                verified = candidate
                break
        except (ValueError, TypeError):
            continue
    if verified is None:
        return None

    agent_id = verified.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        return None
    if params.get("agent_id") not in (None, agent_id):
        return None
    if params.get("public_key_hex") not in (None, verified.get("public_key_hex")):
        return None

    # Endpoint binding: the signed Beacon card must name an A2A URL, and every
    # URL this A2A card advertises (supportedInterfaces and the legacy top-level
    # url) must be that URL. Otherwise a signed Beacon card copied onto another
    # endpoint, or one that names no A2A endpoint at all, would vouch for it.
    transports = verified.get("transports")
    a2a = transports.get("a2a") if isinstance(transports, dict) else None
    signed_url = a2a.get("url") if isinstance(a2a, dict) else None
    if not isinstance(signed_url, str) or not signed_url:
        return None
    advertised = _card_rpc_urls(card)
    if not advertised or any(u != signed_url.rstrip("/") for u in advertised):
        return None
    if fetched_from is not None:
        origin = _url_origin(fetched_from)
        if origin is None or origin != _url_origin(signed_url):
            return None
    return agent_id


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


# REQUIRED v0.3 AgentCard fields (a2a-sdk ``compat/v0_3/types.py`` AgentCard).
_V03_REQUIRED_CARD_FIELDS = (
    "name",
    "description",
    "url",
    "version",
    "capabilities",
    "defaultInputModes",
    "defaultOutputModes",
    "skills",
)


def _protocol_major(value: Any) -> Optional[int]:
    """Major number of a ``protocolVersion`` string (``"0.3.0"`` -> 0), else None."""
    if not isinstance(value, str):
        return None
    try:
        return int(value.strip().split(".", 1)[0])
    except ValueError:
        return None


def _is_v03_card(card: Dict[str, Any]) -> bool:
    """True for a v0.3-shaped card: no ``supportedInterfaces``, and a top-level
    ``url`` / ``preferredTransport`` / ``additionalInterfaces`` or a 0.x
    ``protocolVersion``. Like the a2a-sdk card resolver, ``supportedInterfaces``
    wins when present: such a card is judged by the 1.0 rules."""
    if "supportedInterfaces" in card:
        return False
    if any(k in card for k in ("url", "preferredTransport", "additionalInterfaces")):
        return True
    return _protocol_major(card.get("protocolVersion")) == 0


def _http_url_problem(url: Any, where: str) -> Optional[str]:
    if not isinstance(url, str) or not url:
        return f"{where} must be a non-empty string"
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        return f"{where} must be an absolute http(s) URL"
    return None


def _v03_interface_problems(card: Dict[str, Any]) -> List[str]:
    problems: List[str] = []
    if "url" in card:
        bad = _http_url_problem(card["url"], "'url'")
        if bad:
            problems.append(bad)
    if "preferredTransport" in card:
        transport = card["preferredTransport"]
        if not isinstance(transport, str) or not transport:
            problems.append("'preferredTransport' must be a non-empty string")
        elif transport not in _KNOWN_BINDINGS:
            problems.append(f"'preferredTransport' {transport!r} is not one of {_KNOWN_BINDINGS}")
    if "protocolVersion" in card:
        version = card["protocolVersion"]
        major = _protocol_major(version)
        if major is None:
            problems.append("'protocolVersion' must be a version string like \"0.3.0\"")
        elif major != 0:
            problems.append(
                f"'protocolVersion' {version!r} is not a v0.3 version, but the card has no "
                "'supportedInterfaces' (required in A2A 1.0)"
            )
    if "additionalInterfaces" in card:
        extra = card["additionalInterfaces"]
        if not isinstance(extra, list):
            problems.append("'additionalInterfaces' must be a list")
        else:
            for i, iface in enumerate(extra):
                where = f"additionalInterfaces[{i}]"
                if not isinstance(iface, dict):
                    problems.append(f"{where} must be an object")
                    continue
                bad = _http_url_problem(iface.get("url"), f"{where}.url")
                if bad:
                    problems.append(bad)
                transport = iface.get("transport")
                if not isinstance(transport, str) or not transport:
                    problems.append(f"{where}.transport must be a non-empty string")
                elif transport not in _KNOWN_BINDINGS:
                    problems.append(f"{where}.transport {transport!r} is not one of {_KNOWN_BINDINGS}")
    if "supportsAuthenticatedExtendedCard" in card and not isinstance(
        card["supportsAuthenticatedExtendedCard"], bool
    ):
        problems.append("'supportsAuthenticatedExtendedCard' must be a boolean")
    return problems


def validate_a2a_card(card: Dict[str, Any]) -> List[str]:
    """Return the problems with ``card`` as an A2A AgentCard (empty list = valid).

    Protocol-aware: a v0.3-shaped card (no ``supportedInterfaces``; a top-level
    ``url`` / ``preferredTransport`` / ``additionalInterfaces`` or a 0.x
    ``protocolVersion``, see ``_is_v03_card``) is checked against the v0.3
    required fields (``url`` instead of ``supportedInterfaces``). Every other
    card is checked against the 1.0 rules (SPEC_NOTES §4). Fields common to both
    versions (name, version, capabilities, modes, skills) get the same checks.
    """
    if not isinstance(card, dict):
        return ["card is not a JSON object"]
    legacy = _is_v03_card(card)
    problems: List[str] = []
    for field in (_V03_REQUIRED_CARD_FIELDS if legacy else REQUIRED_CARD_FIELDS):
        if field not in card:
            problems.append(f"missing required field {field!r}")

    for field in ("name", "description", "version"):
        if field in card and (not isinstance(card[field], str) or not card[field].strip()):
            problems.append(f"{field!r} must be a non-empty string")

    if legacy:
        problems.extend(_v03_interface_problems(card))
    elif "supportedInterfaces" in card:
        ifaces = card["supportedInterfaces"]
        if not isinstance(ifaces, list) or not ifaces:
            problems.append("'supportedInterfaces' must be a non-empty list")
        else:
            for i, iface in enumerate(ifaces):
                where = f"supportedInterfaces[{i}]"
                if not isinstance(iface, dict):
                    problems.append(f"{where} must be an object")
                    continue
                for field in _REQUIRED_INTERFACE_FIELDS:
                    if not isinstance(iface.get(field), str) or not iface.get(field):
                        problems.append(f"{where}.{field} must be a non-empty string")
                url = iface.get("url")
                if isinstance(url, str) and url:
                    p = urlsplit(url)
                    if p.scheme not in ("http", "https") or not p.netloc:
                        problems.append(f"{where}.url must be an absolute http(s) URL")
                binding = iface.get("protocolBinding")
                if isinstance(binding, str) and binding and binding not in _KNOWN_BINDINGS:
                    problems.append(f"{where}.protocolBinding {binding!r} is not one of {_KNOWN_BINDINGS}")

    if "capabilities" in card:
        caps = card["capabilities"]
        if not isinstance(caps, dict):
            problems.append("'capabilities' must be an object")
        else:
            flags = ("streaming", "pushNotifications", "extendedAgentCard")
            if legacy:
                flags += ("stateTransitionHistory",)
            for flag in flags:
                if flag in caps and not isinstance(caps[flag], bool):
                    problems.append(f"capabilities.{flag} must be a boolean")
            if "extensions" in caps:
                exts = caps["extensions"]
                if not isinstance(exts, list):
                    problems.append("capabilities.extensions must be a list")
                else:
                    for i, ext in enumerate(exts):
                        where = f"capabilities.extensions[{i}]"
                        if not isinstance(ext, dict):
                            problems.append(f"{where} must be an object")
                            continue
                        if not isinstance(ext.get("uri"), str) or not ext.get("uri"):
                            problems.append(f"{where}.uri must be a non-empty string")
                        if "required" in ext and not isinstance(ext["required"], bool):
                            problems.append(f"{where}.required must be a boolean")
                        if "params" in ext and not isinstance(ext["params"], dict):
                            problems.append(f"{where}.params must be an object")

    for field in ("defaultInputModes", "defaultOutputModes"):
        if field in card and not _is_str_list(card[field]):
            problems.append(f"{field!r} must be a list of strings")

    if "skills" in card:
        skills = card["skills"]
        if not isinstance(skills, list):
            problems.append("'skills' must be a list")
        else:
            seen = set()
            for i, skill in enumerate(skills):
                where = f"skills[{i}]"
                if not isinstance(skill, dict):
                    problems.append(f"{where} must be an object")
                    continue
                for field in _REQUIRED_SKILL_FIELDS:
                    if field not in skill:
                        problems.append(f"{where} missing required field {field!r}")
                for field in ("id", "name", "description"):
                    if field in skill and (not isinstance(skill[field], str) or not skill[field]):
                        problems.append(f"{where}.{field} must be a non-empty string")
                if "tags" in skill and not _is_str_list(skill["tags"]):
                    problems.append(f"{where}.tags must be a list of strings")
                for field in ("examples", "inputModes", "outputModes"):
                    if field in skill and not _is_str_list(skill[field]):
                        problems.append(f"{where}.{field} must be a list of strings")
                sid = skill.get("id")
                if isinstance(sid, str):
                    if sid in seen:
                        problems.append(f"{where}.id {sid!r} is duplicated")
                    seen.add(sid)
    return problems


__all__ = [
    "A2A_RPC_PATH",
    "DEFAULT_BEACON_KINDS",
    "REQUIRED_CARD_FIELDS",
    "generate_a2a_card",
    "rpc_url_for",
    "validate_a2a_card",
    "verify_a2a_card_beacon",
]
