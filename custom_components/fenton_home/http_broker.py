"""HTTP connections, write-only vault and authenticated runtime transport."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import copy
import hashlib
import ipaddress
import json
import logging
import re
import socket
import time
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp
import voluptuous as vol
from aiohttp import ClientPayloadError, web
from aiohttp.abc import AbstractResolver
from aiohttp.http_exceptions import BadHttpMessage, LineTooLong
from aiohttp.resolver import ThreadedResolver
from homeassistant.components import websocket_api
from homeassistant.components.http import KEY_HASS, KEY_HASS_REFRESH_TOKEN_ID, KEY_HASS_USER, HomeAssistantView
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey
from yarl import URL

from .const import *
from .http_body import BodyTooLarge, CappedStream, FramingTooLarge, read_capped
from .http_policy import (
    ERRORS, IMAGES, MIMES, BrokerError, address_allowed, check_url, connection_view, fail, header_name, identifier,
    internal_path, is_private, normalize_connection, normalize_request, origin, redirect_url, referenced_requests,
    render, same_origin, scrub, secret_values, sniff_image_type, sniff_upload_type, _render,
)
from .ui_publication import DATA_UI_PUBLICATION, get as publication
from .views import CallLimiter

_LOGGER = logging.getLogger(__name__)
DATA_HTTP_BROKER: HassKey[HttpBroker] = HassKey("fenton_home_http_broker")
_SETUP_LOCK: HassKey[asyncio.Lock] = HassKey("fenton_home_http_broker_setup")
_POLICY = contextvars.ContextVar("fenton_http_policy", default=None)
_PEER = contextvars.ContextVar("fenton_http_peer", default=None)


@dataclass(frozen=True)
class Policy:
    allow_private: bool = False
    cleartext: bool = False
    internal: bool = False


class PolicyResolver(AbstractResolver):
    """Resolve and pin every address, never silently falling back to an unvalidated DNS lookup."""

    def __init__(self, inner=None, policy=None):
        self.inner = inner or ThreadedResolver()
        self.policy = policy

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        policy = self.policy or _POLICY.get()
        if policy is None or host.lower() in ("supervisor", "hassio"):
            fail("address_blocked")
        try:
            records = await self.inner.resolve(host, port, family)
        except (OSError, aiohttp.ClientError):
            fail("upstream_unreachable")
        if not records:
            fail("upstream_unreachable")
        for record in records:
            if not address_allowed(record["host"], policy.allow_private) and not (policy.internal and host == "127.0.0.1"):
                fail("address_blocked")
        for record in records:
            if policy.cleartext and not is_private(record["host"]) and not (policy.internal and host == "127.0.0.1"):
                fail("insecure_transport")
        return records

    async def close(self):
        await self.inner.close()


class PinnedConnector(aiohttp.TCPConnector):
    """Capture the actual peer before aiohttp releases a fully buffered response."""

    async def _wrap_create_connection(self, *args, **kwargs):
        transport, protocol = await super()._wrap_create_connection(*args, **kwargs)
        if (holder := _PEER.get()) is not None:
            holder.append(transport.get_extra_info("peername"))
        return transport, protocol


def _fresh():
    return {"revision": 0, "connections": {}, "requests": {}}


def _valid(data):
    if not isinstance(data, dict) or set(data) != {"revision", "connections", "requests"} or type(data["revision"]) is not int or data["revision"] < 0 or not isinstance(data["connections"], dict) or not isinstance(data["requests"], dict):
        return False
    if len(data["connections"]) > HTTP_MAX_CONNECTIONS or len(data["requests"]) > HTTP_MAX_REQUESTS:
        return False
    try:
        for key, conn in data["connections"].items():
            if not isinstance(conn, dict) or not isinstance(conn.get("secret"), (str, type(None))):
                return False
            cleaned = {k: v for k, v in conn.items() if k != "secret"}
            norm, _ = normalize_connection(cleaned, conn)
            if key != norm["id"] or norm != conn:
                return False
        for key, req in data["requests"].items():
            if not isinstance(req, dict) or req.get("connectionId") not in data["connections"]:
                return False
            normalized = normalize_request(req, data["connections"][req["connectionId"]])
            comparison = req
            if isinstance(req.get("bodyTemplate"), dict) and req["bodyTemplate"].get("type") in ("client-json", "upload") and "maxBytes" not in req["bodyTemplate"]:
                comparison = {**req, "bodyTemplate": {**req["bodyTemplate"], "maxBytes": normalized["bodyTemplate"]["maxBytes"]}}
            if normalized != comparison or key != req["id"]:
                return False
    except (BrokerError, TypeError, ValueError):
        return False
    return True


def _membership(entries, cache):
    ids = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        digest = entry.get("envelopeSha256")
        if not isinstance(digest, str):
            continue
        if digest not in cache:
            cache[digest] = referenced_requests(entry.get("envelope"))
        ids.update(cache[digest])
    return frozenset(ids)


def _query_params(request):
    if set(request.query) - {"p"}:
        fail("invalid_params")
    raw = request.query.get("p")
    if raw is None:
        return {}
    if len(raw) > 4 * ((HTTP_QUERY_PARAMS_MAX_BYTES + 2) // 3) or not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
        fail("invalid_params")
    try:
        data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        if len(data) > HTTP_QUERY_PARAMS_MAX_BYTES:
            fail("invalid_params")
        value = json.loads(data, parse_constant=lambda _: fail("invalid_params"))
        encoded = base64.urlsafe_b64encode(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).decode().rstrip("=")
        if not isinstance(value, dict) or encoded != raw:
            fail("invalid_params")
        return value
    except (ValueError, TypeError, UnicodeError):
        fail("invalid_params")


def _params(value):
    if not isinstance(value, dict):
        fail("invalid_params")
    return value


class HttpBroker:
    """A private vault and a separately owned HTTP client."""

    def __init__(self, hass):
        self.hass = hass
        self._store = Store(hass, HTTP_BROKER_STORE_VERSION, HTTP_BROKER_STORE_KEY, private=True, atomic_writes=True)
        self.data = _fresh()
        self._available = True
        self._lock = asyncio.Lock()
        self._membership_lock = asyncio.Lock()
        self._generation = 0
        self._membership_generation = -1
        self._published = frozenset()
        self._cache = {}
        self._global = asyncio.Semaphore(HTTP_CONCURRENCY)
        self._connections = {}
        self._uploads = asyncio.Semaphore(HTTP_UPLOAD_CONCURRENCY)
        self._run_limit = CallLimiter(HTTP_RUN_PER_MINUTE)
        self._image = CallLimiter(HTTP_IMAGE_PER_MINUTE)
        self._upload = CallLimiter(HTTP_UPLOAD_PER_MINUTE)
        self._test = CallLimiter(HTTP_TEST_PER_MINUTE)
        self._resolver = None
        self._session = None
        self._unsub = None
        self._warned = {}

    async def async_load(self):
        path = Path(self.hass.config.path(".storage", HTTP_BROKER_STORE_KEY))
        def readable():
            if not path.exists():
                return True
            try:
                stored = json.loads(path.read_bytes())
                if not isinstance(stored, dict) or stored.get("version") != HTTP_BROKER_STORE_VERSION or stored.get("key") != HTTP_BROKER_STORE_KEY or "data" not in stored:
                    return False
                return True
            except (OSError, ValueError, UnicodeError):
                return False
        if not await self.hass.async_add_executor_job(readable):
            self._available = False
            _LOGGER.warning("HTTP broker storage unavailable")
            return
        try:
            stored = await self._store.async_load()
        except Exception:
            stored = False
        if stored is None and await self.hass.async_add_executor_job(path.exists):
            stored = False
        if stored is not None and not _valid(stored):
            self._available = False
            _LOGGER.warning("HTTP broker storage unavailable")
        elif stored is not None:
            self.data = copy.deepcopy(stored)
            for key, req in self.data["requests"].items():
                self.data["requests"][key] = normalize_request(req, self.data["connections"][req["connectionId"]])

    @callback
    def _changed(self):
        self._generation += 1

    def _ready(self):
        if not self._available:
            fail("storage_unavailable")

    async def _save(self, data):
        self._ready()
        try:
            await self._store.async_save(data)
        except Exception:
            fail("storage_unavailable")
        self.data = data

    async def _published_ids(self):
        if DATA_UI_PUBLICATION not in self.hass.data:
            return frozenset()
        if self._unsub is None:
            self._unsub = publication(self.hass).async_subscribe(self._changed)
        while self._membership_generation != self._generation:
            generation = self._generation
            async with self._membership_lock:
                if self._membership_generation == generation:
                    continue
                pub = publication(self.hass).data
                entries = [pub.get("current"), *pub.get("history", [])]
                cache = self._cache.copy()
                result = await self.hass.async_add_executor_job(_membership, entries, cache)
                if generation != self._generation:
                    continue
                self._cache = cache
                self._published = result
                self._membership_generation = generation
        return self._published

    @staticmethod
    def _revision(data, expected):
        if expected is not None and expected != data["revision"]:
            fail("conflict")

    @staticmethod
    def _id(value):
        if not identifier(value):
            fail("invalid_format")

    @staticmethod
    def _rate(limiter, user):
        if not limiter.allow(user.id):
            fail("rate_limited")

    def _lookup(self, request_id, admin=False):
        req = self.data["requests"].get(request_id)
        conn = self.data["connections"].get(req["connectionId"]) if req else None
        if not req or not conn:
            fail("not_found" if admin else "request_unavailable")
        return req, conn

    async def _access(self, request_id, user, *, test=False):
        self._ready()
        req, conn = self._lookup(request_id, test)
        if not test and request_id not in await self._published_ids():
            fail("not_published" if user.is_admin else "request_unavailable")
        if req["access"] == "admin" and not user.is_admin:
            fail("forbidden")
        return req, conn

    async def connections_list(self):
        self._ready()
        return {"revision": self.data["revision"], "connections": [connection_view(c) for _, c in sorted(self.data["connections"].items())]}

    async def connections_put(self, value, expected=None):
        self._ready()
        if not isinstance(value, dict) or "secret" in value:
            fail()
        async with self._lock:
            self._revision(self.data, expected)
            if not identifier(value.get("id")):
                fail()
            old = self.data["connections"].get(value["id"])
            if not old and len(self.data["connections"]) >= HTTP_MAX_CONNECTIONS:
                fail()
            conn, changed = normalize_connection(value, old)
            data = copy.deepcopy(self.data)
            data["connections"][conn["id"]] = conn
            data["revision"] += 1
            for req in data["requests"].values():
                if req["connectionId"] == conn["id"]:
                    normalize_request(req, conn)
            await self._save(data)
        return {"revision": self.data["revision"], "connection": connection_view(conn), "secretCleared": changed}

    async def connections_delete(self, request_id, cascade=False, expected=None):
        self._ready()
        self._id(request_id)
        async with self._lock:
            self._revision(self.data, expected)
            if request_id not in self.data["connections"]:
                fail("not_found")
            data = copy.deepcopy(self.data)
            ids = sorted(k for k, r in data["requests"].items() if r["connectionId"] == request_id)
            if ids and not cascade:
                fail("in_use")
            del data["connections"][request_id]
            for rid in ids:
                del data["requests"][rid]
            data["revision"] += 1
            await self._save(data)
        return {"revision": data["revision"], "deletedRequestIds": ids}

    async def secret_set(self, request_id, secret, expected=None):
        self._ready()
        self._id(request_id)
        async with self._lock:
            self._revision(self.data, expected)
            conn = self.data["connections"].get(request_id)
            if not conn:
                fail("not_found")
            if conn["authType"] in ("none", "ha-internal") and secret is not None:
                fail()
            if secret is not None:
                if not isinstance(secret, str) or not 1 <= len(secret) <= 4096 or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in secret):
                    fail()
                if conn["authType"] != "basic" and not secret.isascii():
                    fail()
            data = copy.deepcopy(self.data)
            data["connections"][request_id]["secret"] = secret
            data["revision"] += 1
            await self._save(data)
        return {"id": request_id, "hasSecret": bool(secret), "revision": data["revision"]}

    async def requests_list(self, connection_id=None):
        self._ready()
        if connection_id is not None:
            self._id(connection_id)
        published = await self._published_ids()
        return {"revision": self.data["revision"], "requests": [{**copy.deepcopy(r), "published": k in published}
                for k, r in sorted(self.data["requests"].items()) if connection_id is None or r["connectionId"] == connection_id]}

    async def requests_put(self, value, expected=None):
        self._ready()
        async with self._lock:
            self._revision(self.data, expected)
            if not isinstance(value, dict) or not identifier(value.get("id")) or not identifier(value.get("connectionId")):
                fail()
            conn = self.data["connections"].get(value["connectionId"])
            if not conn:
                fail("not_found")
            if value["id"] not in self.data["requests"] and len(self.data["requests"]) >= HTTP_MAX_REQUESTS:
                fail()
            req = normalize_request(value, conn)
            data = copy.deepcopy(self.data)
            data["requests"][req["id"]] = req
            data["revision"] += 1
            await self._save(data)
        return {"revision": data["revision"], "request": copy.deepcopy(req)}

    async def requests_delete(self, request_id, expected=None):
        self._ready()
        self._id(request_id)
        async with self._lock:
            self._revision(self.data, expected)
            if request_id not in self.data["requests"]:
                fail("not_found")
            published = request_id in await self._published_ids()
            data = copy.deepcopy(self.data)
            del data["requests"][request_id]
            data["revision"] += 1
            await self._save(data)
        return {"revision": data["revision"], "wasPublished": published}

    async def async_close(self):
        if self._unsub:
            self._unsub()
        if self._session:
            await self._session.close()

    def _session_for(self):
        if self._session is None or self._session.closed:
            self._resolver = PolicyResolver()
            connector = PinnedConnector(resolver=self._resolver, use_dns_cache=False, force_close=True, limit=HTTP_CONCURRENCY)
            self._session = aiohttp.ClientSession(connector=connector, cookie_jar=aiohttp.DummyCookieJar(),
                                                  trust_env=False, auto_decompress=False)
        return self._session

    async def _slot(self, semaphore):
        try:
            async with asyncio.timeout(HTTP_QUEUE_SECONDS):
                await semaphore.acquire()
        except TimeoutError:
            fail("busy")

    async def _token(self, conn, caller, user=None):
        if conn["authType"] != "ha-internal":
            return None
        token_id = caller
        if not token_id:
            fail("forbidden")
        refresh = self.hass.auth.async_get_refresh_token(token_id)
        if refresh is None:
            fail("forbidden")
        if user is not None and getattr(getattr(refresh, "user", None), "id", None) != user.id:
            fail("forbidden")
        try:
            return self.hass.auth.async_create_access_token(refresh)
        except Exception:
            fail("forbidden")

    def _base(self, conn):
        if conn["authType"] != "ha-internal":
            return conn["baseUrl"]
        http = getattr(self.hass, "http", None)
        port = getattr(http, "server_port", None)
        if not port:
            fail("upstream_unreachable")
        hosts = getattr(http, "server_host", None)
        if hosts and not any(host in ("127.0.0.1", "0.0.0.0", "::", "::1", "localhost") for host in hosts):
            fail("upstream_unreachable")
        scheme = "https" if getattr(http, "ssl_certificate", None) else "http"
        return f"{scheme}://127.0.0.1:{port}"

    async def execute(self, req, conn, params, body=None, *, file=None, caller=None, test=False, image=False, user=None):
        path, query, headers, rendered = render(req, params, body)
        if conn["authType"] == "ha-internal":
            internal_path(path)
        if conn["authType"] not in ("none", "ha-internal") and not conn.get("secret"):
            fail("secret_required")
        if req["method"] != "GET" and not req["allowWrite"]:
            fail("write_not_allowed")
        token = await self._token(conn, caller, user)
        conn_sem = self._connections.setdefault(conn["id"], asyncio.Semaphore(HTTP_CONCURRENCY_PER_CONNECTION))
        acquired = []
        try:
            for sem in (self._global, conn_sem, *([self._uploads] if file is not None or req["bodyTemplate"]["type"] == "upload" else [])):
                await self._slot(sem)
                acquired.append(sem)
            async with asyncio.timeout(conn["timeoutMs"] / 1000):
                return await self._fetch(req, conn, path, query, headers, rendered, file, token, test, image, params)
        except TimeoutError:
            fail("upstream_timeout")
        finally:
            for sem in reversed(acquired):
                sem.release()

    async def _fetch(self, req, conn, path, query, headers, body, file, token, test, image, params):
        base = self._base(conn)
        internal = conn["authType"] == "ha-internal"
        headers = {**{h["name"]: h["value"] for h in conn.get("headers", [])}, **headers}
        headers["Accept-Encoding"] = "identity"
        secret = conn.get("secret")
        if conn["authType"] == "bearer" and secret:
            headers["Authorization"] = "Bearer " + secret
        if conn["authType"] == "api-key-header" and secret:
            headers[conn["authHeaderName"]] = secret
        if conn["authType"] == "api-key-query" and secret:
            query.append((conn["authQueryParam"], secret))
        if conn["authType"] == "basic" and secret:
            headers["Authorization"] = "Basic " + base64.b64encode(f'{conn["authUsername"]}:{secret}'.encode()).decode()
        if internal and token:
            headers["Authorization"] = "Bearer " + token
        base_parts = urlsplit(base)
        url = base.rstrip("/") + path
        if query:
            url += "?" + urlencode(query)
        data = None
        kind = req["bodyTemplate"]["type"]
        if kind in ("json", "client-json") and body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
            headers["Content-Type"] = "application/json"
        elif kind == "form" and body is not None:
            data = urlencode(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif kind == "upload" and file is not None:
            content_type, filename, content = file
            if req["bodyTemplate"]["encoding"] == "binary":
                data = content
                headers["Content-Type"] = content_type
            else:
                data = aiohttp.FormData()
                for entry in req["bodyTemplate"].get("fields", []):
                    val = _render(entry["value"], params)
                    if val is not None:
                        data.add_field(entry["name"], val)
                data.add_field(req["bodyTemplate"]["fileField"], content, filename=filename, content_type=content_type)
        policy = Policy(conn["allowPrivateNetwork"], base_parts.scheme == "http", internal)
        token_policy = _POLICY.set(policy)
        peers = []
        token_peer = _PEER.set(peers)
        try:
            for hop in range(HTTP_MAX_REDIRECTS + 1):
                peers.clear()
                if internal:
                    internal_path(urlsplit(url).path)
                check_url(url, conn["allowPrivateNetwork"], internal=internal and origin(url) == origin(base), redirect=hop > 0)
                if not same_origin(base, url):
                    fail("redirect_blocked")
                if hop == 0 and not internal and base_parts.scheme == "http" and not conn["allowPrivateNetwork"]:
                    fail("insecure_transport")
                session = self._session_for()
                try:
                    async with session.request(req["method"], URL(url, encoded=True), headers=headers, data=data,
                                               allow_redirects=False, auto_decompress=False,
                                               ssl=False if internal and base_parts.scheme == "https" else True) as response:
                        if 300 <= response.status < 400:
                            if req["method"] != "GET" or hop >= HTTP_MAX_REDIRECTS:
                                fail("redirect_blocked")
                            if response.status not in (301, 302, 303, 307, 308):
                                fail("redirect_blocked")
                            url = redirect_url(url, response.headers.get("Location"), base)
                            if conn["authType"] == "api-key-query" and secret:
                                parts = urlsplit(url)
                                values = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != conn["authQueryParam"]]
                                values.append((conn["authQueryParam"], secret))
                                url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(values), ""))
                            continue
                        if not 200 <= response.status < 300:
                            fail_status = BrokerError("upstream_status", status=response.status)
                            raise fail_status
                        encoding = response.headers.get("Content-Encoding")
                        if encoding is not None and encoding.lower() != "identity":
                            fail("unsupported_content")
                        if not internal:
                            peer = peers[-1] if peers else (response.connection.transport.get_extra_info("peername") if response.connection and response.connection.transport else None)
                            if not peer or not address_allowed(peer[0], conn["allowPrivateNetwork"]):
                                fail("address_blocked")
                        cap = min(conn["maxResponseBytes"], HTTP_TEST_BINARY_MAX_BYTES if test and req["responseType"] == "binary" else (2 * 1024 * 1024 if req["responseType"] != "binary" else HTTP_RESPONSE_BYTES[1]))
                        if response.content_length is not None and response.content_length > cap:
                            fail("response_too_large")
                        try:
                            raw = await read_capped(response.content, cap)
                        except BodyTooLarge:
                            fail("response_too_large")
                        return self._response(req, conn, response, raw, token, image, test)
                except BrokerError:
                    raise
                except (aiohttp.ClientError, OSError):
                    fail("upstream_unreachable")
            fail("redirect_blocked")
        finally:
            _POLICY.reset(token_policy)
            _PEER.reset(token_peer)

    def _response(self, req, conn, response, raw, token, image, test=False):
        content_type = response.content_type.lower()
        headers = {k: v for k, v in response.headers.items() if k.lower() in {"retry-after", "x-total-count", "x-request-id", "ratelimit-remaining"}}
        headers = {k.lower(): v for k, v in headers.items()}
        if req["responseType"] == "binary":
            detected = sniff_image_type(raw)
            if not detected or content_type not in (detected, "application/octet-stream"):
                fail("unsupported_content")
            content_type = detected
        elif req["responseType"] == "json":
            if raw and content_type != "application/json" and not content_type.endswith("+json"):
                fail("unsupported_content")
            if raw:
                try:
                    parsed = json.loads(raw.decode("utf-8"), parse_constant=lambda _: fail("unsupported_content"))
                    def depth(item, n=0):
                        if n > 64:
                            fail("unsupported_content")
                        if isinstance(item, (dict, list)):
                            for x in (item.values() if isinstance(item, dict) else item):
                                depth(x, n + 1)
                    depth(parsed)
                except (ValueError, UnicodeError, RecursionError):
                    fail("unsupported_content")
            else:
                parsed = None
        else:
            if content_type not in ("text/plain", "text/html", "application/xml", "text/xml") and not content_type.startswith("text/"):
                fail("unsupported_content")
            try:
                parsed = raw.decode("utf-8")
            except UnicodeError:
                fail("unsupported_content")
        secrets = secret_values(conn, token)
        if req["responseType"] == "binary":
            if image:
                return {"status": response.status, "contentType": content_type, "raw": raw, "etag": f'"{hashlib.sha256(raw).hexdigest()}"'}
            return {"ok": True, "status": response.status, "contentType": content_type, "bytes": len(raw),
                    "image": {"mimeType": content_type, "base64": base64.b64encode(raw).decode()}}
        result = {"status": response.status, "contentType": content_type, "headers": headers, "body": parsed}
        if test:
            result["bytes"] = len(raw)
        return scrub(result, secrets)

    async def run(self, user, request_id, params=None, body=None, purpose="action", *, caller=None, test=False, confirm=False, file=None, image=False, rate=True):
        started = time.monotonic()
        status = None
        size = 0
        code = "ok"
        method = "unknown"
        try:
            if identifier(request_id) and (req := self.data["requests"].get(request_id)):
                method = req["method"]
            result = await self._run(user, request_id, params, body, purpose, caller=caller, test=test,
                                     confirm=confirm, file=file, image=image, rate=rate)
            status = result.get("status")
            size = result.get("bytes", len(result["raw"]) if "raw" in result else 0)
            return result
        except BrokerError as err:
            code, status = err.code, err.status
            if code in ("address_blocked", "insecure_transport", "redirect_blocked", "secret_required") and identifier(request_id):
                now = time.monotonic()
                if request_id not in self._warned or now - self._warned[request_id] >= 60:
                    self._warned[request_id] = now
                    _LOGGER.warning("HTTP broker refused request %s: %s", request_id, code)
            raise
        finally:
            if identifier(request_id):
                _LOGGER.debug("HTTP broker request %s method=%s outcome=%s status=%s milliseconds=%s bytes=%s",
                              request_id, method, code, status, round((time.monotonic() - started) * 1000), size)

    async def _run(self, user, request_id, params=None, body=None, purpose="action", *, caller=None, test=False, confirm=False, file=None, image=False, rate=True):
        self._ready()
        self._id(request_id)
        if rate:
            self._rate(self._test if test else self._image if image else self._upload if file is not None else self._run_limit, user)
        req, conn = await self._access(request_id, user, test=test)
        if req["method"] != "GET" and (purpose == "read" or not req["allowWrite"]):
            fail("write_not_allowed")
        if test and req["method"] != "GET" and not confirm:
            fail("confirm_write_required")
        if not image and req["responseType"] == "binary" and not test:
            fail("use_http_proxy")
        if not image and req["bodyTemplate"]["type"] == "upload" and not test and file is None:
            fail("use_http_proxy")
        if req["bodyTemplate"]["type"] == "upload" and file is None and test:
            fail("invalid_params")
        if req["bodyTemplate"]["type"] == "upload" and file is not None:
            content_type, _, raw = file
            if content_type not in req["bodyTemplate"]["contentTypes"] or len(raw) > req["bodyTemplate"].get("maxBytes", HTTP_UPLOAD_MAX_BYTES):
                fail("upload_too_large" if len(raw) > req["bodyTemplate"].get("maxBytes", HTTP_UPLOAD_MAX_BYTES) else "unsupported_upload")
            detected = sniff_upload_type(raw, content_type)
            if detected is None:
                fail("unsupported_upload")
            file = (content_type, "upload." + MIMES[detected], raw)
        started = time.monotonic()
        result = await self.execute(req, conn, params or {}, body, file=file, caller=caller, test=test, image=image, user=user)
        if test:
            result.setdefault("ok", True)
            result.setdefault("bytes", len(json.dumps(result.get("body"), ensure_ascii=False, separators=(",", ":")).encode()) if result.get("body") is not None else 0)
            result["durationMs"] = round((time.monotonic() - started) * 1000)
            result.pop("headers", None)
        return result


def _error(connection, msg, err):
    code = err.code
    if not getattr(connection.user, "is_admin", False) and code in ("address_blocked", "insecure_transport", "redirect_blocked", "secret_required"):
        code = "upstream_unreachable"
    message = ERRORS[code][1]
    if err.field and code == "invalid_format":
        message = ERRORS[code][1]
    connection.send_error(msg["id"], code, message)


def _command(name, handler, schema=None, admin=False):
    @websocket_api.websocket_command({vol.Required("type"): name, **(schema or {})})
    @websocket_api.async_response
    async def call(hass, connection, msg):
        try:
            broker = hass.data[DATA_HTTP_BROKER]
            result = await handler(broker, connection, msg)
        except BrokerError as err:
            _error(connection, msg, err)
            return
        connection.send_result(msg["id"], result)
    if admin:
        call = websocket_api.require_admin(call)
    return call


def _commands():
    revision = {vol.Optional("expectedRevision"): vol.All(int, vol.Range(min=0))}
    return (
        _command(WS_HTTP_CONNECTIONS_LIST, lambda b, c, m: b.connections_list(), admin=True),
        _command(WS_HTTP_CONNECTIONS_PUT, lambda b, c, m: b.connections_put(m["connection"], m.get("expectedRevision")), {vol.Required("connection"): dict, **revision}, True),
        _command(WS_HTTP_CONNECTIONS_DELETE, lambda b, c, m: b.connections_delete(m["connectionId"], m.get("cascade", False), m.get("expectedRevision")), {vol.Required("connectionId"): str, vol.Optional("cascade"): bool, **revision}, True),
        _command(WS_HTTP_CONNECTIONS_SECRET_SET, lambda b, c, m: b.secret_set(m["connectionId"], m["secret"], m.get("expectedRevision")), {vol.Required("connectionId"): str, vol.Required("secret"): vol.Any(str, None), **revision}, True),
        _command(WS_HTTP_REQUESTS_LIST, lambda b, c, m: b.requests_list(m.get("connectionId")), {vol.Optional("connectionId"): str}, True),
        _command(WS_HTTP_REQUESTS_PUT, lambda b, c, m: b.requests_put(m["request"], m.get("expectedRevision")), {vol.Required("request"): dict, **revision}, True),
        _command(WS_HTTP_REQUESTS_DELETE, lambda b, c, m: b.requests_delete(m["requestId"], m.get("expectedRevision")), {vol.Required("requestId"): str, **revision}, True),
        _command(WS_HTTP_REQUEST_TEST, _test, {vol.Required("requestId"): str, vol.Optional("params"): dict, vol.Optional("body"): object, vol.Optional("confirmWrite"): bool, vol.Optional("file"): dict}, True),
        _command(WS_HTTP_REQUEST_RUN, lambda b, c, m: b.run(c.user, m["requestId"], m.get("params"), m.get("body"), m.get("purpose", "action"), caller=c.refresh_token_id), {vol.Required("requestId"): str, vol.Optional("params"): dict, vol.Optional("body"): object, vol.Optional("purpose"): vol.In(("read", "action"))}),
    )


async def _test(broker, connection, msg):
    file = msg.get("file")
    if file is not None:
        if not isinstance(file, dict) or set(file) - {"contentType", "filename", "base64"} or not {"contentType", "base64"} <= set(file) or not isinstance(file["base64"], str) or not isinstance(file["contentType"], str):
            fail()
        if len(file["base64"]) > 4 * ((HTTP_TEST_UPLOAD_MAX_BYTES + 2) // 3):
            fail("upload_too_large")
        try:
            raw = base64.b64decode(file["base64"], validate=True)
        except (ValueError, TypeError):
            fail()
        if len(raw) > HTTP_TEST_UPLOAD_MAX_BYTES:
            fail("upload_too_large")
        file = (file["contentType"], "upload", raw)
    return await broker.run(connection.user, msg["requestId"], msg.get("params"), msg.get("body"), test=True,
                            confirm=msg.get("confirmWrite", False), file=file, caller=connection.refresh_token_id)


class HttpProxyView(HomeAssistantView):
    url = API_HTTP_PROXY
    name = "api:fenton_home:http_proxy"
    requires_auth = True

    def _error(self, err, user):
        code = err.code
        if not user.is_admin and code in ("address_blocked", "insecure_transport", "redirect_blocked", "secret_required"):
            code = "upstream_unreachable"
        headers = {"Retry-After": "60"} if code in ("rate_limited", "busy") else {}
        data = {"error": code}
        if code == "upstream_status":
            data["status"] = err.status
        return web.json_response(data, status=ERRORS[code][0], headers=headers)

    async def get(self, request, request_id):
        user = request[KEY_HASS_USER]
        if "authSig" in request.query:
            return self._error(BrokerError("forbidden"), user)
        broker = request.app[KEY_HASS].data[DATA_HTTP_BROKER]
        try:
            broker._ready()
            broker._id(request_id)
            broker._rate(broker._image, user)
            req, conn = await broker._access(request_id, user)
            if req["responseType"] != "binary" or req["method"] != "GET":
                fail("use_websocket")
            result = await broker.run(user, request_id, _query_params(request), caller=request.get(KEY_HASS_REFRESH_TOKEN_ID), image=True, rate=False)
            headers = {"ETag": result["etag"], "Cache-Control": f'private, max-age={req["cacheSeconds"]}' if req["cacheSeconds"] else "private, no-cache",
                       "Vary": "Authorization", "X-Content-Type-Options": "nosniff",
                       "Content-Security-Policy": "default-src 'none'; sandbox", "Content-Disposition": "inline",
                       "Referrer-Policy": "no-referrer"}
            if request.headers.get("If-None-Match") == result["etag"]:
                return web.Response(status=304, headers=headers)
            return web.Response(body=result["raw"], content_type=result["contentType"], headers=headers)
        except BrokerError as err:
            return self._error(err, user)

    async def post(self, request, request_id):
        user = request[KEY_HASS_USER]
        if "authSig" in request.query:
            return self._error(BrokerError("forbidden"), user)
        broker = request.app[KEY_HASS].data[DATA_HTTP_BROKER]
        try:
            broker._ready()
            broker._id(request_id)
            broker._rate(broker._upload, user)
            req, conn = await broker._access(request_id, user)
            if req["bodyTemplate"]["type"] != "upload" or req["method"] not in ("POST", "PUT") or not req["allowWrite"]:
                fail("write_not_allowed" if req["method"] not in ("POST", "PUT") or not req["allowWrite"] else "use_websocket")
            file_max = min(req["bodyTemplate"].get("maxBytes", HTTP_UPLOAD_MAX_BYTES), HTTP_UPLOAD_MAX_BYTES)
            if request.content_type == "multipart/form-data":
                outer_max = file_max + HTTP_PARAMS_MAX_BYTES + HTTP_MULTIPART_OVERHEAD_BYTES
                if request.content_length is not None and request.content_length > outer_max:
                    fail("upload_too_large")
                try:
                    reader = await request.multipart()
                    reader._content = CappedStream(request.content, outer_max)
                    part = await reader.next()
                    if part is None or part.name != "params" or part.headers.get("Content-Type", "").split(";")[0] != "application/json":
                        fail("body_invalid")
                    try:
                        raw = await read_capped(part, HTTP_PARAMS_MAX_BYTES)
                    except FramingTooLarge:
                        raise
                    except BodyTooLarge:
                        fail("invalid_params")
                    try:
                        params = json.loads(raw, parse_constant=lambda _: fail("invalid_params"))
                    except (ValueError, UnicodeError):
                        fail("invalid_params")
                    if not isinstance(params, dict):
                        fail("invalid_params")
                    if set(request.query):
                        fail("invalid_params")
                    part = await reader.next()
                    if part is None or part.name != "file":
                        fail("body_invalid")
                    content_type = part.headers.get("Content-Type", "").split(";")[0].lower()
                    if content_type not in req["bodyTemplate"]["contentTypes"]:
                        fail("unsupported_upload")
                    raw = await read_capped(part, file_max)
                    if await reader.next() is not None:
                        fail("body_invalid")
                except (BodyTooLarge, LineTooLong):
                    fail("upload_too_large")
                except (ValueError, ClientPayloadError, BadHttpMessage):
                    fail("body_invalid")
            else:
                if request.content_length is not None and request.content_length > file_max:
                    fail("upload_too_large")
                params = _query_params(request)
                content_type = request.content_type.lower()
                if content_type not in req["bodyTemplate"]["contentTypes"]:
                    fail("unsupported_upload")
                try:
                    raw = await read_capped(request.content, file_max)
                except BodyTooLarge:
                    fail("upload_too_large")
                except (ValueError, ClientPayloadError):
                    fail("body_invalid")
            result = await broker.run(user, request_id, params, file=(content_type, "upload", raw), caller=request.get(KEY_HASS_REFRESH_TOKEN_ID), rate=False)
            return web.json_response(result)
        except BrokerError as err:
            return self._error(err, user)


async def async_setup_http_broker(hass):
    lock = hass.data.setdefault(_SETUP_LOCK, asyncio.Lock())
    async with lock:
        if DATA_HTTP_BROKER in hass.data:
            return
        broker = HttpBroker(hass)
        await broker.async_load()
        hass.data[DATA_HTTP_BROKER] = broker
        for command in _commands():
            websocket_api.async_register_command(hass, command)
        hass.http.register_view(HttpProxyView())
        async def stop(_):
            await broker.async_close()
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)
