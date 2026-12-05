"""A2A transport: send Beacon envelopes to any A2A (Agent2Agent) agent.

Thin shim over :class:`beacon_skill.a2a.client.A2AClient`. The envelope rides
inside an A2A Message as a ``beacon_envelope`` data part; the agent's signed
reply envelope (if any) is verified with ``codec.verify_envelope``.

    t = A2ATransport("https://agent.example.com")
    out = t.send(signed_envelope)
    out["reply_verified"]  # True only if the reply signature verified
"""

from typing import Any, Dict

from ..a2a.client import A2AClient, A2AError


class A2ATransport:
    """Beacon transport over A2A JSON-RPC.

    ``client_kwargs`` are passed to :class:`A2AClient` (``timeout``,
    ``verify_ssl``, ``max_response_bytes``, ``allow_cross_origin``,
    ``session``). Errors surface as :class:`A2AError`.
    """

    Error = A2AError

    def __init__(self, base_url: str, **client_kwargs: Any):
        self.client = A2AClient(base_url, **client_kwargs)

    @property
    def base_url(self) -> str:
        return self.client.base_url

    def send(self, envelope: Dict[str, Any]) -> Dict[str, Any]:
        """Send ``envelope``; returns the ``A2AClient.send_envelope`` dict."""
        return self.client.send_envelope(envelope)

    def card(self) -> Dict[str, Any]:
        """Return the peer's A2A Agent Card."""
        return self.client.get_card()

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "A2ATransport":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


__all__ = ["A2ATransport", "A2AError"]
