"""Pure broker policy: hostile inputs never become authority."""

import base64
import pytest

from fenton_home.const import HTTP_BODY_MAX_BYTES, HTTP_UPLOAD_MAX_BYTES
from fenton_home.http_policy import (
    BrokerError, address_allowed, check_url, connection_view, header_name, identifier, internal_path,
    normalize_connection, normalize_request, normalize_url, redirect_url, referenced_requests, render,
    scrub, secret_values, sniff_image_type, sniff_upload_type, validate_params,
)


def conn(**kw):
    return {"id": "example", "name": "Example", "baseUrl": "https://example.test/base",
            "authType": "none", **kw}


def req(**kw):
    return {"id": "items", "connectionId": "example", "name": "Items", "method": "GET",
            "pathTemplate": "/items", "responseType": "json", **kw}


@pytest.mark.parametrize("value,good", [("abc", True), ("a-b_1", True), ("1abc", False), ("Aabc", False), ("a.b", False), ("", False), ("a"*64, True), ("a"*65, False)])
def test_ids(value, good):
    assert identifier(value) is good


@pytest.mark.parametrize("url", ["https://user@example.test", "https://example.test/%2e%2e/x", "https://example.test/a/../b", "https://127.1", "https://2130706433", "https://0x7f.1", "https://example.test\\evil", "https://[fe80::1%25eth0]", "https://example.test?x=1", "https://example.test/#x", "https://example.test/%2f"])
def test_bad_urls(url):
    with pytest.raises(BrokerError):
        normalize_connection(conn(baseUrl=url, allowPrivateNetwork=True))


def test_normalized_url_and_origin_wipe():
    a, _ = normalize_connection(conn(baseUrl="https://EXAMPLE.test.:443/base/"))
    assert a["baseUrl"] == "https://example.test:443/base"
    b, cleared = normalize_connection(conn(baseUrl="https://example.test:443/other"), {**a, "secret": "sentinel"})
    assert not cleared and b["secret"] == "sentinel"
    _, cleared = normalize_connection(conn(baseUrl="https://example.test:444/other"), {**a, "secret": "sentinel"})
    assert cleared
    _, cleared = normalize_connection(conn(baseUrl="https://example.test/base", allowPrivateNetwork=True), a)
    assert cleared
    with pytest.raises(BrokerError):
        normalize_connection({**conn(), "secret": "sentinel"})


@pytest.mark.parametrize("ip,private", [("0.0.0.0", False), ("169.254.169.254", False), ("100.100.100.200", False), ("172.30.32.2", False), ("192.0.0.1", False), ("198.18.0.1", False), ("192.0.2.1", False), ("224.0.0.1", False), ("255.255.255.255", False), ("::", False), ("fe80::1", False), ("fec0::1", False), ("fd00:ec2::254", False), ("::ffff:169.254.169.254", False), ("64:ff9b::a9fe:a9fe", False), ("2002:a9fe:a9fe::", False), ("2001:0:0:0:0:0:5601:5601", False), ("127.0.0.1", True), ("::1", True), ("::ffff:127.0.0.1", True), ("10.1.1.1", True), ("172.16.1.1", True), ("192.168.1.1", True), ("100.64.0.1", True), ("fc00::1", True)])
def test_ip_policy(ip, private):
    assert not address_allowed(ip)
    assert address_allowed(ip, True) is private


def test_public_ip_and_redirects():
    assert address_allowed("8.8.8.8")
    assert not address_allowed("::ffff:127.0.0.1")
    assert redirect_url("https://example.test/a", "/b?x=1", "https://example.test/") == "https://example.test/b?x=1"
    for target in ("https://evil.test/x", "http://example.test/x", "https://example.test:444/x", "//evil.test/x", "https://example.test/a/%2e%2e"):
        with pytest.raises(BrokerError):
            redirect_url("https://example.test/a", target, "https://example.test/")
    with pytest.raises(BrokerError) as err:
        check_url("http://8.8.8.8", True)
    assert err.value.code == "insecure_transport"


def test_internal_prefix_and_decoding():
    assert internal_path("/api/states") == "/api/states"
    for path in ("/api/FENTON_PUSH/a", "/api/fenton_home", "/api/%66enton_push/x", "/api/a/%2e%2e/b", "/api/a%2fb", "/api/a%5cb", "/api/a/%252e%252e", "/api/hassio", "/not-api"):
        with pytest.raises(BrokerError):
            internal_path(path)


def test_headers_and_secret_wipe():
    for value in ("Host", "Cookie", "Authorization", "Accept-Encoding", "Proxy-Foo", "Sec-Fetch", "X-Hass-Token", "X-Forwarded-For"):
        with pytest.raises(BrokerError):
            header_name(value)
    assert header_name("Authorization", auth=True) == "Authorization"
    old, _ = normalize_connection(conn(headers=[{"name": "X-Token", "value": "sentinel"}]))
    assert connection_view(old)["headers"] == [{"name": "X-Token", "hasValue": True}]
    assert "secret" not in connection_view(old)
    new, _ = normalize_connection(conn(headers=[{"name": "X-Token"}]), old)
    assert new["headers"][0]["value"] == "sentinel"
    new, cleared = normalize_connection(conn(baseUrl="https://other.test", headers=[{"name": "X-Token", "value": "new"}]), old)
    assert cleared and new["headers"][0]["value"] == "new"
    with pytest.raises(BrokerError):
        normalize_connection(conn(baseUrl="https://other.test", headers=[{"name": "X-Token"}]), old)


def test_templates_path_and_params():
    c, _ = normalize_connection(conn())
    r = normalize_request(req(pathTemplate="/items/{part}/{word}", params=[{"name": "part", "type": "path", "required": True}, {"name": "word", "type": "string", "required": True}]), c)
    assert render(r, {"part": "one/two three", "word": "a/b"})[0] == "/items/one/two%20three/a%2Fb"
    for val in ("a/../b", "a//b", "a/./b", "a?b"):
        with pytest.raises(BrokerError):
            validate_params(r, {"part": val, "word": "ok"})
    with pytest.raises(BrokerError):
        normalize_request(req(pathTemplate="/items/{part}tail", params=[{"name": "part", "type": "path", "required": True}]), c)


def test_typed_json_optional_and_headers():
    c, _ = normalize_connection(conn())
    r = normalize_request(req(method="POST", allowWrite=True, params=[{"name": "data", "type": "json", "required": True}, {"name": "opt", "type": "string", "required": False}], bodyTemplate={"type": "json", "value": {"data": {"$param": "data"}}}, queryTemplate=[{"name": "opt", "value": "{opt}"}]), c)
    assert render(r, {"data": [1, 2]})[3] == {"data": [1, 2]}
    assert render(r, {"data": [], "opt": "x"})[1] == [("opt", "x")]
    with pytest.raises(BrokerError):
        render(r, {"data": "x", "other": 1})


@pytest.mark.parametrize("template,method,default", [
    ({"type": "client-json"}, "POST", HTTP_BODY_MAX_BYTES),
    ({"type": "upload", "encoding": "multipart", "contentTypes": ["image/png"]}, "PUT", HTTP_UPLOAD_MAX_BYTES),
    ({"type": "upload", "encoding": "binary", "contentTypes": ["image/png"]}, "POST", HTTP_UPLOAD_MAX_BYTES),
])
def test_body_max_bytes_defaults_are_concrete(template, method, default):
    c, _ = normalize_connection(conn())
    result = normalize_request(req(method=method, allowWrite=True, bodyTemplate=template), c)
    assert result["bodyTemplate"]["maxBytes"] == default
    assert "maxBytes" not in template
    assert normalize_request(result, c)["bodyTemplate"]["maxBytes"] == default
    explicit = normalize_request(req(method=method, allowWrite=True, bodyTemplate={**template, "maxBytes": 1024}), c)
    assert explicit["bodyTemplate"]["maxBytes"] == 1024
    for invalid in (0, default + 1):
        with pytest.raises(BrokerError):
            normalize_request(req(method=method, allowWrite=True, bodyTemplate={**template, "maxBytes": invalid}), c)


def test_magic_scrub_and_walker():
    assert sniff_image_type(b"GIF89a") == "image/gif"
    assert sniff_image_type(b"<svg") is None
    assert sniff_upload_type(b"plain", "text/plain") == "text/plain"
    assert sniff_upload_type(b"x\x00", "text/plain") is None
    secrets = secret_values({"secret": "sensitive", "headers": [{"value": "abcdefgh"}]})
    assert scrub({"sensitive": "x sensitive abcdefgh"}, secrets) == {"[redacted]": "x [redacted] [redacted]"}
    assert scrub("short", secret_values({"secret": "short"})) == "short"
    assert scrub(base64.b64encode(b"sensitive").decode(), secrets) == "[redacted]"
    envelope = {"document": {"dataSources": [{"type": "http-request", "requestId": "one"}],
                             "pages": [{"type": "literal", "value": {"type": "http-request", "requestId": "hidden"}}, {"type": "component-ref", "values": {"whole": {"type": "http-request", "requestId": "two"}}}]}}
    assert referenced_requests(envelope) == {"one", "two"}
