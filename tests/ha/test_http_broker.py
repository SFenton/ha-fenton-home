"""Broker integration: real sockets, real HA websocket/HTTP auth, and fake DNS only."""

import asyncio
import base64
import copy
import gzip
import hashlib
import json
import logging
import socket
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.components.http import KEY_HASS_REFRESH_TOKEN_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component

from custom_components.fenton_home.const import *
from custom_components.fenton_home.http_broker import DATA_HTTP_BROKER, PolicyResolver, Policy
from custom_components.fenton_home.http_policy import BrokerError, referenced_requests
from custom_components.fenton_home.ui_publication import get as publication

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels" * 20
JPEG = b"\xff\xd8\xff" + b"jpeg"
GIF = b"GIF89a" + b"gif"
WEBP = b"RIFF0000WEBP" + b"webp"
HEIC = b"0000ftypheic" + b"heic"
REAL_LOAD = Store._async_load
REAL_WRITE = Store._async_write_data


@pytest.fixture(autouse=True)
def config_dir(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    return tmp_path


async def start(hass):
    assert await async_setup_component(hass, "websocket_api", {})
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    return hass.data[DATA_HTTP_BROKER]


async def call(ws, ident, command, **payload):
    await ws.send_json({"id": ident, "type": command, **payload})
    return await ws.receive_json()


def connection(base="https://example.test", **kw):
    return {"id": "example", "name": "Example", "baseUrl": base, "authType": "none", **kw}


def request(**kw):
    return {"id": "items", "connectionId": "example", "name": "Items", "method": "GET",
            "pathTemplate": "/items", "responseType": "json", **kw}


def envelope(ref="items"):
    doc = {"assets": [], "pages": [{"type": "http-request", "requestId": ref}]}
    return {"capabilities": [], "assetManifestSha256": hashlib.sha256(b"[]").hexdigest(), "document": doc}


async def publish(hass, ref="items"):
    return await publication(hass).async_publish(envelope(ref), None)


async def put(broker, conn=None, req=None):
    if conn is not None:
        await broker.connections_put(conn)
    if req is not None:
        await broker.requests_put(req)


@pytest.fixture
async def upstream(hass):
    calls = []
    async def handle(request):
        raw = await request.read()
        calls.append((request.method, request.path, dict(request.headers), raw, dict(request.query)))
        if request.path == "/redirect":
            return web.Response(status=302, headers={"Location": "/items"})
        if request.path == "/external":
            return web.Response(status=302, headers={"Location": "https://other.test/items"})
        if request.path == "/loop":
            return web.Response(status=302, headers={"Location": "/loop"})
        if request.path == "/gzip":
            return web.Response(body=gzip.compress(b'{"ok":true}'), headers={"Content-Encoding": "gzip", "Content-Type": "application/json"})
        if request.path == "/large":
            return web.Response(body=b"x" * 2000, content_type="text/plain")
        if request.path == "/endless":
            response = web.StreamResponse(headers={"Content-Type": "text/plain"})
            await response.prepare(request)
            for _ in range(100):
                await response.write(b"x" * 128)
            return response
        if request.path == "/slow":
            await asyncio.sleep(.15)
        if request.path == "/status":
            return web.Response(status=401, text="sentinel")
        if request.path == "/png":
            return web.Response(body=PNG, content_type="image/png", headers={"X-Total-Count": "3", "X-Secret": "hidden"})
        if request.path == "/jpeg":
            return web.Response(body=JPEG, content_type="image/jpeg")
        if request.path == "/gif":
            return web.Response(body=GIF, content_type="image/gif")
        if request.path == "/webp":
            return web.Response(body=WEBP, content_type="image/webp")
        if request.path == "/heic":
            return web.Response(body=HEIC, content_type="image/heic")
        if request.path == "/svg":
            return web.Response(body=b"<svg></svg>", content_type="image/png")
        if request.path == "/html":
            return web.Response(body=b"<html></html>", content_type="image/png")
        return web.json_response({"method": request.method, "path": request.path, "query": dict(request.query),
                                  "header": request.headers.get("X-Token"), "auth": request.headers.get("Authorization"),
                                  "bytes": len(raw)})
    app = web.Application(client_max_size=HTTP_UPLOAD_MAX_BYTES + HTTP_PARAMS_MAX_BYTES + HTTP_MULTIPART_OVERHEAD_BYTES + 1024)
    app.router.add_route("*", "/{tail:.*}", handle)
    server = TestServer(app)
    await server.start_server(access_log=None)
    try:
        yield server, calls
    finally:
        await server.close()


@pytest.fixture(autouse=True)
def allow_test_server_sockets(socket_enabled):
    yield


@pytest.fixture
def real_store():
    with patch.object(Store, "_async_load", REAL_LOAD), patch.object(Store, "_async_write_data", REAL_WRITE):
        yield


async def test_admin_rbac_and_storage(hass, hass_ws_client, hass_read_only_access_token, config_dir, real_store):
    broker = await start(hass)
    ws = await hass_ws_client(access_token=hass_read_only_access_token)
    commands = (WS_HTTP_CONNECTIONS_LIST, WS_HTTP_CONNECTIONS_PUT, WS_HTTP_CONNECTIONS_DELETE, WS_HTTP_CONNECTIONS_SECRET_SET, WS_HTTP_REQUESTS_LIST, WS_HTTP_REQUESTS_PUT, WS_HTTP_REQUESTS_DELETE, WS_HTTP_REQUEST_TEST)
    payloads = ({}, {"connection": connection()}, {"connectionId": "example"}, {"connectionId": "example", "secret": None}, {}, {"request": request()}, {"requestId": "items"}, {"requestId": "items"})
    for i, (command, payload) in enumerate(zip(commands, payloads)):
        assert (await call(ws, i + 1, command, **payload))["error"]["code"] == "unauthorized"
    ws = await hass_ws_client()
    assert (await call(ws, 1, WS_HTTP_CONNECTIONS_LIST))["result"]["revision"] == 0
    assert (await call(ws, 2, WS_HTTP_CONNECTIONS_PUT, connection=connection()))["success"]
    assert (await call(ws, 3, WS_HTTP_REQUESTS_PUT, request=request()))["success"]
    assert (await call(ws, 4, WS_HTTP_CONNECTIONS_DELETE, connectionId="example"))["error"]["code"] == "in_use"
    assert (await call(ws, 5, WS_HTTP_REQUESTS_LIST))["result"]["requests"][0]["published"] is False
    assert (await call(ws, 6, WS_HTTP_REQUESTS_DELETE, requestId="items"))["success"]
    assert (await call(ws, 7, WS_HTTP_CONNECTIONS_DELETE, connectionId="example"))["success"]
    assert (await call(ws, 8, WS_HTTP_CONNECTIONS_PUT, connection=connection()))["success"]
    assert stat.S_IMODE((config_dir / ".storage" / HTTP_BROKER_STORE_KEY).stat().st_mode) == 0o600


async def test_secret_lifecycle_and_corrupt(hass, hass_ws_client, config_dir, caplog, real_store):
    caplog.set_level(logging.WARNING, logger="homeassistant.components.websocket_api")
    caplog.set_level(logging.WARNING, logger="pytest_homeassistant_custom_component.common")
    caplog.set_level(logging.DEBUG, logger="custom_components.fenton_home.http_broker")
    broker = await start(hass)
    ws = await hass_ws_client()
    await put(broker, connection(authType="bearer", headers=[{"name": "X-Token", "value": "sentinel-value"}]))
    assert (await call(ws, 1, WS_HTTP_CONNECTIONS_SECRET_SET, connectionId="example", secret="sentinel-secret"))["result"]["hasSecret"]
    answer = await call(ws, 2, WS_HTTP_CONNECTIONS_LIST)
    assert "sentinel" not in json.dumps(answer)
    assert (await call(ws, 3, WS_HTTP_CONNECTIONS_PUT, connection=connection(authType="bearer", headers=[{"name": "X-Token"}])))["result"]["connection"]["hasSecret"]
    assert (await call(ws, 4, WS_HTTP_CONNECTIONS_PUT, connection=connection("https://other.test", authType="bearer", headers=[{"name": "X-Token", "value": "new-value"}])))["result"]["secretCleared"]
    assert broker.data["connections"]["example"]["secret"] is None
    assert broker.data["connections"]["example"]["headers"][0]["value"] == "new-value"
    assert "sentinel-secret" not in caplog.text
    path = config_dir / ".storage" / HTTP_BROKER_STORE_KEY
    path.write_bytes(b"broken")
    from custom_components.fenton_home.http_broker import HttpBroker
    again = HttpBroker(hass)
    await again.async_load()
    assert not again._available
    assert path.read_bytes() == b"broken"


async def test_membership_current_history_eviction_and_rollback(hass, hass_ws_client):
    broker = await start(hass)
    await put(broker, connection(), request())
    assert (await broker.requests_list())["requests"][0]["published"] is False
    first = await publish(hass)
    assert (await broker.requests_list())["requests"][0]["published"] is True
    await publish(hass, "other")
    assert (await broker.requests_list())["requests"][0]["published"] is True
    for n in range(5):
        await publish(hass, f"other{n}")
    assert (await broker.requests_list())["requests"][0]["published"] is False
    assert (await broker.requests_list())["requests"][0]["published"] is False
    await publication(hass).async_rollback(publication(hass).data["history"][0]["revision"], None)
    assert referenced_requests({"document": {"type": "component-ref", "values": {"whole": {"type": "http-request", "requestId": "items"}}}}) == {"items"}


async def test_methods_auth_redirects_and_redaction(hass, upstream, caplog):
    caplog.set_level(logging.WARNING, logger="pytest_homeassistant_custom_component.common")
    caplog.set_level(logging.DEBUG, logger="custom_components.fenton_home.http_broker")
    broker = await start(hass)
    server, calls = upstream
    base = str(server.make_url("/")).rstrip("/")
    user = SimpleNamespace(id="u", is_admin=True)
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        await put(broker, connection(base, allowPrivateNetwork=True), request(method=method, allowWrite=method != "GET"))
        result = await broker.run(user, "items", test=True, confirm=True)
        assert result["body"]["method"] == method and result["ok"]
    for auth in ("none", "bearer", "api-key-header", "api-key-query", "basic"):
        args = {"authType": auth}
        if auth == "api-key-header":
            args["authHeaderName"] = "X-Key"
        if auth == "api-key-query":
            args["authQueryParam"] = "key"
        if auth == "basic":
            args["authUsername"] = "user"
        await put(broker, connection(base, allowPrivateNetwork=True, **args), request())
        if auth != "none":
            await broker.secret_set("example", "sentinel-secret")
        result = await broker.run(user, "items", test=True)
        if auth == "bearer":
            assert calls[-1][2]["Authorization"] == "Bearer sentinel-secret"
            assert "sentinel-secret" not in json.dumps(result)
        if auth == "api-key-header":
            assert calls[-1][2]["X-Key"] == "sentinel-secret"
        if auth == "api-key-query":
            assert calls[-1][4]["key"] == "sentinel-secret"
        if auth == "basic":
            assert calls[-1][2]["Authorization"].startswith("Basic ")
    await put(broker, connection(base, allowPrivateNetwork=True), request(pathTemplate="/redirect"))
    assert (await broker.run(user, "items", test=True))["status"] == 200
    await put(broker, req=request(pathTemplate="/external"))
    with pytest.raises(BrokerError) as err:
        await broker.run(user, "items", test=True)
    assert err.value.code == "redirect_blocked"
    await put(broker, req=request(pathTemplate="/loop"))
    with pytest.raises(BrokerError) as err:
        await broker.run(user, "items", test=True)
    assert err.value.code == "redirect_blocked"
    await put(broker, req=request(pathTemplate="/gzip"))
    with pytest.raises(BrokerError) as err:
        await broker.run(user, "items", test=True)
    assert err.value.code == "unsupported_content"
    await put(broker, req=request(pathTemplate="/status"))
    with pytest.raises(BrokerError) as err:
        await broker.run(user, "items", test=True)
    assert err.value.code == "upstream_status" and err.value.status == 401
    assert "sentinel-secret" not in caplog.text


async def test_ip_literal_zero_attempts_and_resolver(hass, upstream):
    broker = await start(hass)
    _, calls = upstream
    user = SimpleNamespace(id="u", is_admin=True)
    for ip in ("127.0.0.1", "[::1]", "[::ffff:127.0.0.1]"):
        await put(broker, connection(f"http://{ip}:12345", allowPrivateNetwork=True), request())
        broker.data["connections"]["example"]["allowPrivateNetwork"] = False
        with pytest.raises(BrokerError) as err:
            await broker.run(user, "items", test=True)
        assert err.value.code in ("address_blocked", "insecure_transport")
    assert not calls
    class Resolver:
        async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
            return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 6, "flags": 0}]
        async def close(self): pass
    with pytest.raises(BrokerError):
        await PolicyResolver(Resolver(), Policy()).resolve("public.test")
    assert (await PolicyResolver(Resolver(), Policy(True)).resolve("public.test"))[0]["host"] == "127.0.0.1"


@pytest.mark.parametrize("upstream_method,encoding", [("POST", "multipart"), ("PUT", "multipart"), ("POST", "binary"), ("PUT", "binary")])
async def test_client_post_upload_targets_stored_method(hass, hass_client, upstream, upstream_method, encoding):
    broker = await start(hass)
    server, calls = upstream
    base = str(server.make_url("/")).rstrip("/")
    template = {"type": "upload", "encoding": encoding, "contentTypes": ["image/png"]}
    if encoding == "multipart":
        template["fileField"] = "file"
    await put(broker, connection(base, allowPrivateNetwork=True), request(method=upstream_method, allowWrite=True, bodyTemplate=template))
    await publish(hass)
    client = await hass_client()
    if encoding == "multipart":
        data = aiohttp.FormData()
        data.add_field("params", "{}", content_type="application/json")
        data.add_field("file", PNG, filename="evil.png", content_type="image/png")
    else:
        data = PNG
    headers = {} if encoding == "multipart" else {"Content-Type": "image/png"}
    response = await client.post("/api/fenton_home/http_proxy/items", data=data, headers=headers)
    assert response.status == 200, await response.text()
    assert calls[-1][0] == upstream_method
    if encoding == "multipart":
        assert b"upload.png" in calls[-1][3]
    else:
        assert calls[-1][3] == PNG


@pytest.mark.parametrize("max_bytes", [1024, HTTP_UPLOAD_MAX_BYTES])
async def test_multipart_file_boundary_allows_framing_overhead(hass, hass_client, upstream, max_bytes):
    broker = await start(hass)
    server, calls = upstream
    base = str(server.make_url("/")).rstrip("/")
    template = {"type": "upload", "encoding": "multipart", "contentTypes": ["image/png"], "maxBytes": max_bytes}
    await put(broker, connection(base, allowPrivateNetwork=True), request(method="PUT", allowWrite=True, bodyTemplate=template))
    await publish(hass)
    client = await hass_client()

    def multipart(size):
        form = aiohttp.FormData()
        form.add_field("params", "{}", content_type="application/json")
        form.add_field("file", PNG + b"x" * (size - len(PNG)), filename="evil.png", content_type="image/png")
        return form()

    payload = multipart(max_bytes)
    assert payload.size > max_bytes
    response = await client.post("/api/fenton_home/http_proxy/items", data=payload)
    assert response.status == 200, await response.text()
    assert len(calls) == 1 and calls[-1][0] == "PUT"

    payload = multipart(max_bytes + 1)
    response = await client.post("/api/fenton_home/http_proxy/items", data=payload)
    assert response.status == 413
    assert await response.json() == {"error": "upload_too_large"}
    assert len(calls) == 1


@pytest.mark.parametrize("framing", ["single_header", "many_headers", "wrong_boundary", "truncated"])
async def test_chunked_multipart_rejects_oversized_or_malformed_framing(hass, hass_client, upstream, caplog, framing):
    broker = await start(hass)
    server, calls = upstream
    base = str(server.make_url("/")).rstrip("/")
    template = {"type": "upload", "encoding": "multipart", "contentTypes": ["image/png"], "maxBytes": 1024}
    await put(broker, connection(base, allowPrivateNetwork=True), request(method="PUT", allowWrite=True, bodyTemplate=template))
    await publish(hass)
    client = await hass_client()
    boundary = b"boundary"
    params = b"--boundary\r\nContent-Disposition: form-data; name=\"params\"\r\nContent-Type: application/json\r\n\r\n{}\r\n"
    file_headers = b"--boundary\r\nContent-Disposition: form-data; name=\"file\"; filename=\"evil.png\"\r\nContent-Type: image/png\r\n"
    if framing == "single_header":
        file_headers += b"X-Padding: " + b"x" * (HTTP_PARAMS_MAX_BYTES + HTTP_MULTIPART_OVERHEAD_BYTES + 8192) + b"\r\n"
    elif framing == "many_headers":
        file_headers += b"".join(b"X-Padding-" + str(index).encode() + b": " + b"x" * 7000 + b"\r\n" for index in range(14))
    if framing == "wrong_boundary":
        raw = params.replace(b"--boundary", b"--wrong")
    elif framing == "truncated":
        raw = params + file_headers + b"\r\n" + PNG
    else:
        raw = params + file_headers + b"\r\n" + PNG + b"\r\n--boundary--\r\n"

    async def chunks():
        for offset in range(0, len(raw), 4096):
            yield raw[offset:offset + 4096]

    assert aiohttp.payload.AsyncIterablePayload(chunks()).size is None
    response = await client.post("/api/fenton_home/http_proxy/items", data=chunks(), headers={
        "Content-Type": "multipart/form-data; boundary=" + boundary.decode(),
    })
    if framing in ("single_header", "many_headers"):
        assert response.status == 413
        assert await response.json() == {"error": "upload_too_large"}
    else:
        assert response.status == 400
        assert await response.json() == {"error": "body_invalid"}
    assert calls == []
    assert "Error handling request" not in caplog.text


async def test_request_body_defaults_are_returned_by_put_and_list(hass, hass_ws_client):
    await start(hass)
    ws = await hass_ws_client()
    assert (await call(ws, 1, WS_HTTP_CONNECTIONS_PUT, connection=connection()))["success"]
    client_json = request(id="client-json", method="POST", bodyTemplate={"type": "client-json"})
    upload = request(id="upload", method="PUT", bodyTemplate={"type": "upload", "encoding": "binary", "contentTypes": ["image/png"]})
    for index, definition, expected in ((2, client_json, HTTP_BODY_MAX_BYTES), (3, upload, HTTP_UPLOAD_MAX_BYTES)):
        result = await call(ws, index, WS_HTTP_REQUESTS_PUT, request=definition)
        assert result["success"] and result["result"]["request"]["bodyTemplate"]["maxBytes"] == expected
        assert "maxBytes" not in definition["bodyTemplate"]
    result = await call(ws, 4, WS_HTTP_REQUESTS_LIST)
    assert result["success"]
    assert {item["id"]: item["bodyTemplate"]["maxBytes"] for item in result["result"]["requests"]} == {
        "client-json": HTTP_BODY_MAX_BYTES, "upload": HTTP_UPLOAD_MAX_BYTES,
    }
    from custom_components.fenton_home.http_broker import HttpBroker
    stored = copy.deepcopy(hass.data[DATA_HTTP_BROKER].data)
    for item in stored["requests"].values():
        del item["bodyTemplate"]["maxBytes"]
    reloaded = HttpBroker(hass)
    with patch.object(reloaded._store, "async_load", AsyncMock(return_value=stored)):
        await reloaded.async_load()
    assert reloaded._available
    assert {item["id"]: item["bodyTemplate"]["maxBytes"] for item in (await reloaded.requests_list())["requests"]} == {
        "client-json": HTTP_BODY_MAX_BYTES, "upload": HTTP_UPLOAD_MAX_BYTES,
    }
    assert all("maxBytes" not in item["bodyTemplate"] for item in stored["requests"].values())


@pytest.mark.parametrize("name,mime", [("png", "image/png"), ("jpeg", "image/jpeg"), ("gif", "image/gif"), ("webp", "image/webp"), ("heic", "image/heic")])
async def test_images_etag_and_304(hass, hass_client, upstream, name, mime):
    broker = await start(hass)
    server, calls = upstream
    await put(broker, connection(str(server.make_url("/")).rstrip("/"), allowPrivateNetwork=True), request(pathTemplate="/" + name, responseType="binary"))
    await publish(hass)
    client = await hass_client()
    result = await client.get("/api/fenton_home/http_proxy/items")
    assert result.status == 200 and result.content_type == mime
    etag = result.headers["ETag"]
    assert result.headers["Vary"] == "Authorization" and result.headers["X-Content-Type-Options"] == "nosniff"
    assert (await client.get("/api/fenton_home/http_proxy/items", headers={"If-None-Match": etag})).status == 304
    assert len(calls) == 2


async def test_reject_svg_gzip_and_upstream_401(hass, hass_client, upstream):
    broker = await start(hass)
    server, calls = upstream
    await put(broker, connection(str(server.make_url("/")).rstrip("/"), allowPrivateNetwork=True), request(pathTemplate="/svg", responseType="binary"))
    await publish(hass)
    client = await hass_client()
    assert (await client.get("/api/fenton_home/http_proxy/items?authSig=bad")).status == 403
    assert (await client.get("/api/fenton_home/http_proxy/items")).status == 502
    await put(broker, req=request(pathTemplate="/html", responseType="binary"))
    assert (await client.get("/api/fenton_home/http_proxy/items")).status == 502
    await put(broker, req=request(pathTemplate="/status"))
    result = await client.get("/api/fenton_home/http_proxy/items")
    assert result.status == 400
    with pytest.raises(BrokerError) as err:
        await broker.run(SimpleNamespace(id="u", is_admin=True), "items", test=True)
    assert err.value.status == 401


async def test_internal_token_and_blocklist(hass, hass_ws_client):
    broker = await start(hass)
    await put(broker, connection(None, authType="ha-internal"), request(pathTemplate="/api/states"))
    user = SimpleNamespace(id="u", is_admin=True)
    refresh = object()
    with patch.object(hass.auth, "async_get_refresh_token", return_value=refresh), patch.object(hass.auth, "async_create_access_token", return_value="token") as create:
        assert await broker._token(broker.data["connections"]["example"], "refresh") == "token"
        create.assert_called_once_with(refresh)
    with pytest.raises(BrokerError):
        await broker._token(broker.data["connections"]["example"], None)
    for path in ("/api/fenton_push/config", "/api/%66enton_home", "/api/a%2fb"):
        with pytest.raises(BrokerError):
            await put(broker, req=request(pathTemplate=path))


async def test_internal_loopback_execution(hass, upstream):
    broker = await start(hass)
    server, calls = upstream
    hass.http.server_port = server.port
    await put(broker, connection(None, authType="ha-internal"), request(pathTemplate="/api/states"))
    user = SimpleNamespace(id="u", is_admin=True)
    refresh = SimpleNamespace(user=user)
    with patch.object(hass.auth, "async_get_refresh_token", return_value=refresh), patch.object(hass.auth, "async_create_access_token", return_value="caller-token"):
        result = await broker.run(user, "items", test=True, caller="refresh")
    assert result["status"] == 200 and calls[-1][2]["Authorization"] == "Bearer caller-token"
    assert calls[-1][1] == "/api/states"


async def test_dns_pinning_mixed_answers_and_context(hass, upstream):
    broker = await start(hass)
    server, calls = upstream
    class Resolver:
        def __init__(self, answers):
            self.answers = answers
        async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
            return [{"hostname": host, "host": ip, "port": port, "family": socket.AF_INET, "proto": 6, "flags": 0} for ip in self.answers]
        async def close(self): pass
    from custom_components.fenton_home.http_broker import PinnedConnector
    resolver = PolicyResolver(Resolver(["127.0.0.1", "169.254.169.254"]))
    broker._session = aiohttp.ClientSession(connector=PinnedConnector(resolver=resolver, use_dns_cache=False, force_close=True), cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False)
    await put(broker, connection("http://public.test:" + str(server.port), allowPrivateNetwork=True), request())
    with pytest.raises(BrokerError) as err:
        await broker.run(SimpleNamespace(id="u", is_admin=True), "items", test=True)
    assert err.value.code == "address_blocked" and not calls
    await broker.async_close()
    resolver = PolicyResolver(Resolver(["127.0.0.1"]))
    broker._session = aiohttp.ClientSession(connector=PinnedConnector(resolver=resolver, use_dns_cache=False, force_close=True), cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False)
    assert (await broker.run(SimpleNamespace(id="u", is_admin=True), "items", test=True))["status"] == 200
    assert len(calls) == 1


async def test_caps_write_redirects_and_runtime_anti_enumeration(hass, hass_ws_client, hass_read_only_access_token, upstream):
    broker = await start(hass)
    server, calls = upstream
    base = str(server.make_url("/")).rstrip("/")
    await put(broker, connection(base, allowPrivateNetwork=True, maxResponseBytes=1024), request(pathTemplate="/large", responseType="text"))
    user = SimpleNamespace(id="u", is_admin=True)
    with pytest.raises(BrokerError) as err:
        await broker.run(user, "items", test=True)
    assert err.value.code == "response_too_large"
    await put(broker, req=request(pathTemplate="/endless", responseType="text"))
    with pytest.raises(BrokerError) as err:
        await broker.run(user, "items", test=True)
    assert err.value.code == "response_too_large"
    await put(broker, req=request(pathTemplate="/redirect", method="POST", allowWrite=True))
    with pytest.raises(BrokerError) as err:
        await broker.run(user, "items", test=True, confirm=True)
    assert err.value.code == "redirect_blocked"
    await put(broker, req=request(pathTemplate="/slow"))
    ws = await hass_ws_client(access_token=hass_read_only_access_token)
    assert (await call(ws, 1, WS_HTTP_REQUEST_RUN, requestId="unknown"))["error"]["code"] == "request_unavailable"
    assert (await call(ws, 2, WS_HTTP_REQUEST_RUN, requestId="items"))["error"]["code"] == "request_unavailable"
    await publish(hass)
    assert (await call(ws, 3, WS_HTTP_REQUEST_RUN, requestId="items"))["success"]
