"""Tests for the Digi config and options flows."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant import config_entries  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
)

from aiodigiromania import (  # noqa: E402
    AddressOption,
    DigiAuthError,
    DigiConnectionError,
    TwoFactorContext,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME  # noqa: E402

from custom_components.digi.crypto import DigiCipher, is_encrypted  # noqa: E402
from custom_components.digi.const import (  # noqa: E402
    CONF_ADDRESS_MAP,
    CONF_HISTORY_LIMIT,
    CONF_UPDATE_INTERVAL,
    DOMAIN,
)

_COOKIES = [
    {
        "key": "session",
        "value": "abc",
        "domain": "www.digi.ro",
        "path": "/",
        "secure": True,
        "expires": "",
    }
]

_USER_INPUT = {
    CONF_USERNAME: "user@example.com",
    CONF_PASSWORD: "secret",
    CONF_UPDATE_INTERVAL: 6,
    CONF_HISTORY_LIMIT: 6,
}


def _mock_api(**overrides) -> MagicMock:
    api = MagicMock()
    api.login = AsyncMock(return_value=("https://www.digi.ro/", "<html></html>"))
    api.get_2fa_context = AsyncMock()
    api.send_2fa_code = AsyncMock()
    api.validate_2fa_code = AsyncMock()
    api.get_address_options = AsyncMock(return_value=[])
    api.confirm_address = AsyncMock()
    api.async_fetch_client_code = AsyncMock(return_value=None)
    api.async_fetch_address_map = AsyncMock(return_value={})
    api.export_cookies = MagicMock(return_value=_COOKIES)
    api.close = AsyncMock()
    for key, value in overrides.items():
        setattr(api, key, value)
    return api


async def test_single_address_stores_address_map(hass: HomeAssistant) -> None:
    # No login selector → the map comes from the my-services dropdown (one row).
    api = _mock_api(
        async_fetch_address_map=AsyncMock(return_value={"55556666": "Single addr"}),
    )
    with patch(
        "custom_components.digi.config_flow.DigiApiClient", return_value=api
    ), patch("custom_components.digi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ADDRESS_MAP] == {"55556666": "Single addr"}


async def test_multi_address_selector_stores_address_map(hass: HomeAssistant) -> None:
    multi = {"11112222": "Addr 14", "33334444": "Addr 19"}
    api = _mock_api(
        login=AsyncMock(
            return_value=(
                "https://www.digi.ro/auth/address-select?redirectTo=/",
                "<html></html>",
            )
        ),
        get_address_options=AsyncMock(
            return_value=[
                AddressOption("11112222", "Addr 14"),
                AddressOption("33334444", "Addr 19"),
            ]
        ),
        async_fetch_address_map=AsyncMock(return_value=multi),
    )
    with patch(
        "custom_components.digi.config_flow.DigiApiClient", return_value=api
    ), patch("custom_components.digi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ADDRESS_MAP] == multi
    api.confirm_address.assert_awaited_once()


async def test_user_flow_success_without_2fa(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.digi.config_flow.DigiApiClient",
        return_value=_mock_api(),
    ), patch("custom_components.digi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "user"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_USERNAME] == "user@example.com"
    # Stored encrypted, never as exported; the jar must round-trip exactly.
    stored = result["data"]["cookies"]
    assert is_encrypted(stored)
    assert (await DigiCipher.async_load(hass)).decrypt_json(stored) == _COOKIES
    # The password is used to log in and never persisted.
    assert CONF_PASSWORD not in result["data"]
    assert result["result"].unique_id == "user@example.com"


async def test_user_flow_invalid_auth(hass: HomeAssistant) -> None:
    api = _mock_api(login=AsyncMock(side_effect=DigiAuthError("bad")))
    with patch(
        "custom_components.digi.config_flow.DigiApiClient", return_value=api
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_with_2fa(hass: HomeAssistant) -> None:
    two_factor = TwoFactorContext(
        methods={
            "sms": {
                "send_url": "https://www.digi.ro/api-post-2fa-send-code",
                "send_payload": {"action": "myAccount2FASend"},
                "validate_payload": {"action": "myAccount2FAVerify"},
            }
        },
        html="",
    )
    api = _mock_api(
        login=AsyncMock(
            return_value=("https://www.digi.ro/auth/2fa?redirectTo=/", "<html></html>")
        ),
        get_2fa_context=AsyncMock(return_value=two_factor),
        validate_2fa_code=AsyncMock(return_value=("https://www.digi.ro/", "")),
    )

    with patch(
        "custom_components.digi.config_flow.DigiApiClient", return_value=api
    ), patch("custom_components.digi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "twofa_method"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"twofa_method": "sms"}
        )
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "twofa_code"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"twofa_code": "123456"}
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    api.send_2fa_code.assert_awaited_once()
    api.validate_2fa_code.assert_awaited_once()


async def test_second_distinct_account_creates_separate_entry(
    hass: HomeAssistant,
) -> None:
    existing = MockConfigEntry(
        domain=DOMAIN,
        data={**_USER_INPUT, "cookies": _COOKIES},
        unique_id="user@example.com",
    )
    existing.add_to_hass(hass)

    with patch(
        "custom_components.digi.config_flow.DigiApiClient",
        return_value=_mock_api(),
    ), patch("custom_components.digi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {**_USER_INPUT, CONF_USERNAME: "other@example.com"},
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "other@example.com"
    # Each account keeps its own cookie jar in its own entry.
    stored = result["result"].data["cookies"]
    assert is_encrypted(stored)
    assert (await DigiCipher.async_load(hass)).decrypt_json(stored) == _COOKIES
    assert len(hass.config_entries.async_entries(DOMAIN)) == 2


async def test_duplicate_account_is_rejected(hass: HomeAssistant) -> None:
    existing = MockConfigEntry(
        domain=DOMAIN,
        data={**_USER_INPUT, "cookies": _COOKIES},
        unique_id="user@example.com",
    )
    existing.add_to_hass(hass)

    with patch(
        "custom_components.digi.config_flow.DigiApiClient",
        return_value=_mock_api(),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_options_flow_updates_settings(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**_USER_INPUT, "cookies": _COOKIES},
        unique_id="user@example.com",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_UPDATE_INTERVAL: 12, CONF_HISTORY_LIMIT: 10},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_UPDATE_INTERVAL] == 12
    assert entry.data[CONF_HISTORY_LIMIT] == 10


async def test_reauth_form_renders(hass: HomeAssistant) -> None:
    """The re-auth form must actually build.

    Regression test: the username key was once dropped from this schema,
    leaving ``vol.Required(default=...)``. That raises as soon as the form is
    rendered, so re-authentication was impossible — the one flow a user needs
    precisely when their password has changed. Asserting on the rendered schema
    is what catches it; no other test touches this step.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**_USER_INPUT, "cookies": _COOKIES},
        unique_id="user@example.com",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    keys = {str(key) for key in result["data_schema"].schema}
    assert keys == {CONF_USERNAME, CONF_PASSWORD}


async def test_reauth_updates_the_stored_password(hass: HomeAssistant) -> None:
    """Submitting re-auth replaces the credentials on the existing entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**_USER_INPUT, "cookies": _COOKIES},
        unique_id="user@example.com",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)

    with patch(
        "custom_components.digi.config_flow.DigiApiClient",
        return_value=_mock_api(),
    ), patch("custom_components.digi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "new-secret"},
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    # The password is used to log in and never persisted; the pre-1.0
    # plaintext one the entry started with must be gone too.
    assert CONF_PASSWORD not in entry.data
    # Settings the re-auth form does not ask about must survive.
    assert entry.data[CONF_UPDATE_INTERVAL] == _USER_INPUT[CONF_UPDATE_INTERVAL]


async def test_reconfigure_form_renders(hass: HomeAssistant) -> None:
    """The reconfigure form is available on demand, without a prior failure."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**_USER_INPUT, "cookies": _COOKIES},
        unique_id="user@example.com",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    keys = {str(key) for key in result["data_schema"].schema}
    assert keys == {CONF_USERNAME, CONF_PASSWORD}


async def test_reconfigure_updates_credentials_in_place(hass: HomeAssistant) -> None:
    """The entry is updated, not replaced, so history and entity ids survive."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**_USER_INPUT, "cookies": _COOKIES},
        unique_id="user@example.com",
    )
    entry.add_to_hass(hass)
    entry_id = entry.entry_id

    result = await entry.start_reconfigure_flow(hass)

    with patch(
        "custom_components.digi.config_flow.DigiApiClient",
        return_value=_mock_api(),
    ), patch("custom_components.digi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "rotated"},
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert CONF_PASSWORD not in entry.data
    # Same entry, and the settings the form does not ask about are preserved.
    assert entry.entry_id == entry_id
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert entry.data[CONF_HISTORY_LIMIT] == _USER_INPUT[CONF_HISTORY_LIMIT]


async def test_reconfigure_rejects_a_different_account(hass: HomeAssistant) -> None:
    """Signing in as someone else would repoint every entity at their data."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**_USER_INPUT, "cookies": _COOKIES},
        unique_id="user@example.com",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)

    with patch(
        "custom_components.digi.config_flow.DigiApiClient",
        return_value=_mock_api(),
    ), patch("custom_components.digi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "someone-else@example.com", CONF_PASSWORD: "pw"},
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_account_mismatch"
    assert entry.data[CONF_USERNAME] == "user@example.com"


async def test_reconfigure_redisplays_its_own_form_on_bad_credentials(
    hass: HomeAssistant,
) -> None:
    """A wrong password must not drop the user into the full setup form."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**_USER_INPUT, "cookies": _COOKIES},
        unique_id="user@example.com",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)

    api = _mock_api(login=AsyncMock(side_effect=DigiAuthError("bad")))
    with patch("custom_components.digi.config_flow.DigiApiClient", return_value=api):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "wrong"},
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_auth"}


async def test_an_unreachable_portal_is_not_an_unknown_error(hass: HomeAssistant) -> None:
    api = _mock_api(login=AsyncMock(side_effect=DigiConnectionError("down")))
    with patch("custom_components.digi.config_flow.DigiApiClient", return_value=api):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_changed_options_reload_the_entry_once(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_UPDATE_INTERVAL: 6, CONF_HISTORY_LIMIT: 6}
    )
    entry.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        for hours in (12, 12):  # the second save changes nothing
            result = await hass.config_entries.options.async_init(entry.entry_id)
            await hass.config_entries.options.async_configure(
                result["flow_id"], {CONF_UPDATE_INTERVAL: hours, CONF_HISTORY_LIMIT: 6}
            )
    assert entry.data[CONF_UPDATE_INTERVAL] == 12
    reload.assert_called_once_with(entry.entry_id)


async def test_a_code_that_could_not_be_sent_can_be_asked_for_again(hass: HomeAssistant) -> None:
    api = _mock_api(
        login=AsyncMock(return_value=("https://www.digi.ro/auth/2fa", "<html></html>")),
        get_2fa_context=AsyncMock(
            return_value=TwoFactorContext(methods={"sms": {}}, html="")
        ),
        send_2fa_code=AsyncMock(side_effect=DigiConnectionError("down")),
    )
    with patch("custom_components.digi.config_flow.DigiApiClient", return_value=api):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"twofa_method": "sms"}
        )
    assert result["step_id"] == "twofa_method"
    assert result["errors"] == {"base": "twofa_send_failed"}
