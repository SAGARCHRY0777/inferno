"""Standalone streaming chat service.

A separate process from the gateway (so the gateway stays thin and never loads a
model). It serves a single SSE endpoint that:
  1. optionally retrieves grounding passages from the platform via the gateway's
     RAG model (it's just an HTTP/WS client of the public API);
  2. streams a grounded, cited answer from the local LLM token-by-token.

Run it::

    python -m backend.chat.app          # serves on :8100

This is the production-shaped split: the LLM serving tier is its own service
that scales independently of the inference gateway.
"""

from __future__ import annotations

import asyncio
import json
from typing import Literal

import httpx
import websockets
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.chat.engine import engine
from backend.core.config import get_settings
from backend.core.logging import configure_logging, get_logger

_log = get_logger("chat.app")
_limits = get_settings().chat
_AT_CAPACITY = "chat is at capacity, retry shortly"


class ChatMessage(BaseModel):
    # No "system": the engine writes the system prompt, and a client-supplied
    # one would override its grounding instructions (prompt injection).
    role: Literal["user", "assistant"]
    content: str = Field(..., max_length=_limits.max_message_chars)


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(..., min_length=1, max_length=_limits.max_messages)
    use_rag: bool = True


def _sse(data: dict) -> str:
    return f"data: {json.dumps(data)}\n\n"


_FAILED = "Chat failed on the server; the details are in its log."


class ShownError(RuntimeError):
    """An error whose message was written for the user, so it is safe to send."""


async def _retrieve(query: str) -> list[dict]:
    """Fetch grounding passages from the gateway's RAG model (decoupled client).

    A timeout degrades to an ungrounded answer. Anything else (a rejected key, a
    gateway that is down) raises, so the user sees why the answer has no sources.
    """

    settings = get_settings()
    base = settings.chat.gateway_url.rstrip("/")
    # The chat service is a client of the gateway, so with auth on it presents
    # the first configured key, the same as any other caller.
    auth = settings.auth
    headers = {auth.header_name: auth.api_keys[0]} if auth.api_keys else {}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{base}/api/v1/infer",
                json={"model_name": "rag-search", "input_type": "text", "payload": query},
                headers=headers,
            )
        if resp.is_error:
            raise ShownError(f"RAG retrieval failed: gateway returned HTTP {resp.status_code}")
        accepted = resp.json()
        ws = base.replace("https://", "wss://").replace("http://", "ws://")
        async with websockets.connect(f"{ws}{accepted['result_ws']}") as sock:
            msg = json.loads(await asyncio.wait_for(sock.recv(), timeout=30.0))
        return msg.get("data", {}).get("predictions", []) if msg.get("type") == "result" else []
    except (TimeoutError, httpx.TimeoutException) as exc:
        _log.warning("rag_retrieval_timed_out", error=str(exc))
        return []


def create_app() -> FastAPI:
    configure_logging(service="chat")
    settings = get_settings()
    app = FastAPI(title="Inferno Chat", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.server.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Each generation holds a CPU/GPU-bound thread; unbounded, a burst of
    # requests starves every one of them.
    app.state.chat_slots = asyncio.Semaphore(settings.chat.max_concurrent)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok", "model": settings.chat.model_id}

    @app.post("/chat")
    async def chat(req: ChatRequest, request: Request) -> StreamingResponse:
        slots: asyncio.Semaphore = request.app.state.chat_slots
        if slots.locked():
            raise HTTPException(status_code=429, detail=_AT_CAPACITY)

        async def stream():
            # Taken before retrieval and held to the end. Taken after retrieval,
            # every request arriving during the up-to-50 s retrieval passed the
            # check above and queued without limit. Taken in the handler, a
            # response that never starts would leak it. Two requests can both
            # pass the handler's check before either stream starts, so this
            # check is the real gate; the handler's only turns it into a 429.
            if slots.locked():
                yield _sse({"type": "error", "error": _AT_CAPACITY})
                yield _sse({"type": "done"})
                return
            await slots.acquire()  # never waits: nothing was awaited since locked()
            try:
                context = ""
                if req.use_rag:
                    passages = await _retrieve(req.messages[-1].content)
                    if passages:
                        context = "\n".join(f"[{p.get('source')}] {p['label']}" for p in passages)
                        sources = sorted({p.get("source") for p in passages if p.get("source")})
                        yield _sse({"type": "sources", "sources": sources})
                # A client disconnect cancels this generator, which closes
                # engine.stream and stops generation.
                async for token in engine.stream([m.model_dump() for m in req.messages], context):
                    yield _sse({"type": "token", "token": token})
            except Exception as exc:  # noqa: BLE001 - surface retrieval/generation errors
                _log.error("chat_failed", error=str(exc))
                # Other exceptions can carry internal hosts and URLs: they stay in the log.
                shown = str(exc) if isinstance(exc, ShownError) else _FAILED
                yield _sse({"type": "error", "error": shown})
            finally:
                slots.release()
            yield _sse({"type": "done"})

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


app = create_app()


def main() -> None:
    import uvicorn

    port = get_settings().chat.port
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
