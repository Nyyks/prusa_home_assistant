"""Config flow: account login (with and without 2FA), token, reauth, local, options."""
from __future__ import annotations

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from conftest import cloud_entry, local_entry, setup_entry
from mock_prusa import API_KEY, EMAIL, OTP, PASSWORD, UUID_CORE, UUID_MK4, USER_ID, MockPrusa

DOMAIN = "prusa_connect"


async def _start(hass: HomeAssistant, step: str):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    assert set(result["menu_options"]) == {"cloud", "local", "token"}
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": step})


async def test_cloud_login(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    result = await _start(hass, "cloud")
    assert result["step_id"] == "cloud"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": "wrong", "remember_credentials": True}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert result["description_placeholders"]["error"] == "Inserted credentials are invalid."
    assert mock_prusa.resolve_calls == [EMAIL]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    assert result["step_id"] == "printers"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"printers": [UUID_MK4]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"Prusa Connect ({EMAIL})"
    data = result["data"]
    assert data["printers"] == [UUID_MK4]
    assert data["password"] == PASSWORD
    assert mock_prusa.refresh_tokens[data["refresh_token"]] is True
    assert data["access_token"] in mock_prusa.access_tokens
    entry = result["result"]
    assert entry.unique_id == USER_ID
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED

    # The same account cannot be added twice
    result = await _start(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_cloud_login_dashboard_redirect_without_remember(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    """The account may send the browser to its dashboard after logging in."""
    mock_prusa.login_redirects_to_dashboard = True
    result = await _start(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": False}
    )
    assert result["step_id"] == "printers"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"printers": [UUID_MK4, UUID_CORE]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "password" not in result["data"]


async def test_cloud_login_two_factor(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    mock_prusa.two_factor = True
    result = await _start(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    assert result["step_id"] == "otp"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "000000"})
    assert result["step_id"] == "otp"
    assert result["errors"] == {"base": "invalid_otp"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": f"{OTP[:3]} {OTP[3:]}"})
    assert result["step_id"] == "printers"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"printers": [UUID_MK4]})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_cloud_no_printer_selected(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    result = await _start(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"printers": []})
    assert result["errors"] == {"base": "no_printers_selected"}


async def test_cannot_connect(hass: HomeAssistant) -> None:
    result = await _start(hass, "cloud")  # no mock server running
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_refresh_token_login(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    token = mock_prusa.issue_tokens()["refresh_token"]
    result = await _start(hass, "token")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"refresh_token": "bogus"})
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"refresh_token": token})
    assert result["step_id"] == "printers"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"printers": [UUID_CORE]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Prusa Connect"
    assert mock_prusa.refresh_tokens[token] is False  # rotated
    assert mock_prusa.refresh_tokens[result["data"]["refresh_token"]] is True


async def test_reauth(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    entry = await setup_entry(hass, cloud_entry(mock_prusa))
    mock_prusa.revoke_all()
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data["password"] == PASSWORD
    assert entry.data["printers"] == [UUID_MK4, UUID_CORE]
    assert entry.data["access_token"] in mock_prusa.access_tokens
    assert entry.state is config_entries.ConfigEntryState.LOADED


async def test_local(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    result = await _start(hass, "local")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": f"{mock_prusa.base}/link", "api_key": "nope"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": f"{mock_prusa.base}/link", "api_key": API_KEY}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Garage MINI"
    assert result["result"].unique_id == "SN-MINI-9"
    assert result["data"]["printer_type"] == "MINI"


async def test_local_reauth(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    entry = await setup_entry(hass, local_entry(mock_prusa))
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_local"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "bad"})
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": API_KEY})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED


async def test_options(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    entry = await setup_entry(hass, cloud_entry(mock_prusa))
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": 15, "printers": [UUID_CORE]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["scan_interval"] == 15
    assert entry.data["printers"] == [UUID_CORE]
    assert list(entry.runtime_data.coordinators) == [UUID_CORE]
    coord = entry.runtime_data.coordinators[UUID_CORE]
    assert coord.update_interval.total_seconds() == 15


async def test_email_verification_step(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    """New-device e-mail verification uses a differently named field."""
    mock_prusa.email_verification = True
    result = await _start(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    assert result["step_id"] == "otp"
    assert "e-mail" in result["description_placeholders"]["code_hint"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "nope"})
    assert result["errors"] == {"base": "invalid_otp"}
    assert result["description_placeholders"]["error"] == "Wrong code."
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "ABC123"})
    assert result["step_id"] == "printers"


async def test_two_factor_then_email_verification(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    mock_prusa.two_factor = True
    mock_prusa.email_verification = True
    result = await _start(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    assert result["step_id"] == "otp"
    assert "authenticator" in result["description_placeholders"]["code_hint"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": OTP})
    assert result["step_id"] == "otp"
    assert not result["errors"]
    assert "e-mail" in result["description_placeholders"]["code_hint"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "ABC123"})
    assert result["step_id"] == "printers"


async def test_unknown_account_and_sso(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    result = await _start(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "someone@else.com", "password": PASSWORD, "remember_credentials": True}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert "no Prusa account" in result["description_placeholders"]["error"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "sso@example.com", "password": "x", "remember_credentials": True}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert "refresh token" in result["description_placeholders"]["error"]
    assert mock_prusa.login_posts == 0


import pytest  # noqa: E402


@pytest.mark.parametrize("variant", ["done_url", "form"])
async def test_passkey_offer_is_skipped(hass: HomeAssistant, mock_prusa: MockPrusa, variant: str) -> None:
    """After logging in Prusa offers to create a passkey; it must be skipped."""
    mock_prusa.two_factor = True
    mock_prusa.passkey_offer = variant
    result = await _start(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    assert result["step_id"] == "otp"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": OTP})
    assert result["step_id"] == "printers", result
    assert mock_prusa.offer_shown == 1


async def test_passkey_offer_without_2fa(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    mock_prusa.passkey_offer = "done_url"
    result = await _start(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD, "remember_credentials": True}
    )
    assert result["step_id"] == "printers", result
