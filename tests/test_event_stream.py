"""The event stream against a server that behaves like the real one.

Other files hand the coordinator prepared pages. Here GET /events and GET /info
are played by a small stand-in that filters, pages and names its fields as
Tiedenwerk's routes do (webapp/openapi/integration-v1.yaml, DomainEvent), so a
wrong field name or a missing start shows as what a household would see.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir

from custom_components.tiedenwerk.api import TiedenwerkAuthError, TiedenwerkConnectionError
from custom_components.tiedenwerk.const import CONF_TOKEN, DOMAIN, STORAGE_KEY_CURSOR

from .conftest import INFO

PAGE = 100


class Server:
    """GET /events and GET /info for one family."""

    def __init__(self, client, count: int, id_field: str = "id") -> None:
        self.id_field = id_field
        self.ids = list(range(1, count + 1))
        self.scopes = ["family:read", "events:read"]
        client.async_get_events.side_effect = self.events
        client.async_get_info.side_effect = self.info

    def _row(self, event_id: int) -> dict:
        return {
            self.id_field: event_id,
            "event_type": "tiedenwerk_task_completed",
            "payload_version": 1,
            "payload": {"n": event_id},
            "actor_id": None,
            "source": "app",
            "occurred_at": "2026-12-20T08:00:00Z",
        }

    async def events(self, after_id=None) -> dict:
        if "events:read" not in self.scopes:
            # 401, not 403: what Tiedenwerk answers for a missing scope.
            raise TiedenwerkAuthError("GET /events rejected with HTTP 401", status=401)
        page = [n for n in self.ids if after_id is None or n > after_id][:PAGE]
        return {"events": [self._row(n) for n in page], "has_more": len(page) == PAGE}

    async def info(self) -> dict:
        return {**INFO, "scopes": self.scopes, "cursor": max(self.ids, default=0)}


@pytest.fixture
def fired(hass) -> list[int]:
    seen: list[int] = []

    @callback
    def _listen(event):
        seen.append(event.data["n"])

    hass.bus.async_listen("tiedenwerk_task_completed", _listen)
    return seen


async def _setup(hass, entry, client):
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        entry.add_to_hass(hass)
    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry.runtime_data


def _store_cursor(hass_storage, entry, after_id: int) -> None:
    key = f"{STORAGE_KEY_CURSOR}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1, "minor_version": 1, "key": key, "data": {"after_id": after_id},
    }


def _issue(hass, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"events_forbidden_{entry.entry_id}")


@pytest.mark.parametrize("id_field", ["id", "event_id"])
async def test_every_event_after_the_cursor_fires_once(
    hass, config_entry, mock_client, hass_storage, fired, id_field
):
    """More than one page, several polls: each once, in order, up to the newest."""
    Server(mock_client, 250, id_field)
    _store_cursor(hass_storage, config_entry, 10)

    coordinator = await _setup(hass, config_entry, mock_client)
    for _ in range(3):
        await coordinator.async_refresh()

    assert fired == list(range(11, 251))
    assert mock_client.async_get_events.await_args.kwargs == {"after_id": 250}
    assert hass_storage[f"{STORAGE_KEY_CURSOR}.{config_entry.entry_id}"]["data"] == {"after_id": 250}


async def test_a_new_entry_starts_with_what_happens_next(
    hass, config_entry, mock_client, fired
):
    server = Server(mock_client, 250)

    coordinator = await _setup(hass, config_entry, mock_client)
    assert fired == [], "events from before the integration was added were fired"

    server.ids.append(251)
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert fired == [251]


async def test_a_new_entry_that_cannot_read_the_start_does_not_replay(
    hass, config_entry, mock_client, fired
):
    """/info failing once must delay the start, not fall back to the oldest event."""
    server = Server(mock_client, 250)
    mock_client.async_get_info.side_effect = TiedenwerkConnectionError("restarting")

    coordinator = await _setup(hass, config_entry, mock_client)
    assert coordinator.last_update_success
    mock_client.async_get_events.assert_not_awaited()

    mock_client.async_get_info.side_effect = server.info
    await coordinator.async_refresh()
    server.ids.append(251)
    await coordinator.async_refresh()
    assert fired == [251]


@pytest.mark.parametrize("cursor", [None, 10])
async def test_a_token_without_events_read_is_said_and_not_asked_again(
    hass, config_entry, mock_client, hass_storage, fired, cursor
):
    server = Server(mock_client, 20)
    server.scopes = ["family:read"]
    if cursor is not None:
        _store_cursor(hass_storage, config_entry, cursor)

    coordinator = await _setup(hass, config_entry, mock_client)
    assert config_entry.state is ConfigEntryState.LOADED
    issue = _issue(hass, config_entry)
    assert issue is not None
    assert issue.translation_key == "events_forbidden"

    asked = mock_client.async_get_events.await_count + mock_client.async_get_info.await_count
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert (
        mock_client.async_get_events.await_count + mock_client.async_get_info.await_count == asked
    )

    # Another token, as Reconfigure stores it: a reload, events, no notice.
    server.scopes = ["family:read", "events:read"]
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_TOKEN: "kbi_other"}
    )
    coordinator = await _setup(hass, config_entry, mock_client)
    assert _issue(hass, config_entry) is None
    server.ids.append(21)
    await coordinator.async_refresh()
    assert fired == ([21] if cursor is None else list(range(11, 22)))


async def test_a_refusal_that_is_not_about_the_scope_is_retried(
    hass, config_entry, mock_client, hass_storage, fired
):
    server = Server(mock_client, 3)
    _store_cursor(hass_storage, config_entry, 1)
    mock_client.async_get_events.side_effect = TiedenwerkAuthError("nope", status=401)

    coordinator = await _setup(hass, config_entry, mock_client)
    assert _issue(hass, config_entry) is None

    mock_client.async_get_events.side_effect = server.events
    await coordinator.async_refresh()
    assert fired == [2, 3]
