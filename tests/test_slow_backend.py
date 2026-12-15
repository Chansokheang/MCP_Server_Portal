"""A backend that hangs or cannot be reached must not hold up the tool list of any endpoint."""

import asyncio
import time

import httpx
import httpx2
import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.middleware import Middleware
from fastmcp.server.providers.proxy import ProxyClient
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from bizplay_mcp import oauth, policy_store
from bizplay_mcp.registry_gateway import ResilientProxyProvider, build_registry_gateway
from portal import app as portal_module
from portal.app import app as portal_app, create_app


class Hang(Middleware):
    """Makes the backend's tool listing wait for as long as `block` is an unset event."""

    def __init__(self) -> None:
        self.block: asyncio.Event | None = None
        self.listings = 0

    async def on_list_tools(self, context, call_next):
        self.listings += 1
        if self.block is not None:
            await self.block.wait()
        return await call_next(context)


@pytest.fixture
def slow():
    backend = FastMCP("Slow Backend")

    @backend.tool(annotations={"readOnlyHint": True})
    def ping() -> str:
        return "pong"

    hang = Hang()
    backend.add_middleware(hang)
    backend.hang = hang
    yield backend
    if hang.block is not None:
        hang.block.set()  # let a listing still waiting in the background finish


open_api = Starlette(routes=[Route("/api/v1/corp", lambda r: JSONResponse({"payload": []}))])
SPEC = {"openapi": "3.0.3", "info": {"title": "Corp API", "version": "1"},
        "paths": {"/api/v1/corp": {"get": {"operationId": "getAllCorps", "responses": {"200": {"description": "ok"}}}}}}


@pytest.fixture
async def admin(monkeypatch, slow):
    monkeypatch.setattr(portal_module, "mcp_client", lambda url, headers: Client(slow))
    async with httpx.AsyncClient(base_url="http://portal.test", transport=httpx.ASGITransport(app=portal_app)) as c:
        r = await c.post("/api/login", json={"email": "admin@bizplay.co.kr", "password": "admin1234"})
        c.headers["Authorization"] = f"Bearer {r.json()['token']}"
        yield c


@pytest.fixture
async def backends(admin):
    """One MCP server (the slow one) and one REST API, both published."""
    a = await admin.post("/api/registry", json={"name": "Slow", "kind": "mcp", "base_url": "http://slow.test/mcp", "auth_mode": "open"})
    b = await admin.post("/api/registry", json={"name": "Corp API", "base_url": "http://open.test", "spec": SPEC, "auth_mode": "open"})
    assert a.status_code == 201 and b.status_code == 201, (a.text, b.text)
    for r in (a, b):
        assert (await admin.post(f"/api/registry/{r.json()['id']}/publish")).status_code == 200
    return a.json()["id"], b.json()["id"]


def gateway(slow):
    return build_registry_gateway(transport_factory=lambda p: httpx2.ASGITransport(app=open_api),
                                  mcp_client_factory=lambda p, headers: ProxyClient(slow))


async def names_and_seconds(client) -> tuple[set[str], float]:
    started = time.monotonic()
    names = {t.name for t in await client.list_tools()}
    return names, time.monotonic() - started


async def test_backend_that_stops_answering_keeps_its_last_known_tools(backends, slow, monkeypatch):
    monkeypatch.setattr(ResilientProxyProvider, "LIST_BUDGET", 0.3)
    async with Client(gateway(slow)) as c:
        names, _ = await names_and_seconds(c)
        assert {"slow_ping", "corp_api_getAllCorps"} <= names

        slow.hang.block = asyncio.Event()
        names, seconds = await names_and_seconds(c)
        assert seconds < 2, "the listing waited for the backend that hangs"
        assert {"slow_ping", "corp_api_getAllCorps"} <= names, "its tools are the ones it listed last time"

        asked = slow.hang.listings
        results = await asyncio.gather(*(names_and_seconds(c) for _ in range(4)))
        assert all(seconds < 2 and "slow_ping" in names for names, seconds in results)
        assert slow.hang.listings == asked, "requests arriving meanwhile share the listing already under way"

        # A tool of the backend that hangs is still callable: calls do not go through the listing.
        assert (await c.call_tool("slow_ping", {})).data == "pong"


async def test_backend_that_never_answered_is_left_out_until_it_does(backends, slow, monkeypatch):
    monkeypatch.setattr(ResilientProxyProvider, "LIST_BUDGET", 0.3)
    monkeypatch.setattr(ResilientProxyProvider, "RETRY_AFTER", 0.0)
    slow.hang.block = asyncio.Event()
    async with Client(gateway(slow)) as c:
        names, seconds = await names_and_seconds(c)
        assert seconds < 2 and "corp_api_getAllCorps" in names and "slow_ping" not in names

        slow.hang.block.set()
        await asyncio.sleep(0.2)  # the listing that was under way finishes on its own
        names, _ = await names_and_seconds(c)
        assert "slow_ping" in names, "back as soon as the backend answers"


async def test_failed_listing_is_not_retried_at_once(backends, slow, monkeypatch):
    def refuse(provider, headers):
        attempts.append(1)
        return Client("http://127.0.0.1:9/mcp")

    attempts: list[int] = []
    gw = build_registry_gateway(transport_factory=lambda p: httpx2.ASGITransport(app=open_api), mcp_client_factory=refuse)
    async with Client(gw) as c:
        for _ in range(3):
            assert "corp_api_getAllCorps" in {t.name for t in await c.list_tools()}
    assert len(attempts) == 1, "left alone for a while after failing, not asked on every listing"


@pytest.fixture
async def served(slow):
    """The portal process as deployed: UI, API and gateway on one origin, over real HTTP."""
    server = uvicorn.Server(uvicorn.Config(create_app(gateway(slow)), host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    await task


async def test_endpoint_that_does_not_serve_a_backend_does_not_wait_for_it(admin, backends, slow, served):
    slow_id, corp_id = backends
    await admin.post("/api/gateways", json={"name": "Corp only", "providers": [corp_id]})
    await admin.post(f"/api/registry/{corp_id}/deploy")
    token = (await admin.post("/api/tokens", json={"label": "t", "user_id": "emp001"})).json()["token"]

    slow.hang.block = asyncio.Event()  # never answers, and the default wait is several seconds
    asked = slow.hang.listings        # the portal listed its tools once, at registration
    for path in ("/mcp/corp-only", f"/mcp/{corp_id}"):
        async with Client(StreamableHttpTransport(served + path, auth=token)) as c:
            names, seconds = await names_and_seconds(c)
        assert names and all("ping" not in n for n in names), path
        assert seconds < 2, f"{path} waited {seconds:.1f}s for a backend it does not serve"
    assert slow.hang.listings == asked, "it was not even asked"


# --- linked accounts when the auth server cannot be reached ------------------------------------
async def test_unreachable_auth_server_is_tried_once_per_listing_and_noted(admin, monkeypatch):
    pid = (await admin.post("/api/registry", json={"name": "Items", "base_url": "http://open.test", "spec": SPEC, "auth_mode": "oauth"})).json()["id"]
    state = policy_store.load()
    state["providers"][pid]["oauth"].update(token_url="http://auth.test/token", client_id="c")
    for user in ("emp001", "emp002", "emp003"):
        state.setdefault("user_connections", {}).setdefault(user, {})[pid] = {
            "access_token": f"at:{user}", "refresh_token": f"rt:{user}", "expires_at": time.time() - 1,
            "connected_at": time.time() - 9000, "refreshed_at": None, "scope": "", "token_type": "Bearer"}
    state["user_connections"]["emp001"][pid]["refresh_error"] = "token endpoint answered HTTP 400: invalid_grant"
    policy_store.save(state)

    tried: list[str] = []

    def dead(request):
        tried.append(dict(httpx.QueryParams(request.content.decode()))["refresh_token"])
        raise httpx.ConnectTimeout("timed out", request=request)
    monkeypatch.setattr(oauth, "http_client_factory", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(dead), **kw))

    state = policy_store.load()
    assert await oauth.listing_token(state, state["providers"][pid]) is None
    assert tried == ["rt:emp002"], "a refused link is skipped; one timeout says the server is down for everyone"

    listed = {c["user_id"]: c for c in (await admin.get(f"/api/registry/{pid}/connections")).json()["items"]}
    assert "unreachable" in listed["emp002"]["refresh_failed"] and listed["emp002"]["refresh_failed_since"]
    assert not listed["emp003"]["refresh_failed"]

    # An account whose token is still good is used without asking the auth server at all.
    state = policy_store.load()
    state["user_connections"]["emp003"][pid]["expires_at"] = time.time() + 3000
    policy_store.save(state)
    assert await oauth.listing_token(policy_store.load(), state["providers"][pid]) == "at:emp003"
    assert tried == ["rt:emp002"]
