"""FastAPI production-grade Webhook transport for Beacon."""

from typing import Any, Dict, List, Optional
from fastapi import FastAPI, Request, HTTPException
from pydantic import BaseModel
import uvicorn

from ..identity import AgentIdentity
from .webhook_inbox import (
    MAX_BODY_SIZE,
    InboxRequestError,
    parse_envelopes,
    store_envelopes,
)


class BeaconEnvelope(BaseModel):
    """Pydantic model for individual Beacon envelopes."""
    kind: str
    agent_id: Optional[str] = None
    nonce: Optional[str] = None
    ts: Optional[int] = None
    sig: Optional[str] = None
    pubkey: Optional[str] = None
    text: Optional[str] = None

class WebhookResponse(BaseModel):
    ok: bool
    received: int
    results: List[Dict[str, Any]]
    error: Optional[str] = None

class FastAPIWebhookServer:
    """Production-grade Webhook server using FastAPI and Uvicorn."""
    
    def __init__(
        self,
        port: int = 8402,
        host: str = "0.0.0.0",
        identity: Optional[AgentIdentity] = None,
        agent_card: Optional[Dict[str, Any]] = None,
    ):
        self.port = port
        self.host = host
        self.identity = identity
        self.agent_card = agent_card
        self.app = FastAPI(title="Beacon Webhook Server")
        self._setup_routes()

    def _setup_routes(self):
        @self.app.get("/beacon/health")
        async def health():
            data = {"ok": True, "beacon_version": "1.0.0", "engine": "FastAPI"}
            if self.identity:
                data["agent_id"] = self.identity.agent_id
            return data

        @self.app.get("/.well-known/beacon.json")
        async def well_known():
            if self.agent_card:
                return self.agent_card
            raise HTTPException(status_code=404, detail="No agent card configured")

        @self.app.post("/beacon/inbox", response_model=WebhookResponse)
        async def inbox(request: Request):
            # 1. Validate size before/after reading body and parse payload
            raw_len = request.headers.get("content-length")
            if raw_len is not None:
                try:
                    declared_len = int(raw_len)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail="Invalid Content-Length header")
                if declared_len < 0:
                    raise HTTPException(status_code=400, detail="Invalid Content-Length header")
                if declared_len > MAX_BODY_SIZE:
                    raise HTTPException(status_code=413, detail="Payload too large")

            body = await request.body()
            if len(body) > MAX_BODY_SIZE:
                raise HTTPException(status_code=413, detail="Payload too large")

            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError as e:
                raise HTTPException(status_code=400, detail=f"Invalid UTF-8 payload: {str(e)}")

            # Raw JSON envelope, {"text": "..."} wrapper, envelope list, or raw text.
            try:
                envelopes = parse_envelopes(text)
            except InboxRequestError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.payload()) from None

            if not envelopes:
                return WebhookResponse(ok=False, received=0, results=[], error="no_beacon_envelopes_found")

            accepted_count, results = store_envelopes(
                envelopes,
                platform="webhook-fastapi",
                sender=request.client.host if request.client else "unknown",
            )

            if accepted_count == 0:
                raise HTTPException(status_code=400, detail={"ok": False, "results": results, "error": "no_valid_envelopes"})

            return WebhookResponse(ok=True, received=accepted_count, results=results)

    def run(self):
        """Blocking run."""
        uvicorn.run(self.app, host=self.host, port=self.port)

    async def start_async(self):
        """Non-blocking start for integration into other loops."""
        config = uvicorn.Config(self.app, host=self.host, port=self.port, log_level="info")
        server = uvicorn.Server(config)
        await server.serve()
