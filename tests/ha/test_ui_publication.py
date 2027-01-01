"""``fenton_home/ui_publication/*`` and ``/api/fenton_home/ui_assets/{sha256}``: auth, validation, revisions,
compatibility, history, rollback, assets and subscribers."""

from __future__ import annotations

import hashlib
import json
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.fenton_home.const import (
    DOMAIN,
    UI_ASSET_DIR,
    UI_ASSET_MAX_BYTES,
    UI_PUBLICATION_HISTORY,
    UI_PUBLICATION_MAX_ENVELOPE_BYTES,
    WS_UI_PUBLICATION_GET,
    WS_UI_PUBLICATION_PUBLISH,
    WS_UI_PUBLICATION_ROLLBACK,
    WS_UI_PUBLICATION_SUBSCRIBE,
)
from custom_components.fenton_home.ui_publication import canonical_json, get as publication

PUBLISH, GET, ROLLBACK, SUBSCRIBE = (WS_UI_PUBLICATION_PUBLISH, WS_UI_PUBLICATION_GET,
                                     WS_UI_PUBLICATION_ROLLBACK, WS_UI_PUBLICATION_SUBSCRIBE)
PNG = b"\x89PNG\r\n\x1a\n" + b"pixels" * 20
PNG_SHA = hashlib.sha256(PNG).hexdigest()
OTHER = b"\xff\xd8\xff" + b"jpeg" * 20
OTHER_SHA = hashlib.sha256(OTHER).hexdigest()
KEY = "fenton_home.ui_publication"
A, B, C = "sh.page@1", "sh.grid@1", "sh.vacuum@1"


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    """Each test gets its own configuration folder, so stores and asset files never leak between tests."""
    hass.config.config_dir = str(tmp_path)
    return tmp_path


def envelope(label: str = "one", capabilities: list[str] | None = None, assets: tuple[str, ...] = ()) -> dict[str, Any]:
    """An envelope shaped like the app's publication; the contents only matter to the app."""
    document = {"label": label, "assets": [{"id": f"asset-{sha[:4]}", "sha256": sha} for sha in assets]}
    manifest = hashlib.sha256(json.dumps(document["assets"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"envelopeVersion": "2", "capabilities": capabilities if capabilities is not None else [A],
            "assetManifestSha256": manifest, "document": document,
            "documentSha256": hashlib.sha256(label.encode()).hexdigest()}


async def start(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "websocket_api", {})
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()


_PENDING: dict[int, list[dict[str, Any]]] = {}


async def call(ws, msg_id: int, type_: str, **payload: Any) -> dict[str, Any]:
    """Send a command and return its answer; events that arrive first (a subscription on the same socket hears a
    publish before the publisher gets its result) wait for ``next_event``."""
    await ws.send_json({"id": msg_id, "type": type_, **payload})
    while True:
        message = await ws.receive_json()
        if message["type"] == "event":
            _PENDING.setdefault(id(ws), []).append(message)
        else:
            return message


async def next_event(ws) -> dict[str, Any]:
    """The next subscription event on ``ws``."""
    if _PENDING.get(id(ws)):
        return _PENDING[id(ws)].pop(0)
    message = await ws.receive_json()
    assert message["type"] == "event", message
    return message


async def publish(ws, msg_id: int, body: dict[str, Any]) -> dict[str, Any]:
    answer = await call(ws, msg_id, PUBLISH, envelope=body)
    assert answer["success"] is True, answer
    return answer["result"]


async def upload(client, body: bytes = PNG, content_type: str = "image/png", sha: str | None = None):
    return await client.post(f"/api/fenton_home/ui_assets/{sha or hashlib.sha256(body).hexdigest()}",
                             data=body, headers={"Content-Type": content_type})


# MARK: - Auth and roles

async def test_a_connection_needs_a_token(hass: HomeAssistant, hass_client_no_auth) -> None:
    from .conftest import close_unauthenticated
    await start(hass)
    client = await hass_client_no_auth()
    ws = await client.ws_connect("/api/websocket")
    assert (await ws.receive_json())["type"] == "auth_required"
    await ws.send_json({"id": 1, "type": SUBSCRIBE, "capabilities": []})
    assert (await ws.receive_json())["type"] == "auth_invalid"
    await close_unauthenticated(ws, client, hass)


async def test_publish_get_and_rollback_are_admin_only(hass: HomeAssistant, hass_ws_client,
                                                       hass_read_only_access_token) -> None:
    await start(hass)
    ws = await hass_ws_client(access_token=hass_read_only_access_token)
    for index, (type_, payload) in enumerate(((PUBLISH, {"envelope": envelope()}), (GET, {}),
                                              (ROLLBACK, {"revision": 1})), start=1):
        answer = await call(ws, index, type_, **payload)
        assert answer["success"] is False and answer["error"]["code"] == "unauthorized"
    assert publication(hass).data["current"] is None


async def test_a_non_admin_user_can_subscribe(hass: HomeAssistant, hass_ws_client, hass_admin_user,
                                              hass_read_only_access_token) -> None:
    await start(hass)
    admin = await hass_ws_client()
    await publish(admin, 1, envelope())
    ws = await hass_ws_client(access_token=hass_read_only_access_token)
    assert (await call(ws, 1, SUBSCRIBE, capabilities=[A]))["success"] is True
    assert (await next_event(ws))["event"]["state"] == "published"


# MARK: - Publish validation

async def test_publish_assigns_epoch_and_a_rising_revision(hass: HomeAssistant, hass_ws_client, hass_admin_user) -> None:
    await start(hass)
    ws = await hass_ws_client()
    first = await publish(ws, 1, envelope("one"))
    second = await publish(ws, 2, envelope("two"))
    assert first["epoch"] == second["epoch"] == publication(hass).epoch
    assert (first["revision"], second["revision"]) == (1, 2)
    expected = hashlib.sha256(canonical_json(envelope("one")).encode()).hexdigest()
    assert first["envelopeSha256"] == expected and len(expected) == 64
    entry = publication(hass).data["history"][0]
    assert entry["publishedBy"] == hass_admin_user.id and entry["capabilities"] == [A]
    assert entry["publishedAt"].endswith("+00:00")


async def test_the_epoch_survives_a_reload_of_the_store(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    result = await publish(ws, 1, envelope())
    from custom_components.fenton_home.ui_publication import UIPublication

    again = UIPublication(hass)
    await again.async_load()
    assert again.epoch == result["epoch"] and again.data["current"]["revision"] == 1


async def test_an_unreadable_store_starts_a_new_epoch(hass: HomeAssistant, hass_storage) -> None:
    hass_storage[KEY] = {"version": 1, "minor_version": 1, "key": KEY, "data": {"epoch": 7}}
    await start(hass)
    assert publication(hass).data["current"] is None and isinstance(publication(hass).epoch, str)
    assert hass_storage[KEY]["data"]["epoch"] == publication(hass).epoch  # saved


async def test_a_saved_store_is_read_back(hass: HomeAssistant, hass_storage) -> None:
    data = {"epoch": "e-1", "revision": 4, "current": None, "history": [], "assets": {}}
    hass_storage[KEY] = {"version": 1, "minor_version": 1, "key": KEY, "data": data}
    await start(hass)
    assert publication(hass).epoch == "e-1" and publication(hass).data["revision"] == 4


@pytest.mark.parametrize(("mutate", "reason"), [
    (lambda e: e.update(capabilities="sh.page@1"), "bad_capabilities"),
    (lambda e: e.update(capabilities=[A, 3]), "bad_capabilities"),
    (lambda e: e.pop("capabilities"), "bad_capabilities"),
    (lambda e: e.update(assetManifestSha256="ABC"), "bad_asset_manifest_hash"),
    (lambda e: e.update(assetManifestSha256="A" * 64), "bad_asset_manifest_hash"),
    (lambda e: e.update(documentSha256="A" * 64), "bad_document_hash"),
    (lambda e: e.update(documentSha256=5), "bad_document_hash"),
    (lambda e: e.update(document=[]), "bad_document"),
    (lambda e: e["document"].update(assets="no"), "bad_assets"),
    (lambda e: e["document"].update(assets=[{"sha256": "short"}]), "bad_assets"),
    (lambda e: e["document"].update(assets=["x"]), "bad_assets"),
])
async def test_a_malformed_envelope_is_rejected_without_echo(hass: HomeAssistant, hass_ws_client, mutate, reason) -> None:
    await start(hass)
    ws = await hass_ws_client()
    body = envelope("secret-label")
    mutate(body)
    answer = await call(ws, 1, PUBLISH, envelope=body)
    assert answer["success"] is False and answer["error"]["code"] == "invalid_format"
    assert answer["error"]["message"] == reason
    assert "secret-label" not in json.dumps(answer)
    assert publication(hass).data["current"] is None and publication(hass).data["revision"] == 0


async def test_an_envelope_without_document_sha256_is_accepted(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    body = envelope("no-document-hash")
    body.pop("documentSha256")
    answer = await call(ws, 1, PUBLISH, envelope=body)
    assert answer["success"] is True and answer["result"]["revision"] == 1


async def test_publish_needs_an_object_envelope(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    answer = await call(ws, 1, PUBLISH, envelope="nope")
    assert answer["success"] is False and answer["error"]["code"] == "invalid_format"
    answer = await call(ws, 2, PUBLISH)
    assert answer["success"] is False and answer["error"]["code"] == "invalid_format"


async def test_an_oversized_envelope_is_rejected(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    body = envelope()
    body["document"]["pad"] = "x" * UI_PUBLICATION_MAX_ENVELOPE_BYTES
    answer = await call(ws, 1, PUBLISH, envelope=body)
    assert answer["success"] is False and answer["error"]["message"] == "too_large"
    body["document"]["pad"] = "x" * (UI_PUBLICATION_MAX_ENVELOPE_BYTES - 2000)
    assert (await call(ws, 2, PUBLISH, envelope=body))["success"] is True


async def test_a_missing_asset_is_rejected(hass: HomeAssistant, hass_ws_client, hass_client) -> None:
    await start(hass)
    ws, client = await hass_ws_client(), await hass_client()
    answer = await call(ws, 1, PUBLISH, envelope=envelope(assets=(PNG_SHA,)))
    assert answer["success"] is False and answer["error"] == {"code": "invalid_format", "message": "missing_asset"}
    assert PNG_SHA not in json.dumps(answer)
    assert (await upload(client)).status == HTTPStatus.CREATED
    assert (await call(ws, 2, PUBLISH, envelope=envelope(assets=(PNG_SHA,))))["success"] is True


# MARK: - Compatibility selection

async def test_unpublished(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    assert (await call(ws, 1, SUBSCRIBE, capabilities=[A]))["success"] is True
    assert (await next_event(ws))["event"] == {"state": "unpublished"}


async def test_published_carries_the_envelope_and_follows_each_publish(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    one = envelope("one")
    first = await publish(ws, 1, one)
    assert (await call(ws, 2, SUBSCRIBE, capabilities=[A, B]))["success"] is True
    event = (await next_event(ws))["event"]
    assert event == {"state": "published", "epoch": first["epoch"], "revision": 1,
                     "envelopeSha256": first["envelopeSha256"], "envelope": one}
    two = envelope("two")
    await publish(ws, 3, two)
    pushed = await next_event(ws)  # for subscription 2; the result of 3 was consumed by ``publish``
    assert pushed["id"] == 2 and pushed["event"]["revision"] == 2 and pushed["event"]["envelope"] == two


async def test_the_newest_compatible_entry_wins(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    await publish(ws, 1, envelope("old", [A]))
    await publish(ws, 2, envelope("mid", [A, B]))
    await publish(ws, 3, envelope("new", [A, B, C]))
    publication_ = publication(hass)
    assert publication_.event_for({A, B, C})["revision"] == 3
    assert publication_.event_for({A, B})["revision"] == 2 and publication_.event_for({A, B})["envelope"]["document"]["label"] == "mid"
    assert publication_.event_for({A})["revision"] == 1


async def test_incompatible_names_what_is_missing(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    result = await publish(ws, 1, envelope("new", [C, B, A]))
    assert (await call(ws, 2, SUBSCRIBE, capabilities=[A]))["success"] is True
    assert (await next_event(ws))["event"] == {"state": "incompatible", "epoch": result["epoch"], "revision": 1,
                                                  "missing": [B, C]}


async def test_the_subscription_becomes_published_when_a_compatible_entry_arrives(hass: HomeAssistant,
                                                                                  hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    await publish(ws, 1, envelope("new", [A, C]))
    await call(ws, 2, SUBSCRIBE, capabilities=[A])
    assert (await next_event(ws))["event"]["state"] == "incompatible"
    await call(ws, 3, PUBLISH, envelope=envelope("fits", [A]))
    pushed = await next_event(ws)
    assert (pushed["id"], pushed["event"]["state"]) == (2, "published")


async def test_subscribe_validates_its_capability_list(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    assert (await call(ws, 1, SUBSCRIBE, capabilities=[f"c{i}" for i in range(513)]))["success"] is False
    assert (await call(ws, 2, SUBSCRIBE, capabilities=[f"c{i}" for i in range(512)]))["success"] is True
    await next_event(ws)
    assert (await call(ws, 3, SUBSCRIBE, capabilities="sh.page@1"))["success"] is False
    assert (await call(ws, 4, SUBSCRIBE))["success"] is False


# MARK: - History and rollback

async def test_history_keeps_the_newest_five(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    for index in range(1, 9):
        await publish(ws, index, envelope(f"v{index}"))
    answer = (await call(ws, 20, GET))["result"]
    assert answer["current"]["revision"] == 8 and answer["current"]["envelope"]["document"]["label"] == "v8"
    assert [entry["revision"] for entry in answer["history"]] == [7, 6, 5, 4, 3]
    assert len(answer["history"]) == UI_PUBLICATION_HISTORY
    assert all("envelope" not in entry for entry in answer["history"])
    assert set(answer["history"][0]) == {"revision", "publishedAt", "publishedBy", "envelopeSha256", "capabilities"}


async def test_rollback_makes_a_history_entry_current_under_a_new_revision(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    await publish(ws, 1, envelope("one"))
    await publish(ws, 2, envelope("two"))
    await call(ws, 3, SUBSCRIBE, capabilities=[A])
    await next_event(ws)
    result = (await call(ws, 4, ROLLBACK, revision=1))["result"]
    pushed = (await next_event(ws))["event"]
    assert result["revision"] == 3 and result["epoch"] == publication(hass).epoch
    assert pushed["revision"] == 3 and pushed["envelope"]["document"]["label"] == "one"
    state = (await call(ws, 5, GET))["result"]
    assert state["current"]["revision"] == 3 and state["current"]["envelopeSha256"] == result["envelopeSha256"]
    assert [entry["revision"] for entry in state["history"]] == [2]  # the rolled-back entry moved up; "two" is history


async def test_rollback_of_an_unknown_revision_fails(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    await publish(ws, 1, envelope("one"))
    answer = await call(ws, 2, ROLLBACK, revision=1)  # the current entry is not in the history
    assert answer["success"] is False and answer["error"]["code"] == "not_found"
    assert (await call(ws, 3, ROLLBACK, revision=0))["error"]["code"] == "invalid_format"
    assert publication(hass).data["revision"] == 1


# MARK: - Assets

async def test_asset_upload_is_admin_only_and_idempotent(hass: HomeAssistant, hass_client, hass_read_only_access_token,
                                                         config_dir: Path) -> None:
    await start(hass)
    admin, reader = await hass_client(), await hass_client(hass_read_only_access_token)
    assert (await upload(reader)).status == HTTPStatus.UNAUTHORIZED
    created = await upload(admin)
    assert created.status == HTTPStatus.CREATED and await created.json() == {"sha256": PNG_SHA}
    assert (await upload(admin)).status == HTTPStatus.OK
    assert (config_dir / ".storage" / UI_ASSET_DIR / PNG_SHA).read_bytes() == PNG
    assert publication(hass).data["assets"] == {PNG_SHA: {"contentType": "image/png", "size": len(PNG)}}


async def test_asset_hash_mismatch_type_and_size_are_rejected(hass: HomeAssistant, hass_client,
                                                              config_dir: Path) -> None:
    await start(hass)
    admin = await hass_client()
    wrong = await upload(admin, OTHER, "image/jpeg", sha=PNG_SHA)
    assert wrong.status == HTTPStatus.BAD_REQUEST and (await wrong.json())["error"] == "hash_mismatch"
    assert (await upload(admin, PNG, "text/html")).status == HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    assert (await upload(admin, PNG, "application/octet-stream")).status == HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    assert (await upload(admin, b"", "image/png")).status == HTTPStatus.BAD_REQUEST
    assert (await upload(admin, PNG, "image/png", sha="NOT-A-HASH")).status == HTTPStatus.BAD_REQUEST
    big = b"\0" * (UI_ASSET_MAX_BYTES + 1)
    assert (await upload(admin, big)).status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert publication(hass).data["assets"] == {}
    assert not (config_dir / ".storage" / UI_ASSET_DIR).exists()


@pytest.mark.parametrize("content_type", ["image/jpeg", "image/png", "image/heic", "image/webp"])
async def test_each_allowed_content_type_round_trips(hass: HomeAssistant, hass_client, content_type) -> None:
    await start(hass)
    admin = await hass_client()
    assert (await upload(admin, PNG, content_type)).status == HTTPStatus.CREATED
    served = await admin.get(f"/api/fenton_home/ui_assets/{PNG_SHA}")
    assert served.content_type == content_type


async def test_the_total_asset_size_is_capped(hass: HomeAssistant, hass_client) -> None:
    await start(hass)
    admin = await hass_client()
    with patch("custom_components.fenton_home.ui_publication.UI_ASSET_MAX_TOTAL_BYTES", len(PNG) + len(OTHER) - 1):
        assert (await upload(admin, PNG)).status == HTTPStatus.CREATED
        full = await upload(admin, OTHER, "image/jpeg")
        assert full.status == HTTPStatus.INSUFFICIENT_STORAGE and (await full.json())["error"] == "store_full"
        assert (await upload(admin, PNG)).status == HTTPStatus.OK  # already stored: no extra space needed


async def test_any_signed_in_user_can_download_with_immutable_caching(hass: HomeAssistant, hass_client,
                                                                       hass_read_only_access_token) -> None:
    await start(hass)
    admin, reader = await hass_client(), await hass_client(hass_read_only_access_token)
    await upload(admin)
    served = await reader.get(f"/api/fenton_home/ui_assets/{PNG_SHA}")
    assert served.status == HTTPStatus.OK and await served.read() == PNG
    assert served.content_type == "image/png"
    assert served.headers["Cache-Control"] == "private, max-age=31536000, immutable"
    assert served.headers["ETag"] == f'"{PNG_SHA}"'
    revalidated = await reader.get(f"/api/fenton_home/ui_assets/{PNG_SHA}", headers={"If-None-Match": f'"{PNG_SHA}"'})
    assert revalidated.status == HTTPStatus.NOT_MODIFIED


async def test_download_needs_a_token_and_a_known_hash(hass: HomeAssistant, hass_client, hass_client_no_auth) -> None:
    await start(hass)
    admin = await hass_client()
    await upload(admin)
    assert (await (await hass_client_no_auth()).get(f"/api/fenton_home/ui_assets/{PNG_SHA}")).status == HTTPStatus.UNAUTHORIZED
    assert (await admin.get(f"/api/fenton_home/ui_assets/{OTHER_SHA}")).status == HTTPStatus.NOT_FOUND
    assert (await admin.get("/api/fenton_home/ui_assets/not-a-hash")).status == HTTPStatus.NOT_FOUND


async def test_a_deleted_file_answers_404(hass: HomeAssistant, hass_client, config_dir: Path) -> None:
    await start(hass)
    admin = await hass_client()
    await upload(admin)
    (config_dir / ".storage" / UI_ASSET_DIR / PNG_SHA).unlink()
    assert (await admin.get(f"/api/fenton_home/ui_assets/{PNG_SHA}")).status == HTTPStatus.NOT_FOUND
    assert (await upload(admin)).status == HTTPStatus.CREATED  # a missing file is stored again


async def test_unreferenced_assets_are_pruned_once_no_history_entry_uses_them(hass: HomeAssistant, hass_ws_client,
                                                                              hass_client, config_dir: Path) -> None:
    await start(hass)
    ws, admin = await hass_ws_client(), await hass_client()
    folder = config_dir / ".storage" / UI_ASSET_DIR
    await upload(admin)
    await upload(admin, OTHER, "image/jpeg")
    await publish(ws, 1, envelope("uses-png", assets=(PNG_SHA,)))
    # OTHER was never referenced: pruned by the first publish; PNG is current.
    assert set(publication(hass).data["assets"]) == {PNG_SHA} and not (folder / OTHER_SHA).exists()
    # PNG moves into the history and stays while it is there.
    await publish(ws, 2, envelope("uses-nothing"))
    assert PNG_SHA in publication(hass).data["assets"] and (folder / PNG_SHA).exists()
    assert (await call(ws, 3, GET))["result"]["assets"] == {PNG_SHA: {"contentType": "image/png", "size": len(PNG)}}
    for index in range(3, 3 + UI_PUBLICATION_HISTORY):  # five newer entries push "uses-png" out of the history
        await publish(ws, 10 + index, envelope(f"v{index}"))
    assert publication(hass).data["assets"] == {} and not (folder / PNG_SHA).exists()
    assert (await admin.get(f"/api/fenton_home/ui_assets/{PNG_SHA}")).status == HTTPStatus.NOT_FOUND


async def test_rollback_keeps_the_assets_the_entry_needs(hass: HomeAssistant, hass_ws_client, hass_client) -> None:
    await start(hass)
    ws, admin = await hass_ws_client(), await hass_client()
    await upload(admin)
    await publish(ws, 1, envelope("uses-png", assets=(PNG_SHA,)))
    await publish(ws, 2, envelope("plain"))
    assert (await call(ws, 3, ROLLBACK, revision=1))["success"] is True
    assert PNG_SHA in publication(hass).data["assets"]
    assert (await admin.get(f"/api/fenton_home/ui_assets/{PNG_SHA}")).status == HTTPStatus.OK


# MARK: - Subscribers

async def test_a_disconnect_without_unsubscribing_leaks_no_listener(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    await call(ws, 1, SUBSCRIBE, capabilities=[A])
    await next_event(ws)
    assert len(publication(hass)._listeners) == 1
    await ws.close()
    await hass.async_block_till_done()
    assert len(publication(hass)._listeners) == 0


async def test_unsubscribing_stops_events(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    await call(ws, 1, SUBSCRIBE, capabilities=[A])
    await next_event(ws)
    assert (await call(ws, 2, "unsubscribe_events", subscription=1))["success"] is True
    await publish(ws, 3, envelope())  # the next message is its result, not an event
    assert len(publication(hass)._listeners) == 0


async def test_one_failing_subscriber_does_not_stop_the_rest(hass: HomeAssistant, hass_ws_client) -> None:
    await start(hass)
    ws = await hass_ws_client()
    seen: list[int] = []
    publication(hass).async_subscribe(lambda: (_ for _ in ()).throw(RuntimeError("dead")))
    publication(hass).async_subscribe(lambda: seen.append(1))
    await publish(ws, 1, envelope())
    assert seen == [1]


async def test_the_store_is_saved_on_publish(hass: HomeAssistant, hass_ws_client, hass_storage) -> None:
    await start(hass)
    ws = await hass_ws_client()
    await publish(ws, 1, envelope("saved"))
    saved = hass_storage[KEY]
    assert saved["version"] == 1 and saved["data"]["current"]["revision"] == 1
    assert saved["data"]["epoch"] == publication(hass).epoch


def test_check_envelope_rejects_non_json_and_deep_envelopes() -> None:
    from custom_components.fenton_home.ui_publication import PublicationError, check_envelope

    body = envelope()
    body["document"]["n"] = float("nan")
    with pytest.raises(PublicationError) as nan:
        check_envelope(body)
    assert nan.value.reason == "not_json"
    with patch("custom_components.fenton_home.ui_publication.canonical_json", side_effect=RecursionError):
        with pytest.raises(PublicationError) as nested:
            check_envelope(envelope())
    assert nested.value.reason == "too_deep"
