"""Fixtures for the Prusa Connect tests (run with pytest-homeassistant-custom-component)."""
from __future__ import annotations

import os
import pathlib
import socket
import sys

# Point the integration at the mock server *before* it is imported
# (the endpoint constants are read at import time).
_sock = socket.socket()
_sock.bind(("127.0.0.1", 0))
PORT = _sock.getsockname()[1]
_sock.close()
BASE_URL = f"http://localhost:{PORT}"
os.environ["PRUSA_ACCOUNT_URL"] = f"{BASE_URL}/account"
os.environ["PRUSA_CONNECT_URL"] = f"{BASE_URL}/connect"
os.environ["PRUSA_GRAPHQL_URL"] = f"{BASE_URL}/graphql"
os.environ["PRUSA_CAMERA_SIGNALING_URL"] = f"ws://localhost:{PORT}"
os.environ["PRUSA_CAMERA_WEBRTC_CONFIG_URL"] = f"{BASE_URL}/connect/webrtc-config"

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

# The test plugin imports its own ``custom_components`` package early; make our
# integration resolvable through it.
import custom_components  # noqa: E402

if str(ROOT / "custom_components") not in custom_components.__path__:
    custom_components.__path__.insert(0, str(ROOT / "custom_components"))

import pytest  # noqa: E402
from aiohttp import web  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from homeassistant.core import HomeAssistant  # noqa: E402

from mock_prusa import API_KEY, EMAIL, PASSWORD, UUID_CORE, UUID_MK4, USER_ID, MockPrusa  # noqa: E402

DOMAIN = "prusa_connect"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations, socket_enabled, disable_mock_zeroconf_resolver):
    """Load custom integrations and allow sockets to the local mock server."""
    from unittest.mock import patch

    from aiohttp.resolver import ThreadedResolver

    class _Resolver(ThreadedResolver):
        async def real_close(self) -> None:
            await self.close()

    with patch(
        "homeassistant.helpers.aiohttp_client._async_make_resolver",
        side_effect=lambda hass: _Resolver(),
    ):
        yield


@pytest.fixture
async def mock_prusa() -> MockPrusa:
    mock = MockPrusa(BASE_URL)
    runner = web.AppRunner(mock.app())
    await runner.setup()
    site = web.TCPSite(runner, "localhost", PORT)
    await site.start()
    yield mock
    await mock.close_websockets()
    await runner.cleanup()


def cloud_entry(mock: MockPrusa, *, password: bool = False, printers=None) -> MockConfigEntry:
    tokens = mock.issue_tokens()
    data = {
        "connection_type": "cloud",
        "email": EMAIL,
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "printers": printers if printers is not None else [UUID_MK4, UUID_CORE],
    }
    if password:
        data["password"] = PASSWORD
    return MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=USER_ID, title=f"Prusa Connect ({EMAIL})", data=data
    )


def local_entry(mock: MockPrusa) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="SN-MINI-9",
        title="Garage MINI",
        data={
            "connection_type": "local",
            "host": f"{mock.base}/link",
            "api_key": API_KEY,
            "printer_name": "Garage MINI",
        },
    )


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def cloud(hass: HomeAssistant, mock_prusa: MockPrusa) -> MockConfigEntry:
    return await setup_entry(hass, cloud_entry(mock_prusa))
