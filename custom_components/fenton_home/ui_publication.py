"""The UI publication: the native app's layout, published into Home Assistant by the App Configurator.

The Configurator (an administrator) uploads each asset the layout references, then publishes one JSON *envelope*.
The app follows the newest compatible entry over its websocket (``fenton_home/ui_publication/subscribe``) and fetches
assets by hash. The integration treats the envelope as opaque JSON apart from a few shallow checks (size, the
``capabilities`` list, the two hashes, every referenced asset already stored); the app remains the full validator.

State lives in one ``Store``: an ``epoch`` (created once, changes only if the store is reset), a ``revision`` the
integration assigns (+1 per publish or rollback), the ``current`` entry and up to ``UI_PUBLICATION_HISTORY`` older
entries. Asset bytes are files under ``<config>/.storage/fenton_home_ui_assets/<sha256>``; their metadata is in the
same store. An asset no entry references any more is deleted after the next publish or rollback.

Envelope contents and tokens are never logged or echoed: a rejection carries a short reason code only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

import voluptuous as vol
from aiohttp import web
from homeassistant.components import websocket_api
from homeassistant.components.http import KEY_HASS, KEY_HASS_USER, HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    API_UI_ASSETS,
    DOMAIN,
    UI_ASSET_DIR,
    UI_ASSET_MAX_BYTES,
    UI_ASSET_MAX_TOTAL_BYTES,
    UI_ASSET_TYPES,
    UI_PUBLICATION_HISTORY,
    UI_PUBLICATION_MAX_CAPABILITIES,
    UI_PUBLICATION_MAX_ENVELOPE_BYTES,
    UI_PUBLICATION_STORE_KEY,
    UI_PUBLICATION_STORE_VERSION,
    WS_UI_PUBLICATION_GET,
    WS_UI_PUBLICATION_PUBLISH,
    WS_UI_PUBLICATION_ROLLBACK,
    WS_UI_PUBLICATION_SUBSCRIBE,
)

_LOGGER = logging.getLogger(__name__)

#: ``hass.data`` key of the shared ``UIPublication`` (apart from ``hass.data[DOMAIN]``, which is keyed by entry id).
DATA_UI_PUBLICATION = f"{DOMAIN}_ui_publication"

_HEX64 = re.compile(r"[0-9a-f]{64}")


class PublicationError(Exception):
    """A request the integration refuses. ``reason`` is a short code, never envelope content."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def is_hex64(value: object) -> bool:
    """Whether ``value`` is a lowercase SHA-256 hex digest."""
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def canonical_json(envelope: dict[str, Any]) -> str:
    """The canonical JSON the integration stores and hashes (sorted keys, no spaces, UTF-8 characters kept)."""
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def referenced_assets(envelope: dict[str, Any]) -> set[str]:
    """The asset hashes ``envelope.document.assets`` lists (the asset manifest). Raises ``PublicationError`` when the
    manifest is not a list of mappings with SHA-256 hashes; an absent manifest references nothing."""
    document = envelope.get("document")
    if not isinstance(document, dict):
        raise PublicationError("bad_document")
    manifest = document.get("assets", [])
    if not isinstance(manifest, list):
        raise PublicationError("bad_assets")
    shas: set[str] = set()
    for asset in manifest:
        if not isinstance(asset, dict) or not is_hex64(asset.get("sha256")):
            raise PublicationError("bad_assets")
        shas.add(asset["sha256"])
    return shas


def check_envelope(envelope: dict[str, Any]) -> tuple[str, list[str], set[str]]:
    """Blocking (up to a few MiB of JSON): apply the shallow checks. Returns the SHA-256 of the canonical text, the
    envelope's capabilities and the asset hashes its document references. Raises ``PublicationError``."""
    try:
        raw = canonical_json(envelope).encode()
    except RecursionError as err:
        raise PublicationError("too_deep") from err
    except (TypeError, ValueError) as err:  # NaN, Infinity, keys that are not strings
        raise PublicationError("not_json") from err
    if len(raw) > UI_PUBLICATION_MAX_ENVELOPE_BYTES:
        raise PublicationError("too_large")
    capabilities = envelope.get("capabilities")
    if not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities):
        raise PublicationError("bad_capabilities")
    if not is_hex64(envelope.get("assetManifestSha256")):
        raise PublicationError("bad_asset_manifest_hash")
    if "documentSha256" in envelope and not is_hex64(envelope["documentSha256"]):  # optional: the app derives it
        raise PublicationError("bad_document_hash")
    return hashlib.sha256(raw).hexdigest(), list(capabilities), referenced_assets(envelope)


def _stored_references(entry: dict[str, Any]) -> set[str]:
    try:
        return referenced_assets(entry["envelope"])
    except (PublicationError, KeyError):  # a hand-edited store: reference nothing rather than fail
        return set()


class UIPublication:
    """The store, the asset files and the websocket subscribers that follow the publication."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, UI_PUBLICATION_STORE_VERSION, UI_PUBLICATION_STORE_KEY)
        self.data: dict[str, Any] = self._fresh()
        self._listeners: list[Callable[[], None]] = []
        self._lock = asyncio.Lock()
        self.asset_dir = Path(hass.config.path(".storage", UI_ASSET_DIR))

    @staticmethod
    def _fresh() -> dict[str, Any]:
        return {"epoch": str(uuid.uuid4()), "revision": 0, "current": None, "history": [], "assets": {}}

    # MARK: - Loading

    async def async_load(self) -> None:
        """Read the store. A missing or unreadable one starts a new epoch (and is saved)."""
        stored = await self._store.async_load()
        if self._valid(stored):
            self.data = stored
            return
        if stored is not None:
            _LOGGER.warning("the UI publication store is unreadable; starting a new epoch")
        self.data = self._fresh()
        await self._store.async_save(self.data)

    @staticmethod
    def _valid(stored: Any) -> bool:
        if not isinstance(stored, dict):
            return False
        return (isinstance(stored.get("epoch"), str) and isinstance(stored.get("revision"), int)
                and isinstance(stored.get("history"), list) and isinstance(stored.get("assets"), dict)
                and (stored.get("current") is None or isinstance(stored["current"], dict)))

    # MARK: - Reading

    @property
    def epoch(self) -> str:
        return self.data["epoch"]

    def event_for(self, capabilities: set[str]) -> dict[str, Any]:
        """What a subscriber that supports ``capabilities`` is told: the newest compatible entry (the current one,
        else the newest in the history), ``incompatible`` when there is a current entry but none fits, or
        ``unpublished``."""
        current = self.data["current"]
        if current is None:
            return {"state": "unpublished"}
        for entry in (current, *self.data["history"]):
            if set(entry["capabilities"]) <= capabilities:
                return {"state": "published", "epoch": self.epoch, "revision": entry["revision"],
                        "envelopeSha256": entry["envelopeSha256"], "envelope": entry["envelope"]}
        missing = sorted(set(current["capabilities"]) - capabilities)
        return {"state": "incompatible", "epoch": self.epoch, "revision": current["revision"], "missing": missing}

    def summary(self) -> dict[str, Any]:
        """The Configurator's view: the current entry in full, the history without envelopes, the stored assets."""
        return {
            "epoch": self.epoch,
            "current": self.data["current"],
            "history": [{key: value for key, value in entry.items() if key != "envelope"}
                        for entry in self.data["history"]],
            "assets": self.data["assets"],
        }

    # MARK: - Subscribers

    @callback
    def async_subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after each publish or rollback. Returns an idempotent unsubscribe."""
        self._listeners.append(listener)

        @callback
        def _unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _unsubscribe

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 - one dead subscriber must not stop the rest
                _LOGGER.exception("UI publication subscriber failed")

    # MARK: - Writing

    def _next_revision(self) -> int:
        self.data["revision"] += 1
        return self.data["revision"]

    def _promote(self, entry: dict[str, Any]) -> None:
        """Make ``entry`` current; the previous current entry heads the history, which keeps the newest five."""
        previous = self.data["current"]
        if previous is not None:
            self.data["history"].insert(0, previous)
        del self.data["history"][UI_PUBLICATION_HISTORY:]
        self.data["current"] = entry

    async def async_publish(self, envelope: dict[str, Any], user_id: str | None) -> dict[str, Any]:
        """Validate and store ``envelope`` as the current entry. Raises ``PublicationError``."""
        digest, capabilities, assets = await self.hass.async_add_executor_job(check_envelope, envelope)
        async with self._lock:
            if not assets <= set(self.data["assets"]):
                raise PublicationError("missing_asset")
            entry = {
                "revision": self._next_revision(),
                "publishedAt": dt_util.utcnow().isoformat(),
                "publishedBy": user_id,
                "envelopeSha256": digest,
                "capabilities": capabilities,
                "envelope": envelope,
            }
            self._promote(entry)
            await self._finish()
        return {"epoch": self.epoch, "revision": entry["revision"], "envelopeSha256": digest}

    async def async_rollback(self, revision: int, user_id: str | None) -> dict[str, Any]:
        """Make the history entry ``revision`` current under a new revision. Raises ``PublicationError``."""
        async with self._lock:
            source = next((entry for entry in self.data["history"] if entry["revision"] == revision), None)
            if source is None:
                raise PublicationError("unknown_revision")
            self.data["history"].remove(source)
            entry = {**source, "revision": self._next_revision(), "publishedAt": dt_util.utcnow().isoformat(),
                     "publishedBy": user_id}
            self._promote(entry)
            await self._finish()
        return {"epoch": self.epoch, "revision": entry["revision"], "envelopeSha256": entry["envelopeSha256"]}

    async def _finish(self) -> None:
        """Prune unreferenced assets, save, delete their files and tell subscribers. Holds the lock."""
        referenced: set[str] = set()
        for entry in (self.data["current"], *self.data["history"]):
            if entry is not None:
                referenced |= _stored_references(entry)
        stale = [sha for sha in self.data["assets"] if sha not in referenced]
        for sha in stale:
            del self.data["assets"][sha]
        await self._store.async_save(self.data)
        if stale:
            await self.hass.async_add_executor_job(self._delete_files, stale)
        self._notify()

    def _delete_files(self, shas: list[str]) -> None:
        for sha in shas:
            try:
                (self.asset_dir / sha).unlink(missing_ok=True)
            except OSError:
                _LOGGER.warning("a pruned UI asset could not be deleted")

    # MARK: - Assets

    async def async_store_asset(self, sha: str, content_type: str, body: bytes) -> bool:
        """Store ``body`` under ``sha`` (its SHA-256). Idempotent. Returns whether it was newly stored. Raises
        ``PublicationError``."""
        if content_type not in UI_ASSET_TYPES:
            raise PublicationError("unsupported_type")
        if not body:
            raise PublicationError("empty")
        if len(body) > UI_ASSET_MAX_BYTES:
            raise PublicationError("too_large")
        if hashlib.sha256(body).hexdigest() != sha:
            raise PublicationError("hash_mismatch")
        async with self._lock:
            if sha in self.data["assets"] and await self.hass.async_add_executor_job((self.asset_dir / sha).is_file):
                return False
            total = sum(meta["size"] for key, meta in self.data["assets"].items() if key != sha)
            if total + len(body) > UI_ASSET_MAX_TOTAL_BYTES:
                raise PublicationError("store_full")
            await self.hass.async_add_executor_job(self._write_file, sha, body)
            self.data["assets"][sha] = {"contentType": content_type, "size": len(body)}
            await self._store.async_save(self.data)
        return True

    def _write_file(self, sha: str, body: bytes) -> None:
        self.asset_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.asset_dir / f".{sha}.tmp"
        temporary.write_bytes(body)
        os.replace(temporary, self.asset_dir / sha)

    async def async_read_asset(self, sha: str) -> tuple[str, bytes] | None:
        """The stored content type and bytes, or ``None`` when unknown."""
        meta = self.data["assets"].get(sha)
        if meta is None:
            return None
        try:
            body = await self.hass.async_add_executor_job((self.asset_dir / sha).read_bytes)
        except OSError:
            return None
        return meta["contentType"], body


def get(hass: HomeAssistant) -> UIPublication:
    """The shared ``UIPublication`` for ``hass``."""
    return hass.data[DATA_UI_PUBLICATION]


# MARK: - Websocket commands

@websocket_api.websocket_command({
    vol.Required("type"): WS_UI_PUBLICATION_SUBSCRIBE,
    vol.Required("capabilities"): vol.All([vol.All(str, vol.Length(max=128))],
                                          vol.Length(max=UI_PUBLICATION_MAX_CAPABILITIES)),
})
@callback
def _ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    msg_id = msg["id"]
    publication = get(hass)
    supported = set(msg["capabilities"])

    @callback
    def _forward() -> None:
        connection.send_message(websocket_api.event_message(msg_id, publication.event_for(supported)))

    connection.subscriptions[msg_id] = publication.async_subscribe(_forward)
    connection.send_result(msg_id)
    _forward()


@websocket_api.require_admin
@websocket_api.websocket_command({
    vol.Required("type"): WS_UI_PUBLICATION_PUBLISH,
    vol.Required("envelope"): dict,
})
@websocket_api.async_response
async def _ws_publish(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    try:
        result = await get(hass).async_publish(msg["envelope"], connection.user.id)
    except PublicationError as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, err.reason)
        return
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): WS_UI_PUBLICATION_GET})
@callback
def _ws_get(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], get(hass).summary())


@websocket_api.require_admin
@websocket_api.websocket_command({
    vol.Required("type"): WS_UI_PUBLICATION_ROLLBACK,
    vol.Required("revision"): vol.All(int, vol.Range(min=1)),
})
@websocket_api.async_response
async def _ws_rollback(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    try:
        result = await get(hass).async_rollback(msg["revision"], connection.user.id)
    except PublicationError as err:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, err.reason)
        return
    connection.send_result(msg["id"], result)


# MARK: - HTTP

class UIAssetView(HomeAssistantView):
    """``/api/fenton_home/ui_assets/{sha256}``: ``POST`` stores an asset (administrators), ``GET`` serves it (any
    signed-in user)."""

    url = API_UI_ASSETS
    name = "api:fenton_home:ui_assets"
    requires_auth = True

    async def get(self, request: web.Request, sha256: str) -> web.Response:
        if not is_hex64(sha256):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        found = await get(request.app[KEY_HASS]).async_read_asset(sha256)
        if found is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        content_type, body = found
        headers = {"Cache-Control": "private, max-age=31536000, immutable", "ETag": f'"{sha256}"'}
        if request.headers.get("If-None-Match") == headers["ETag"]:
            return web.Response(status=HTTPStatus.NOT_MODIFIED, headers=headers)
        return web.Response(body=body, content_type=content_type, headers=headers)

    async def post(self, request: web.Request, sha256: str) -> web.Response:
        if not request[KEY_HASS_USER].is_admin:
            raise Unauthorized()
        if not is_hex64(sha256):
            return web.json_response({"error": "bad_hash"}, status=HTTPStatus.BAD_REQUEST)
        if request.content_length is not None and request.content_length > UI_ASSET_MAX_BYTES:
            return web.json_response({"error": "too_large"}, status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        body = bytearray()
        async for chunk in request.content.iter_chunked(64 * 1024):
            body += chunk
            if len(body) > UI_ASSET_MAX_BYTES:
                return web.json_response({"error": "too_large"}, status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        try:
            created = await get(request.app[KEY_HASS]).async_store_asset(sha256, request.content_type, bytes(body))
        except PublicationError as err:
            status = {
                "unsupported_type": HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "too_large": HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "store_full": HTTPStatus.INSUFFICIENT_STORAGE,
            }.get(err.reason, HTTPStatus.BAD_REQUEST)
            return web.json_response({"error": err.reason}, status=status)
        return web.json_response({"sha256": sha256}, status=HTTPStatus.CREATED if created else HTTPStatus.OK)


async def async_setup_ui_publication(hass: HomeAssistant) -> None:
    """Load the store, register the four websocket commands and the asset view. Safe to call again."""
    if DATA_UI_PUBLICATION in hass.data:
        return
    publication = UIPublication(hass)
    await publication.async_load()
    hass.data[DATA_UI_PUBLICATION] = publication
    for command in (_ws_subscribe, _ws_publish, _ws_get, _ws_rollback):
        websocket_api.async_register_command(hass, command)
    hass.http.register_view(UIAssetView())
