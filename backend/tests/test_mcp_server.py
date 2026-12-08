"""The MCP server's contract: it imports, and it exposes the expected tools.

Nothing exercised this module before, so a rename, a bad import or a decorator
that silently stopped registering would ship unnoticed — the failure only shows
up as "no tools available" inside someone's MCP client, far from the change that
caused it.

These are contract tests: they never reach the gateway, so they run in CI with
no Redis, no workers and no models loaded.
"""

from __future__ import annotations

import asyncio
import socket

import httpx
import pytest

from backend.mcp_server import server as mcp_server

# Every tool an MCP client is entitled to see. Removing or renaming one is a
# breaking change for anybody's saved client config, so make it fail loudly.
EXPECTED_TOOLS = {
    "list_models",
    "health",
    "classify_text",
    "detect_objects",
    "transcribe_audio",
    "semantic_search",
    "rag_search",
    "run_inference",
    "get_metrics",
}


def _tool_names() -> set[str]:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    return {t.name for t in tools}


def test_expected_tools_are_registered() -> None:
    assert EXPECTED_TOOLS <= _tool_names()


def test_every_tool_is_documented() -> None:
    """An MCP client shows the docstring to the model; a blank one is useless."""

    tools = asyncio.run(mcp_server.mcp.list_tools())
    undocumented = [t.name for t in tools if not (t.description or "").strip()]
    assert not undocumented, f"tools missing a description: {undocumented}"


def test_gateway_url_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFERNO_MCP_GATEWAY drives both the REST base and the WebSocket base."""

    monkeypatch.setenv("INFERNO_MCP_GATEWAY", "https://example.test:9000/")
    import importlib

    reloaded = importlib.reload(mcp_server)
    try:
        assert reloaded.API == "https://example.test:9000/api/v1"
        # https must map to wss, or the result socket fails on a TLS deployment.
        assert reloaded.WS == "wss://example.test:9000"
    finally:
        monkeypatch.delenv("INFERNO_MCP_GATEWAY", raising=False)
        importlib.reload(mcp_server)


@pytest.mark.parametrize("transport", ["stdio", "sse"])
def test_valid_transports_are_accepted(transport: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INFERNO_MCP_TRANSPORT", transport)
    import importlib

    reloaded = importlib.reload(mcp_server)
    try:
        seen: list[str] = []
        monkeypatch.setattr(reloaded.mcp, "run", lambda transport: seen.append(transport))
        reloaded.main()
        assert seen == [transport]
    finally:
        monkeypatch.delenv("INFERNO_MCP_TRANSPORT", raising=False)
        importlib.reload(mcp_server)


def test_unknown_transport_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """A typo must not silently fall back to stdio and look like a hung service."""

    monkeypatch.setenv("INFERNO_MCP_TRANSPORT", "websocket")
    import importlib

    reloaded = importlib.reload(mcp_server)
    try:
        with pytest.raises(SystemExit):
            reloaded.main()
    finally:
        monkeypatch.delenv("INFERNO_MCP_TRANSPORT", raising=False)
        importlib.reload(mcp_server)


def _resolve_to(monkeypatch: pytest.MonkeyPatch, *ips: str) -> None:
    """Fake DNS so the URL guard never touches the network."""

    def fake(host, port, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 80)) for ip in ips]

    monkeypatch.setattr(socket, "getaddrinfo", fake)


@pytest.mark.parametrize(
    ("url", "ips"),
    [
        ("file:///etc/passwd", ()),
        ("http://localhost/x", ("127.0.0.1",)),
        ("http://metadata/latest", ("169.254.169.254",)),
        ("http://intranet/x", ("10.0.0.5",)),
        ("http://redis:6379/", ("172.18.0.2",)),
        ("http://split/x", ("93.184.216.34", "192.168.1.1")),
    ],
)
def test_url_fetch_refuses_non_public_targets(
    url: str, ips: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent-supplied URL must not reach the cluster, the host or cloud metadata."""

    _resolve_to(monkeypatch, *ips)
    with pytest.raises(ValueError):
        asyncio.run(mcp_server._fetch_base64(url))


def test_url_fetch_skips_redirects_and_caps_size(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolve_to(monkeypatch, "93.184.216.34")
    bodies = {"/ok": b"img", "/big": b"x" * (mcp_server.MAX_FETCH_BYTES + 1)}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/hop":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/"})
        return httpx.Response(200, content=bodies[request.url.path])

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )

    assert asyncio.run(mcp_server._fetch_base64("http://cdn.test/ok")) == "aW1n"
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(mcp_server._fetch_base64("http://cdn.test/hop"))
    with pytest.raises(ValueError, match="larger than"):
        asyncio.run(mcp_server._fetch_base64("http://cdn.test/big"))


def test_sse_beyond_localhost_needs_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    monkeypatch.setenv("INFERNO_MCP_TRANSPORT", "sse")
    monkeypatch.setenv("INFERNO_MCP_HOST", "0.0.0.0")
    reloaded = importlib.reload(mcp_server)
    monkeypatch.setattr(
        reloaded.mcp, "run", lambda transport: pytest.fail("served 0.0.0.0 without a token")
    )
    try:
        with pytest.raises(SystemExit, match="INFERNO_MCP_TOKEN"):
            reloaded.main()
    finally:
        monkeypatch.delenv("INFERNO_MCP_TRANSPORT", raising=False)
        monkeypatch.delenv("INFERNO_MCP_HOST", raising=False)
        importlib.reload(mcp_server)
    assert mcp_server.HOST == "127.0.0.1"  # the default never leaves the machine

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def call(headers: list[tuple[bytes, bytes]]) -> int:
        sent: list[dict] = []

        async def send(message):
            sent.append(message)

        guarded = mcp_server._require_token(app, "s3cret")
        await guarded({"type": "http", "headers": headers}, None, send)
        return sent[0]["status"]

    assert asyncio.run(call([])) == 401
    assert asyncio.run(call([(b"authorization", b"Bearer wrong")])) == 401
    assert asyncio.run(call([(b"authorization", b"Bearer s3cret")])) == 200
