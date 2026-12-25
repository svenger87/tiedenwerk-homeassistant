"""Setup must finish in the UI, and every failure must say which one it is.

RFC-001 section 10. The four errors below need four different actions from the
user, and telling them apart is the whole reason this flow has more than one
branch.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.data_entry_flow import FlowResultType

from custom_components.tiedenwerk.api import (
    TiedenwerkAuthError,
    TiedenwerkConnectionError,
    TiedenwerkVersionError,
)
from custom_components.tiedenwerk.const import CONF_BASE_URL, CONF_TOKEN, DOMAIN

from .conftest import FAMILY_ID, INFO

USER_INPUT = {CONF_BASE_URL: "http://tiedenwerk.test", CONF_TOKEN: "kbi_test"}


def _patch_info(**kwargs):
    """Patch the client the config flow builds, not the one __init__ builds."""
    client = AsyncMock()
    client.async_get_info = AsyncMock(**kwargs)
    return patch("custom_components.tiedenwerk.config_flow.TiedenwerkClient", return_value=client)


async def _submit(hass, **kwargs):
    with _patch_info(**kwargs):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )


async def test_happy_path_creates_one_entry_per_family(hass):
    with patch("custom_components.tiedenwerk.async_setup_entry", return_value=True):
        result = await _submit(hass, return_value=INFO)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Testfamilie"
    # Keyed on the family, not the URL: the same family over Tailscale and over
    # the LAN is one instance, not two.
    assert result["result"].unique_id == FAMILY_ID


async def test_a_family_without_a_name_is_titled_tiedenwerk(hass):
    """The fallback title is only ever given to a new entry; an existing one
    keeps the title it was created with. Entity ids do not come from it."""
    with patch("custom_components.tiedenwerk.async_setup_entry", return_value=True):
        result = await _submit(hass, return_value={**INFO, "family_name": None})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Tiedenwerk"


@pytest.mark.parametrize(
    ("version", "accepted"),
    [
        ("1.9.0", True),
        ("1.9.1", True),
        ("2.0.0", True),
        # The regression. Semver sorts a pre-release before its release, so a
        # naive comparison rejected release candidates of the very version
        # being required — and the people running an rc are the testers.
        ("1.9.0-rc.1", True),
        ("1.9.0-beta.2", True),
        ("1.8.4", False),
        ("1.0.0", False),
    ],
)
async def test_version_gate(hass, version, accepted):
    with patch("custom_components.tiedenwerk.async_setup_entry", return_value=True):
        result = await _submit(hass, return_value={**INFO, "version": version})
    if accepted:
        assert result["type"] is FlowResultType.CREATE_ENTRY
    else:
        assert result["errors"] == {"base": "unsupported_version"}


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TiedenwerkAuthError("nope"), "invalid_auth"),
        (TiedenwerkConnectionError("down"), "cannot_connect"),
        (TiedenwerkVersionError("old"), "unsupported_version"),
        (RuntimeError("boom"), "unknown"),
    ],
)
async def test_each_failure_gets_its_own_message(hass, error, expected):
    result = await _submit(hass, side_effect=error)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": expected}


async def test_a_token_that_cannot_read_is_refused_up_front(hass):
    """Better now than as a mystery empty dashboard later."""
    result = await _submit(hass, return_value={**INFO, "scopes": ["shopping:write"]})
    assert result["errors"] == {"base": "missing_scope"}


async def test_write_scopes_are_optional(hass):
    """Publishing entities into HA without granting any write is legitimate."""
    with patch("custom_components.tiedenwerk.async_setup_entry", return_value=True):
        result = await _submit(hass, return_value={**INFO, "scopes": ["family:read"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_the_same_family_cannot_be_added_twice(hass, config_entry):
    config_entry.add_to_hass(hass)
    result = await _submit(hass, return_value=INFO)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reconfigure_changes_the_address_without_starting_again(hass, config_entry):
    """Moving Tiedenwerk to a new host must not cost the entity ids.

    Without this flow the only route was delete-and-re-add, which mints new
    entity ids and silently breaks every automation that referenced the old
    ones. Reauth cannot serve: it asks only for a token, and the address is
    usually the thing that changed.
    """
    config_entry.add_to_hass(hass)

    with _patch_info(return_value=INFO), patch(
        "custom_components.tiedenwerk.async_setup_entry", return_value=True
    ):
        result = await config_entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_BASE_URL: "http://tiedenwerk.newhost:3000", CONF_TOKEN: "kbi_new"},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data[CONF_BASE_URL] == "http://tiedenwerk.newhost:3000"
    assert config_entry.data[CONF_TOKEN] == "kbi_new"


async def test_reconfigure_refuses_a_different_family(hass, config_entry):
    """Otherwise the entities quietly start describing another household."""
    config_entry.add_to_hass(hass)

    with _patch_info(return_value={**INFO, "family_id": "99999999-9999-9999-9999-999999999999"}):
        result = await config_entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_BASE_URL: "http://someone-else:3000", CONF_TOKEN: "kbi_other"},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_family"
    # Untouched.
    assert config_entry.data[CONF_BASE_URL] == "http://tiedenwerk.test"


async def test_setup_lists_the_permissions_the_token_lacks(hass):
    """Not an error: a token that only reads is a legitimate one."""
    with patch("custom_components.tiedenwerk.async_setup_entry", return_value=True):
        result = await _submit(hass, return_value={**INFO, "scopes": ["family:read", "tasks:write"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["description"] == "missing_scopes"
    listed = result["description_placeholders"]["scopes"]
    assert "`events:read`" in listed
    assert "`shopping:write`" in listed
    assert "tasks:write" not in listed
    assert "family:read" not in listed


async def test_setup_says_nothing_about_permissions_when_all_are_there(hass):
    with patch("custom_components.tiedenwerk.async_setup_entry", return_value=True):
        result = await _submit(
            hass,
            return_value={
                **INFO,
                "scopes": [
                    "family:read", "events:read", "shopping:write", "tasks:write", "notes:write",
                    "announcements:write", "pocket_money:write", "pocket_money:manage",
                ],
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["description"] is None
