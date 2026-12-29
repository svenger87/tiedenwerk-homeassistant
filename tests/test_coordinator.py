"""Polling and the event cursor.

The cursor is the part worth testing hardest. A missed poll costs nothing —
the next one fixes it. A missed event is gone for good, so the ordering
guarantee ("dispatch, then advance") is a correctness property, not a detail.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.tiedenwerk.api import TiedenwerkAuthError, TiedenwerkConnectionError
from custom_components.tiedenwerk.const import DOMAIN

from .conftest import store_cursor


@pytest.fixture(autouse=True)
def an_entry_that_has_a_cursor(hass_storage, config_entry):
    """How an entry without one starts is test_event_stream.py's subject."""
    store_cursor(hass_storage, config_entry, 0)


def _event(event_id: int, event_type: str = "tiedenwerk_task_completed", **payload):
    return {
        "event_id": event_id,
        "event_type": event_type,
        "payload": payload or {"task_id": "t1"},
    }


async def test_known_events_reach_the_bus(hass, config_entry, mock_client):
    """An automation triggers on `platform: event`, so the type is fired verbatim."""
    seen = []
    hass.bus.async_listen("tiedenwerk_task_completed", lambda e: seen.append(e.data))

    mock_client.async_get_events.return_value = {"events": [_event(1, task_id="t-42")], "has_more": False}
    config_entry.add_to_hass(hass)
    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=mock_client):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert seen == [{"task_id": "t-42"}]


async def test_an_event_under_the_servers_old_name_arrives_under_the_new_one(
    hass, config_entry, mock_client
):
    """Event rows are stored with their type, so a server keeps sending the
    names from before the rename. An automation must only ever need one name."""
    seen_new, seen_old = [], []
    hass.bus.async_listen("tiedenwerk_task_completed", lambda e: seen_new.append(e.data))
    hass.bus.async_listen("kinboard_task_completed", lambda e: seen_old.append(e.data))

    mock_client.async_get_events.return_value = {
        "events": [_event(1, "kinboard_task_completed", task_id="t-7")],
        "has_more": False,
    }
    config_entry.add_to_hass(hass)
    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=mock_client):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert seen_new == [{"task_id": "t-7"}]
    assert seen_old == []


async def test_an_unknown_event_type_is_skipped_but_still_advances_the_cursor(
    hass, config_entry, mock_client
):
    """A newer Tiedenwerk may emit events this version has never heard of.

    Ignoring them is right. Refusing to move past them would wedge the cursor
    permanently and stop every later event — which would make any Tiedenwerk
    upgrade a breaking one.
    """
    mock_client.async_get_events.return_value = {"events": [
        _event(7, "tiedenwerk_something_from_the_future")
    ], "has_more": False}
    config_entry.add_to_hass(hass)
    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=mock_client):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    mock_client.async_get_events.reset_mock()
    mock_client.async_get_events.return_value = {"events": [], "has_more": False}
    await coordinator.async_refresh()

    mock_client.async_get_events.assert_awaited_once_with(after_id=7)


async def test_the_cursor_resumes_rather_than_replays(hass, config_entry, mock_client):
    """RFC-001 section 7: a restart of either system loses nothing."""
    mock_client.async_get_events.return_value = {"events": [_event(3), _event(5), _event(4)], "has_more": False}
    config_entry.add_to_hass(hass)
    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=mock_client):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    mock_client.async_get_events.reset_mock()
    mock_client.async_get_events.return_value = {"events": [], "has_more": False}
    await coordinator.async_refresh()

    # The highest id seen, not the last one in the list.
    mock_client.async_get_events.assert_awaited_once_with(after_id=5)


async def test_a_failed_event_fetch_leaves_entities_alone(hass, config_entry, mock_client):
    """Entity state is still good and the cursor has not moved, so nothing is lost."""
    mock_client.async_get_events.side_effect = TiedenwerkConnectionError("flaky")
    config_entry.add_to_hass(hass)
    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=mock_client):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.last_update_success


async def test_one_rejection_does_not_disable_the_integration(
    hass, config_entry, mock_client
):
    """The failure that took a real household's board off the air.

    Tiedenwerk could not reach its database for a few seconds during a restart
    and answered 401, because "no such token" and "cannot check" shared a code
    path. Reauth stops polling until a person intervenes, so a passing 401
    disabled the integration until somebody noticed the sensors had gone.
    """
    mock_client.async_get_summary.side_effect = TiedenwerkAuthError("database was restarting")
    config_entry.add_to_hass(hass)
    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=mock_client):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    # Not loaded — but asking to retry, not asking for a new token.
    assert not [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"].get("source") == "reauth"
    ]


async def test_a_dead_token_asks_for_reauth_instead_of_looping(
    hass, config_entry, mock_client
):
    """A rejection that persists is a real one.

    Tiedenwerk tokens are designed to be rotated, so this is a routine path — it
    just has to take more than one refused poll to get here.
    """
    mock_client.async_get_summary.side_effect = TiedenwerkAuthError("revoked")
    config_entry.add_to_hass(hass)

    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=mock_client):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        # A second refusal, inside the patch so no real client is built.
        await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()

    assert any(
        flow["context"].get("source") == "reauth"
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    )
