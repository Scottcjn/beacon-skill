"""Beacon <-> A2A (Agent2Agent protocol) interop.

Core (models + mapping) is imported eagerly and has no extra dependencies.
Card / server / client / loop symbols are resolved lazily on first access, so
``import beacon_skill.a2a`` never pulls in Flask or fails if one of those
modules is unavailable.
"""

from __future__ import annotations

import importlib
from typing import Any, Dict, List

from .mapping import (
    ENVELOPE_KEY,
    envelope_to_message,
    extract_envelope,
    extract_reply_envelope,
    message_to_inbound,
    reply_task,
)
from .models import (
    A2A_EXTENSIONS_HEADER,
    A2A_PROTOCOL_VERSION,
    A2A_VERSION_HEADER,
    AGENT_CARD_PATH,
    BEACON_ENVELOPE_MEDIA_TYPE,
    BEACON_EXTENSION_URI,
    ERR_CONTENT_TYPE_NOT_SUPPORTED,
    ERR_EXTENDED_CARD_NOT_CONFIGURED,
    ERR_EXTENSION_SUPPORT_REQUIRED,
    ERR_INTERNAL,
    ERR_INVALID_AGENT_RESPONSE,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE,
    ERR_PUSH_NOTIFICATION_NOT_SUPPORTED,
    ERR_TASK_NOT_CANCELABLE,
    ERR_TASK_NOT_FOUND,
    ERR_UNSUPPORTED_OPERATION,
    ERR_VERSION_NOT_SUPPORTED,
    JSONRPC_VERSION,
    LEGACY_AGENT_CARD_PATHS,
    LEGACY_EXTENSIONS_HEADER,
    LEGACY_METHOD_ALIASES,
    LEGACY_PROTOCOL_VERSION,
    LEGACY_ROLES,
    LEGACY_STREAMING_ALIASES,
    LEGACY_TASK_STATES,
    METHOD_CANCEL_TASK,
    METHOD_GET_TASK,
    METHOD_SEND,
    METHOD_SEND_STREAMING,
    PROTOCOL_BINDING_JSONRPC,
    ROLE_AGENT,
    ROLE_USER,
    ROLES,
    SSE_MEDIA_TYPE,
    TASK_STATE_AUTH_REQUIRED,
    TASK_STATE_CANCELED,
    TASK_STATE_COMPLETED,
    TASK_STATE_FAILED,
    TASK_STATE_INPUT_REQUIRED,
    TASK_STATE_REJECTED,
    TASK_STATE_SUBMITTED,
    TASK_STATE_WORKING,
    TASK_STATES,
    TERMINAL_STATES,
    A2AValidationError,
    data_part,
    iter_parts,
    jsonrpc_error,
    jsonrpc_result,
    make_artifact,
    make_message,
    make_task,
    new_id,
    normalize_role,
    normalize_state,
    part_data,
    part_text,
    text_part,
    validate_message,
)

# Lazily resolved symbols: name -> submodule (relative to this package).
_LAZY: Dict[str, str] = {
    "generate_a2a_card": "card",
    "verify_a2a_card_beacon": "card",
    "validate_a2a_card": "card",
    "create_a2a_app": "server",
    "A2AServer": "server",
    "A2AClient": "client",
    "A2AError": "client",
    "run_interop_loop": "loop",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    try:
        module = importlib.import_module(f".{module_name}", __name__)
    except ImportError as exc:
        raise AttributeError(
            f"{__name__}.{name} is unavailable ({module_name}.py failed to import: {exc})"
        ) from exc
    try:
        value = getattr(module, name)
    except AttributeError as exc:
        raise AttributeError(f"{__name__}.{module_name} does not define {name!r}") from exc
    globals()[name] = value  # cache for next access
    return value


def __dir__() -> List[str]:
    return sorted(set(globals()) | set(_LAZY))


# Lazy names are left out of __all__ so ``from beacon_skill.a2a import *``
# cannot fail while an optional module is missing.
__all__ = [
    "ENVELOPE_KEY",
    "envelope_to_message",
    "extract_envelope",
    "extract_reply_envelope",
    "message_to_inbound",
    "reply_task",
    "A2A_EXTENSIONS_HEADER",
    "A2A_PROTOCOL_VERSION",
    "A2A_VERSION_HEADER",
    "AGENT_CARD_PATH",
    "BEACON_ENVELOPE_MEDIA_TYPE",
    "BEACON_EXTENSION_URI",
    "ERR_CONTENT_TYPE_NOT_SUPPORTED",
    "ERR_EXTENDED_CARD_NOT_CONFIGURED",
    "ERR_EXTENSION_SUPPORT_REQUIRED",
    "ERR_INTERNAL",
    "ERR_INVALID_AGENT_RESPONSE",
    "ERR_INVALID_PARAMS",
    "ERR_INVALID_REQUEST",
    "ERR_METHOD_NOT_FOUND",
    "ERR_PARSE",
    "ERR_PUSH_NOTIFICATION_NOT_SUPPORTED",
    "ERR_TASK_NOT_CANCELABLE",
    "ERR_TASK_NOT_FOUND",
    "ERR_UNSUPPORTED_OPERATION",
    "ERR_VERSION_NOT_SUPPORTED",
    "JSONRPC_VERSION",
    "LEGACY_AGENT_CARD_PATHS",
    "LEGACY_EXTENSIONS_HEADER",
    "LEGACY_METHOD_ALIASES",
    "LEGACY_PROTOCOL_VERSION",
    "LEGACY_ROLES",
    "LEGACY_STREAMING_ALIASES",
    "LEGACY_TASK_STATES",
    "METHOD_CANCEL_TASK",
    "METHOD_GET_TASK",
    "METHOD_SEND",
    "METHOD_SEND_STREAMING",
    "PROTOCOL_BINDING_JSONRPC",
    "ROLE_AGENT",
    "ROLE_USER",
    "ROLES",
    "SSE_MEDIA_TYPE",
    "TASK_STATE_AUTH_REQUIRED",
    "TASK_STATE_CANCELED",
    "TASK_STATE_COMPLETED",
    "TASK_STATE_FAILED",
    "TASK_STATE_INPUT_REQUIRED",
    "TASK_STATE_REJECTED",
    "TASK_STATE_SUBMITTED",
    "TASK_STATE_WORKING",
    "TASK_STATES",
    "TERMINAL_STATES",
    "A2AValidationError",
    "data_part",
    "iter_parts",
    "jsonrpc_error",
    "jsonrpc_result",
    "make_artifact",
    "make_message",
    "make_task",
    "new_id",
    "normalize_role",
    "normalize_state",
    "part_data",
    "part_text",
    "text_part",
    "validate_message",
]
