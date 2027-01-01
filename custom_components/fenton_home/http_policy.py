"""Pure HTTP broker policy. No Home Assistant or network imports."""

from __future__ import annotations

import base64
import copy
import ipaddress
import json
import math
import re
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from .const import HTTP_BODY_MAX_BYTES, HTTP_PARAMS_MAX_BYTES, HTTP_RESPONSE_BYTES, HTTP_TIMEOUT_MS, HTTP_UPLOAD_MAX_BYTES

ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
PARAM = re.compile(r"^[a-z][A-Za-z0-9_]{0,63}$")
HEADER = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
DNS = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
AUTH = {"none", "bearer", "api-key-header", "api-key-query", "basic", "ha-internal"}
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
TYPES = {"string", "integer", "number", "boolean", "path", "json"}
MIMES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic",
         "image/gif": "gif", "application/pdf": "pdf", "text/plain": "txt"}
IMAGES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/gif"}
ALLOW_HEADERS = {"retry-after", "x-total-count", "x-request-id", "ratelimit-remaining"}
FORBIDDEN = {"host", "content-length", "transfer-encoding", "connection", "keep-alive", "upgrade", "te", "trailer",
             "expect", "cookie", "accept-encoding", "forwarded", "x-real-ip", "x-remote-user", "x-supervisor-token"}
PREFIXES = ("proxy-", "sec-", "x-forwarded-", "x-ingress-", "x-hass-")
BLOCKED_PATHS = ("/api/fenton_home", "/api/fenton_push", "/api/hassio", "/api/hassio_ingress",
                 "/api/websocket", "/api/stream", "/api/mcp", "/api/webhook", "/api/config", "/api/template")


class BrokerError(Exception):
    """A fixed, safe error code; never includes input or exception text."""

    def __init__(self, code, *, status=None, field=None):
        super().__init__(code)
        self.code, self.status, self.field = code, status, field


ERRORS = {
    "invalid_format": (400, "Invalid format"), "invalid_params": (400, "Invalid parameters"),
    "body_invalid": (400, "Invalid body"),
    "request_unavailable": (404, "Request unavailable"), "not_found": (404, "Not found"),
    "not_published": (404, "Not published"), "forbidden": (403, "Forbidden"),
    "write_not_allowed": (403, "Write not allowed"), "confirm_write_required": (400, "Write confirmation required"),
    "secret_required": (409, "Secret required"), "in_use": (409, "Connection in use"),
    "conflict": (409, "Revision conflict"), "use_http_proxy": (400, "Use the HTTP proxy"),
    "use_websocket": (400, "Use the websocket"), "address_blocked": (502, "Address blocked"),
    "insecure_transport": (502, "Insecure transport"), "redirect_blocked": (502, "Redirect blocked"),
    "upstream_timeout": (504, "Upstream timeout"), "upstream_unreachable": (502, "Upstream unreachable"),
    "upstream_status": (502, "Upstream status"), "response_too_large": (502, "Response too large"),
    "unsupported_content": (502, "Unsupported content"), "upload_too_large": (413, "Upload too large"),
    "unsupported_upload": (415, "Unsupported upload"), "rate_limited": (429, "Rate limited"),
    "busy": (503, "Broker busy"), "storage_unavailable": (503, "Storage unavailable"),
}


def fail(code="invalid_format", field=None):
    raise BrokerError(code, field=field)


def identifier(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def _keys(value, allowed, required=()):
    if not isinstance(value, dict) or not set(value) <= set(allowed) or not set(required) <= set(value):
        fail()


def _text(value, minimum=1, maximum=80):
    if not isinstance(value, str) or not minimum <= len(value) <= maximum or not value.isprintable() and value != "":
        fail()
    return value


def _bool(value):
    if type(value) is not bool:
        fail()
    return value


def _int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        fail()
    return value


def _json(value, limit=HTTP_BODY_MAX_BYTES):
    try:
        if len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()) > limit:
            fail()
        def depth(item, n=0):
            if n > 64:
                fail()
            if isinstance(item, dict):
                if not all(isinstance(k, str) for k in item):
                    fail()
                for val in item.values():
                    depth(val, n + 1)
            elif isinstance(item, list):
                for val in item:
                    depth(val, n + 1)
            elif not isinstance(item, (str, int, float, bool, type(None))):
                fail()
        depth(value)
    except (ValueError, TypeError, RecursionError, UnicodeError):
        fail()
    return value


def header_name(value, auth=False):
    if not isinstance(value, str) or len(value) > 128 or not HEADER.fullmatch(value):
        fail()
    lower = value.lower()
    if lower in FORBIDDEN or lower.startswith(PREFIXES) or (lower == "authorization" and not auth):
        fail()
    return value


def header_value(value, maximum=4096):
    if not isinstance(value, str) or len(value) > maximum or any(ord(c) < 32 and c != 9 or 127 <= ord(c) < 160 for c in value):
        fail()
    return value


def _entries(value, maximum, *, headers=False, optional=False):
    if not isinstance(value, list) or len(value) > maximum:
        fail()
    seen = set()
    for item in value:
        _keys(item, ("name", "value"), ("name",) if optional else ("name", "value"))
        name = item["name"]
        if headers:
            header_name(name)
        else:
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name):
                fail()
        key = name.lower() if headers else name
        if key in seen:
            fail()
        seen.add(key)
        if "value" in item:
            header_value(item["value"]) if headers else _text(item["value"], 0, 4096)
    return value


def _decoded_path(path, *, rendered=False):
    if not isinstance(path, str) or not path.startswith("/") or "//" in path or "\\" in path or any(ord(c) <= 32 or ord(c) == 127 for c in path):
        fail()
    for _ in range(4):
        decoded = unquote(path)
        if decoded == path:
            break
        if "\\" in decoded or (not rendered and re.search(r"%2f|%5c", path, re.I)) or any(ord(c) < (33 if not rendered else 32) or ord(c) == 127 for c in decoded):
            fail()
        path = decoded
    if "%" in path and re.search(r"%(?:25(?:2e|2f|5c)|2e|2f|5c)", path, re.I):
        fail()
    if (not rendered and "//" in path) or any(segment in (".", "..") for segment in path.split("/")):
        fail()
    return path


def internal_path(path):
    decoded = _decoded_path(path, rendered=False).lower()
    if re.search(r"%2f|%5c", path, re.I):
        fail()
    if not decoded.startswith("/api/") or any(decoded.startswith(p) for p in BLOCKED_PATHS):
        fail()
    return path


def _literal_host(host):
    if not host or "%" in host or ":" in host:
        try:
            return str(ipaddress.ip_address(host))
        except ValueError:
            fail()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        if re.fullmatch(r"[0-9.]+", host) or re.search(r"0x[0-9a-f]+", host, re.I):
            fail()
    host = host.encode("idna").decode("ascii").lower()
    if len(host) > 253 or not all(DNS.fullmatch(label) for label in host.split(".")):
        fail()
    return host


def normalize_url(value, *, redirect=False, query=False):
    if not isinstance(value, str) or len(value) > 2048 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value:
        fail("redirect_blocked" if redirect else "invalid_format")
    try:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.username is not None or parts.password is not None or parts.fragment or (parts.query and not (redirect or query)):
            fail("redirect_blocked" if redirect else "invalid_format")
        raw = parts.netloc
        if "@" in raw or "%" in raw or raw.startswith("[") and ("]" not in raw or raw[raw.index("]")+1:] and not raw[raw.index("]")+1:].startswith(":")):
            fail()
        bracket = raw.startswith("[")
        if bracket:
            host = raw[1:raw.index("]")]
            if ":" not in host:
                fail()
            suffix = raw[raw.index("]")+1:]
            port = suffix[1:] if suffix else None
        else:
            if raw.count(":") > 1:
                fail()
            host, sep, port = raw.partition(":")
            if not sep:
                port = None
        if not host or (port is not None and (not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535)):
            fail()
        if host.endswith("."):
            host = host[:-1]
        if bracket:
            host = str(ipaddress.IPv6Address(host))
        else:
            host = _literal_host(host)
        if parts.path:
            _decoded_path(parts.path, rendered=query and not redirect)
        netloc = f"[{host}]" if ":" in host else host
        if port is not None:
            netloc += f":{int(port)}"
        return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/") if not redirect else parts.path, parts.query, ""))
    except (ValueError, UnicodeError):
        fail("redirect_blocked" if redirect else "invalid_format")


def origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def _ip(value):
    try:
        ip = ipaddress.ip_address(value)
    except (ValueError, TypeError):
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if int(ip) >> 32 == 0 and int(ip) != 0 and int(ip) != 1:
            return ipaddress.IPv4Address(int(ip) & 0xffffffff)
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            return ipaddress.IPv4Address(int(ip) & 0xffffffff)
        if ip in ipaddress.ip_network("2002::/16"):
            return ipaddress.IPv4Address((int(ip) >> 80) & 0xffffffff)
        if ip in ipaddress.ip_network("2001::/32"):
            return ipaddress.IPv4Address((~int(ip)) & 0xffffffff)
    return ip


V4_ALWAYS = ("0.0.0.0/8", "169.254.0.0/16", "224.0.0.0/4", "240.0.0.0/4", "192.0.0.0/24",
             "198.18.0.0/15", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24",
             "172.30.32.2/32", "100.100.100.200/32", "192.88.99.0/24")
V6_ALWAYS = ("::/128", "fe80::/10", "fec0::/10", "ff00::/8", "fd00:ec2::254/128",
             "2001:db8::/32", "2001:2::/48", "2001:10::/28", "3fff::/20")
V4_PRIVATE = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
V6_PRIVATE = ("::1/128", "fc00::/7")


def _in(ip, ranges):
    return any(ip.version == net.version and ip in net for net in map(ipaddress.ip_network, ranges))


def address_allowed(value, allow_private=False):
    ip = _ip(value)
    if ip is None or _in(ip, V4_ALWAYS + V6_ALWAYS):
        return False
    if _in(ip, V4_PRIVATE + V6_PRIVATE):
        return allow_private
    return ip.is_global


def is_private(value):
    ip = _ip(value)
    return ip is not None and _in(ip, V4_PRIVATE + V6_PRIVATE)


def check_url(url, allow_private, *, internal=False, redirect=False):
    try:
        parts = urlsplit(normalize_url(url, redirect=redirect, query=True))
    except BrokerError:
        if redirect:
            fail("redirect_blocked")
        raise
    if parts.hostname in ("supervisor", "hassio"):
        fail("address_blocked")
    ip = _ip(parts.hostname)
    if ip is not None and not internal and not address_allowed(parts.hostname, allow_private):
        fail("address_blocked")
    if parts.scheme == "http" and not allow_private and not internal:
        fail("insecure_transport")
    if parts.scheme == "http" and ip is not None and not internal and not is_private(parts.hostname):
        fail("insecure_transport")
    return parts


def same_origin(old, new):
    return origin(old) == origin(new)


def redirect_url(current, location, original):
    if not isinstance(location, str) or not location or any(ord(c) < 32 or ord(c) == 127 for c in location) or "\\" in location:
        fail("redirect_blocked")
    try:
        joined = urljoin(current, location)
        checked = normalize_url(joined, redirect=True)
        if not same_origin(original, checked):
            fail("redirect_blocked")
        return checked
    except (ValueError, UnicodeError):
        fail("redirect_blocked")


def connection_view(connection):
    result = {k: copy.deepcopy(v) for k, v in connection.items() if k not in ("secret", "headers")}
    result["hasSecret"] = bool(connection.get("secret"))
    result["headers"] = [{"name": h["name"], "hasValue": True} for h in connection.get("headers", [])]
    return result


def normalize_connection(value, previous=None):
    _keys(value, ("id", "name", "baseUrl", "authType", "authHeaderName", "authQueryParam", "authUsername",
                  "headers", "allowPrivateNetwork", "timeoutMs", "maxResponseBytes"),
          ("id", "name", "baseUrl", "authType"))
    if not identifier(value["id"]):
        fail()
    _text(value["name"])
    auth = value["authType"]
    if not isinstance(auth, str) or auth not in AUTH:
        fail()
    if auth == "ha-internal":
        if value["baseUrl"] is not None:
            fail()
    else:
        if value["baseUrl"] is None:
            fail()
        value = {**value, "baseUrl": normalize_url(value["baseUrl"])}
    for field, expected in (("authHeaderName", "api-key-header"), ("authQueryParam", "api-key-query"), ("authUsername", "basic")):
        if auth != expected and value.get(field) is not None:
            fail()
        if auth == expected and not value.get(field):
            fail()
    if auth == "api-key-header":
        header_name(value["authHeaderName"], auth=True)
        if len(value["authHeaderName"]) > 64:
            fail()
    if auth == "api-key-query" and (not isinstance(value["authQueryParam"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value["authQueryParam"])):
        fail()
    if auth == "basic" and (not isinstance(value["authUsername"], str) or not 1 <= len(value["authUsername"]) <= 128 or ":" in value["authUsername"] or any(ord(c) < 32 or ord(c) == 127 for c in value["authUsername"])):
        fail()
    headers = _entries(value.get("headers", []), 16, headers=True, optional=True)
    private = _bool(value.get("allowPrivateNetwork", False))
    if value["baseUrl"] is not None and urlsplit(value["baseUrl"]).scheme == "http" and not private:
        fail()
    old = previous or {}
    changed = bool(old and (origin(old["baseUrl"]) != origin(value["baseUrl"]) if old["baseUrl"] and value["baseUrl"] else old["baseUrl"] != value["baseUrl"]))
    changed = changed or bool(old and (old["authType"] != auth or (not old.get("allowPrivateNetwork", False) and private)))
    old_headers = {h["name"].lower(): h for h in old.get("headers", [])}
    merged = []
    for h in headers:
        if "value" in h:
            merged.append(dict(h))
        elif not changed and h["name"].lower() in old_headers:
            merged.append({"name": h["name"], "value": old_headers[h["name"].lower()]["value"]})
        else:
            fail()
    if any(h["name"].lower() == (value.get("authHeaderName") or "").lower() for h in merged):
        fail()
    out = {"id": value["id"], "name": value["name"], "baseUrl": value["baseUrl"], "authType": auth,
           "authHeaderName": value.get("authHeaderName"), "authQueryParam": value.get("authQueryParam"),
           "authUsername": value.get("authUsername"), "secret": None if changed else old.get("secret"),
           "headers": merged, "allowPrivateNetwork": private, "timeoutMs": _int(value.get("timeoutMs", 10000), *HTTP_TIMEOUT_MS),
           "maxResponseBytes": _int(value.get("maxResponseBytes", 1048576), *HTTP_RESPONSE_BYTES)}
    return out, changed


def _placeholders(value):
    found = set()
    if not isinstance(value, str):
        fail()
    i = 0
    while i < len(value):
        if value[i:i+2] in ("{{", "}}"):
            i += 2
        elif value[i] == "{":
            end = value.find("}", i + 1)
            if end < 0 or not PARAM.fullmatch(value[i+1:end]):
                fail()
            found.add(value[i+1:end])
            i = end + 1
        elif value[i] == "}":
            fail()
        else:
            i += 1
    return found


def _render(value, params):
    out = []
    i = 0
    while i < len(value):
        if value[i:i+2] in ("{{", "}}"):
            out.append(value[i]); i += 2
        elif value[i] == "{":
            end = value.index("}", i + 1)
            name = value[i+1:end]
            if name not in params:
                return None
            out.append(str(params[name]).lower() if type(params[name]) is bool else str(params[name]))
            i = end + 1
        else:
            out.append(value[i]); i += 1
    return "".join(out)


def _body_placeholders(value):
    if isinstance(value, dict):
        if "$param" in value:
            if set(value) != {"$param"} or not isinstance(value["$param"], str) or not PARAM.fullmatch(value["$param"]):
                fail()
            return {value["$param"]}
        return set().union(*(_body_placeholders(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_body_placeholders(v) for v in value)) if value else set()
    return set()


def normalize_request(value, connection):
    _keys(value, ("id", "connectionId", "name", "method", "params", "pathTemplate", "queryTemplate", "headersTemplate",
                  "bodyTemplate", "responseType", "access", "allowWrite", "cacheSeconds"),
          ("id", "connectionId", "name", "method", "pathTemplate", "responseType"))
    if not identifier(value["id"]) or not identifier(value["connectionId"]) or value["connectionId"] != connection["id"]:
        fail()
    _text(value["name"])
    method = value["method"]
    if not isinstance(method, str) or method not in METHODS:
        fail()
    params = value.get("params", [])
    if not isinstance(params, list) or len(params) > 16:
        fail()
    declarations = {}
    for p in params:
        _keys(p, ("name", "type", "required", "maxLength", "enum", "min", "max"), ("name", "type", "required"))
        if not isinstance(p["name"], str) or not PARAM.fullmatch(p["name"]) or p["name"] in declarations or not isinstance(p["type"], str) or p["type"] not in TYPES:
            fail()
        _bool(p["required"])
        if "maxLength" in p and (p["type"] not in ("string", "path") or _int(p["maxLength"], 1, 2000) is None):
            fail()
        if "enum" in p and (p["type"] != "string" or not isinstance(p["enum"], list) or not 1 <= len(p["enum"]) <= 32 or not all(isinstance(x, str) for x in p["enum"])):
            fail()
        if "min" in p or "max" in p:
            if p["type"] not in ("integer", "number") or any(type(p[x]) not in (int, float) or not math.isfinite(p[x]) for x in ("min", "max") if x in p):
                fail()
            if "min" in p and "max" in p and p["min"] > p["max"]:
                fail()
        declarations[p["name"]] = p
    path = value["pathTemplate"]
    if not isinstance(path, str) or len(path) > 2048 or not path.startswith("/") or "//" in path or any(x in path for x in ("?", "#", "\\")):
        fail()
    _decoded_path(path)
    if connection["authType"] == "ha-internal":
        internal_path(path)
    used = _placeholders(path)
    for m in re.finditer(r"\{([^{}]+)\}", path):
        name = m.group(1)
        if name in declarations and declarations[name]["type"] == "path" and (m.start() == 0 or path[m.start()-1] != "/" or m.end() != len(path) and path[m.end()] != "/"):
            fail()
        if name in declarations and declarations[name]["type"] == "json":
            fail()
    query = _entries(value.get("queryTemplate", []), 32)
    headers = _entries(value.get("headersTemplate", []), 16, headers=True)
    for entry in query:
        if entry["name"] == connection.get("authQueryParam"):
            fail()
        used |= _placeholders(entry["value"])
    for entry in headers:
        if entry["name"].lower() == (connection.get("authHeaderName") or "").lower() or entry["name"].lower() in {h["name"].lower() for h in connection.get("headers", [])}:
            fail()
        used |= _placeholders(entry["value"])
    for entry in query + headers:
        for name in _placeholders(entry["value"]):
            if name in declarations and declarations[name]["type"] == "json":
                fail()
    body = value.get("bodyTemplate", {"type": "none"})
    if not isinstance(body, dict) or not isinstance(body.get("type"), str):
        fail()
    kind = body["type"]
    if kind == "none":
        _keys(body, ("type",), ("type",))
    elif kind == "json":
        _keys(body, ("type", "value"), ("type", "value"))
        _json(body["value"])
        used |= _body_placeholders(body["value"])
    elif kind == "form":
        _keys(body, ("type", "fields"), ("type", "fields"))
        for entry in _entries(body["fields"], 32):
            used |= _placeholders(entry["value"])
    elif kind == "client-json":
        _keys(body, ("type", "maxBytes"), ("type",))
        body = {**body, "maxBytes": _int(body.get("maxBytes", HTTP_BODY_MAX_BYTES), 1, HTTP_BODY_MAX_BYTES)}
    elif kind == "upload":
        _keys(body, ("type", "encoding", "fileField", "fields", "contentTypes", "maxBytes"), ("type", "encoding", "contentTypes"))
        if method not in ("POST", "PUT") or body["encoding"] not in ("multipart", "binary"):
            fail()
        if body["encoding"] == "multipart":
            body = {**body, "fileField": body.get("fileField", "file")}
            if not isinstance(body["fileField"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", body["fileField"]):
                fail()
        if body["encoding"] == "binary" and ("fileField" in body or "fields" in body):
            fail()
        if not isinstance(body["contentTypes"], list) or not 1 <= len(body["contentTypes"]) <= len(MIMES) or not all(x in MIMES for x in body["contentTypes"]) or len(set(body["contentTypes"])) != len(body["contentTypes"]):
            fail()
        body = {**body, "maxBytes": _int(body.get("maxBytes", HTTP_UPLOAD_MAX_BYTES), 1, HTTP_UPLOAD_MAX_BYTES)}
        for entry in _entries(body.get("fields", []), 32):
            used |= _placeholders(entry["value"])
    else:
        fail()
    if method == "GET" and kind != "none":
        fail()
    if used != set(declarations):
        fail()
    response = value["responseType"]
    if not isinstance(response, str) or response not in ("json", "text", "binary") or response == "binary" and method != "GET":
        fail()
    if connection["authType"] == "ha-internal" and (response == "binary" or kind == "upload"):
        fail()
    access = value.get("access", "authenticated")
    if not isinstance(access, str) or access not in ("authenticated", "admin"):
        fail()
    allow = _bool(value.get("allowWrite", False))
    if method == "GET" and allow:
        fail()
    cache = _int(value.get("cacheSeconds", 0), 0, 86400)
    if cache and (method != "GET" or response != "binary"):
        fail()
    return {"id": value["id"], "connectionId": value["connectionId"], "name": value["name"], "method": method,
            "params": params, "pathTemplate": path, "queryTemplate": query, "headersTemplate": headers,
            "bodyTemplate": body, "responseType": response, "access": access, "allowWrite": allow, "cacheSeconds": cache}


def validate_params(request, params):
    if not isinstance(params, dict) or len(params) > 16:
        fail("invalid_params")
    try:
        _json(params, HTTP_PARAMS_MAX_BYTES)
    except BrokerError:
        fail("invalid_params")
    declarations = {p["name"]: p for p in request.get("params", [])}
    if set(params) - set(declarations):
        fail("invalid_params")
    outside_body = _placeholders(request.get("pathTemplate", ""))
    for entry in request.get("queryTemplate", []) + request.get("headersTemplate", []):
        outside_body |= _placeholders(entry["value"])
    for name, p in declarations.items():
        if name not in params:
            if p["required"]:
                fail("invalid_params")
            continue
        val, kind = params[name], p["type"]
        if kind == "string" and (not isinstance(val, str) or len(val) > p.get("maxLength", 200) or p.get("enum") and val not in p["enum"]):
            fail("invalid_params")
        if kind in ("string", "path") and (not isinstance(val, str) or any((ord(c) < 32 and (kind == "path" or name in outside_body or c not in "\n\t")) or ord(c) == 127 for c in val)):
            fail("invalid_params")
        if kind == "path":
            if len(val) > p.get("maxLength", 2000) or not 1 <= len(val.split("/")) <= 8 or any(s in ("", ".", "..") or any(c in s for c in ("?", "#", "\\")) for s in val.split("/")):
                fail("invalid_params")
            for segment in val.split("/"):
                decoded = segment
                for _ in range(4):
                    if decoded in (".", "..") or re.search(r"%2f|%5c", decoded, re.I):
                        fail("invalid_params")
                    next_value = unquote(decoded)
                    if next_value == decoded:
                        break
                    decoded = next_value
                if decoded in (".", "..") or "/" in decoded or "\\" in decoded:
                    fail("invalid_params")
        if kind == "integer" and type(val) is not int or kind == "number" and (type(val) not in (int, float) or not math.isfinite(val)):
            fail("invalid_params")
        if kind == "boolean" and type(val) is not bool:
            fail("invalid_params")
        if kind == "json":
            _json(val, 32 * 1024)
            if not isinstance(val, (dict, list, str, int, float, bool, type(None))):
                fail("invalid_params")
            def depth(item, n=0):
                if n > 16:
                    fail("invalid_params")
                if isinstance(item, (dict, list)):
                    for child in (item.values() if isinstance(item, dict) else item):
                        depth(child, n + 1)
            depth(val)
        if kind in ("integer", "number") and (("min" in p and val < p["min"]) or ("max" in p and val > p["max"])):
            fail("invalid_params")
    return params


def _path_param(name, value, request):
    p = next(x for x in request["params"] if x["name"] == name)
    if p["type"] == "path":
        return "/".join(quote(segment, safe="") for segment in value.split("/"))
    if p["type"] == "string":
        return quote(value, safe="")
    return quote(str(value).lower() if type(value) is bool else str(value), safe="")


def render_path(request, params):
    path = request["pathTemplate"]
    found = _placeholders(path)
    for name in found:
        if name not in params:
            fail("invalid_params")
        path = re.sub(r"(?<!\{)\{" + name + r"\}(?!\})", lambda _: _path_param(name, params[name], request), path)
    path = path.replace("{{", "{").replace("}}", "}")
    _decoded_path(path, rendered=True)
    return path


def _render_value(value, params):
    if isinstance(value, dict):
        if set(value) == {"$param"}:
            return params.get(value["$param"])
        return {k: v for k, item in value.items() if (v := _render_value(item, params)) is not None}
    if isinstance(value, list):
        return [_render_value(v, params) for v in value]
    return value


def render(request, params, body=None):
    params = validate_params(request, params)
    path = render_path(request, params)
    query = [(x["name"], value) for x in request.get("queryTemplate", []) if (value := _render(x["value"], params)) is not None]
    headers = {}
    for x in request.get("headersTemplate", []):
        value = _render(x["value"], params)
        if value is not None:
            headers[x["name"]] = header_value(value)
    if len(urlencode(query).encode()) > 2048:
        fail("invalid_params")
    template = request.get("bodyTemplate", {"type": "none"})
    kind = template["type"]
    if kind != "client-json" and body is not None:
        fail("invalid_params")
    if kind == "client-json" and body is not None:
        _json(body, template.get("maxBytes", HTTP_BODY_MAX_BYTES))
    if kind == "json":
        body = _render_value(template["value"], params)
    if kind == "form":
        body = [(x["name"], value) for x in template["fields"] if (value := _render(x["value"], params)) is not None]
        if len(urlencode(body).encode()) > HTTP_BODY_MAX_BYTES:
            fail("invalid_params")
    if kind == "json" or kind == "client-json" and body is not None:
        _json(body)
    return path, query, headers, body


def sniff_image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and b"avif" not in data[8:32] and b"avis" not in data[8:32] and (data[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1") or b"heic" in data[8:32]):
        return "image/heic"
    return None


def sniff_upload_type(data, declared):
    detected = sniff_image_type(data)
    if data.startswith(b"%PDF-"):
        detected = "application/pdf"
    if declared == "text/plain":
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if b"\x00" not in data:
            return "text/plain"
    return detected if detected == declared else None


def referenced_requests(envelope):
    found = set()
    stack = [envelope.get("document") if isinstance(envelope, dict) else None]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            if value.get("type") == "literal":
                continue
            if value.get("type") == "http-request" and identifier(value.get("requestId")):
                found.add(value["requestId"])
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return frozenset(found)


def scrub(value, secrets):
    variants = set()
    for secret in secrets:
        if not isinstance(secret, str) or not secret:
            continue
        variants.update((secret, quote(secret, safe=""), quote(secret, safe="").lower(),
                         base64.b64encode(secret.encode()).decode(), base64.urlsafe_b64encode(secret.encode()).decode().rstrip("=")))
    if not variants:
        return value
    variants = sorted(variants, key=len, reverse=True)
    def text(item):
        for variant in variants:
            item = item.replace(variant, "[redacted]")
        return item
    def walk(item):
        if isinstance(item, str):
            return text(item)
        if isinstance(item, list):
            return [walk(v) for v in item]
        if isinstance(item, dict):
            return {text(k): walk(v) for k, v in item.items()}
        return item
    return walk(value)


def secret_values(connection, token=None):
    values = []
    secret = connection.get("secret")
    if secret and len(secret) >= 6:
        values.append(secret)
    for h in connection.get("headers", []):
        if len(h.get("value", "")) >= 8:
            values.append(h["value"])
    if token and len(token) >= 6:
        values.append(token)
    if connection.get("authType") == "basic" and secret:
        encoded = base64.b64encode(f'{connection["authUsername"]}:{secret}'.encode()).decode()
        if len(encoded) >= 8:
            values.append(encoded)
    if connection.get("authType") == "bearer" and secret and len("Bearer " + secret) >= 8:
        values.append("Bearer " + secret)
    return values
