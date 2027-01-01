"""Home Assistant fixtures (pytest-homeassistant-custom-component)."""

import pytest
from aiohttp import web

from homeassistant.components.person import const as person_const

if not hasattr(person_const, "DATA_PERSON"):
    person_const.DATA_PERSON = "person"

    @pytest.fixture(autouse=True)
    def _person_data_compat(hass):
        from homeassistant.components import person

        original = person.async_setup

        async def setup(hass, config):
            result = await original(hass, config)
            if isinstance(data := hass.data.get("person"), tuple):
                # Home Assistant's own person functions still expect the tuple.
                class PersonCompat(tuple):
                    @property
                    def storage_collection(self):
                        return self[1]
                hass.data["person"] = PersonCompat(data)
            return result

        person.async_setup = setup
        yield
        person.async_setup = original


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom_components/fenton_home in every test."""
    yield


async def close_unauthenticated(ws, client, hass):
    """Close both ends; aiohttp 3.14 can retain an earlier heartbeat handle after data resets it."""
    await ws.close()
    await client.close()
    await hass.async_block_till_done()
    for handle in list(hass.loop._scheduled):
        callback = handle._callback
        owner = getattr(callback, "__self__", None)
        if isinstance(owner, web.WebSocketResponse) and owner.closed and getattr(callback, "__name__", "") == "_send_heartbeat":
            handle.cancel()
