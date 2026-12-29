"""The event stream against a server that behaves like the real one.

Other files hand the coordinator prepared pages. Here GET /events and GET /info
are played by a small stand-in that filters, pages and names its fields as
Tiedenwerk's routes do (webapp/openapi/integration-v1.yaml, DomainEvent), so a
wrong field name or a missing start shows as what a household would see.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.tiedenwerk.api import TiedenwerkAuthError, TiedenwerkConnectionError
from custom_components.tiedenwerk.const import CONF_TOKEN, DOMAIN, STORAGE_KEY_CURSOR

from .conftest import INFO, store_cursor

PAGE = 100


class Server:
    """GET /events and GET /info for one family."""

    def __init__(self, client, count: int, id_field: str = "id", says_reset: bool = True) -> None:
        self.id_field = id_field
        # Whether it is new enough (1.52) to say that a cursor is ahead of its log.
        self.says_reset = says_reset
        self.ids = list(range(1, count + 1))
        # These happened before the test; whatever is added later happens now.
        self.old_ids = set(self.ids)
        # A Tiedenwerk before 1.55 whose database cannot be asked for the log:
        # it answers 200 all the same, with nothing in it.
        self.log_unreadable = False
        self.scopes = ["family:read", "events:read"]
        client.async_get_events.side_effect = self.events
        client.async_get_info.side_effect = self.info

    def _row(self, event_id: int) -> dict:
        now = dt_util.utcnow()
        occurred = now - timedelta(days=9) if event_id in self.old_ids else now
        return {
            self.id_field: event_id,
            "event_type": "tiedenwerk_task_completed",
            "payload_version": 1,
            "payload": {"n": event_id},
            "actor_id": None,
            "source": "app",
            "occurred_at": occurred.isoformat(),
        }

    async def events(self, after_id=None) -> dict:
        if "events:read" not in self.scopes:
            # 401, not 403: what Tiedenwerk answers for a missing scope.
            raise TiedenwerkAuthError("GET /events rejected with HTTP 401", status=401)
        if self.log_unreadable:
            return {
                "events": [],
                "has_more": False,
                "reset": False if self.says_reset else None,
                "cursor": after_id or 0,
            }
        page = [n for n in self.ids if after_id is None or n > after_id][:PAGE]
        newest = max(self.ids, default=0)
        ahead = not page and after_id is not None and newest < after_id
        return {
            "events": [self._row(n) for n in page],
            "has_more": len(page) == PAGE,
            # What the client hands up: None for a server that does not say.
            "reset": ahead if self.says_reset else None,
            "cursor": page[-1] if page else newest if ahead and self.says_reset else after_id,
        }

    async def info(self) -> dict:
        return {**INFO, "scopes": self.scopes, "cursor": 0 if self.log_unreadable else max(self.ids, default=0)}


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


def _issue(hass, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"events_forbidden_{entry.entry_id}")


@pytest.mark.parametrize("id_field", ["id", "event_id"])
async def test_every_event_after_the_cursor_fires_once(
    hass, config_entry, mock_client, hass_storage, fired, id_field
):
    """More than one page, several polls: each once, in order, up to the newest."""
    Server(mock_client, 250, id_field)
    store_cursor(hass_storage, config_entry, 10)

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
        store_cursor(hass_storage, config_entry, cursor)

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
    store_cursor(hass_storage, config_entry, 1)
    mock_client.async_get_events.side_effect = TiedenwerkAuthError("nope", status=401)

    coordinator = await _setup(hass, config_entry, mock_client)
    assert _issue(hass, config_entry) is None

    mock_client.async_get_events.side_effect = server.events
    await coordinator.async_refresh()
    assert fired == [2, 3]


# -- a log that went back ------------------------------------------------


@pytest.mark.parametrize("says_reset", [True, False], ids=["1.52 and newer", "older"])
async def test_after_a_restore_new_events_arrive_and_old_ones_do_not(
    hass, config_entry, mock_client, hass_storage, fired, says_reset
):
    """An older backup was restored: the ids start again below the cursor."""
    server = Server(mock_client, 40, says_reset=says_reset)
    store_cursor(hass_storage, config_entry, 100)

    coordinator = await _setup(hass, config_entry, mock_client)
    assert fired == [], "events from before the restore were fired again"
    key = f"{STORAGE_KEY_CURSOR}.{config_entry.entry_id}"
    assert hass_storage[key]["data"] == {"after_id": 40}

    server.ids.append(41)
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert fired == [41]


async def test_after_a_restore_without_any_events_the_first_one_arrives(
    hass, config_entry, mock_client, hass_storage, fired
):
    server = Server(mock_client, 0)
    store_cursor(hass_storage, config_entry, 100)

    coordinator = await _setup(hass, config_entry, mock_client)
    server.ids.append(1)
    await coordinator.async_refresh()
    assert fired == [1]


async def test_old_events_that_a_restore_brings_into_an_empty_log_do_not_fire(
    hass, config_entry, mock_client, hass_storage, fired
):
    """The log was empty at one poll and a backup with events came back after it."""
    server = Server(mock_client, 0)
    store_cursor(hass_storage, config_entry, 100)
    coordinator = await _setup(hass, config_entry, mock_client)

    server.ids = list(range(1, 41))
    server.old_ids = set(server.ids)
    await coordinator.async_refresh()
    assert fired == []

    server.ids.append(41)
    await coordinator.async_refresh()
    assert fired == [41]


async def test_a_quiet_minute_does_not_move_the_cursor(
    hass, config_entry, mock_client, hass_storage, fired
):
    """No events is what most polls say. That is not a log that went back."""
    server = Server(mock_client, 40, says_reset=False)
    store_cursor(hass_storage, config_entry, 40)

    coordinator = await _setup(hass, config_entry, mock_client)
    await coordinator.async_refresh()
    server.ids += [41, 42]
    await coordinator.async_refresh()
    assert fired == [41, 42]


async def test_an_older_server_that_cannot_look_is_not_a_log_that_went_back(
    hass, config_entry, mock_client, hass_storage, fired
):
    """Up to 1.52, /info answers 0 when it could not read the log.

    Taken for the newest event, it would fire everything still kept.
    """
    server = Server(mock_client, 40, says_reset=False)
    store_cursor(hass_storage, config_entry, 40)

    async def blind_info():
        return {**INFO, "cursor": 0}

    mock_client.async_get_info.side_effect = blind_info
    coordinator = await _setup(hass, config_entry, mock_client)
    await coordinator.async_refresh()
    assert fired == []

    mock_client.async_get_info.side_effect = server.info
    await coordinator.async_refresh()
    assert fired == []


# -- updating from 2.0.0 -------------------------------------------------


async def test_the_first_poll_after_updating_from_2_0_0_fires_nothing(
    hass, config_entry, mock_client, hass_storage, fired
):
    """2.0.0 never saved a cursor, so there is no file, and it starts at now.

    What happened while Home Assistant restarted for the update is not fired
    later either; what happens from then on arrives once.
    """
    server = Server(mock_client, 250)
    key = f"{STORAGE_KEY_CURSOR}.{config_entry.entry_id}"
    assert key not in hass_storage

    coordinator = await _setup(hass, config_entry, mock_client)
    assert fired == []
    assert hass_storage[key]["data"] == {"after_id": 250}

    server.ids += [251, 252]
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert fired == [251, 252]

    # And a restart after that loses nothing.
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    server.ids.append(253)
    await _setup(hass, config_entry, mock_client)
    assert fired == [251, 252, 253]


@pytest.mark.parametrize("events_fail", [False, True])
async def test_a_start_of_0_is_not_believed_while_there_are_events(
    hass, config_entry, mock_client, fired, events_fail
):
    """The same 0 from an older server's /info, at the first poll of all."""
    server = Server(mock_client, 250)

    async def blind_info():
        return {**INFO, "cursor": 0}

    mock_client.async_get_info.side_effect = blind_info
    if events_fail:
        mock_client.async_get_events.side_effect = TiedenwerkConnectionError("restarting")
    coordinator = await _setup(hass, config_entry, mock_client)
    assert fired == []

    mock_client.async_get_info.side_effect = server.info
    mock_client.async_get_events.side_effect = server.events
    await coordinator.async_refresh()
    server.ids.append(251)
    await coordinator.async_refresh()
    assert fired == [251]


@pytest.mark.parametrize("restart", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize("says_reset", [True, False], ids=["1.52", "older"])
async def test_an_empty_page_from_an_unreadable_log_does_not_replay_it(
    hass, config_entry, mock_client, hass_storage, fired, says_reset, restart
):
    """Before 1.55 both /info and /events say "nothing" when they could not look."""
    server = Server(mock_client, 250, says_reset=says_reset)
    server.log_unreadable = True
    coordinator = await _setup(hass, config_entry, mock_client)
    await coordinator.async_refresh()
    if restart:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        coordinator = await _setup(hass, config_entry, mock_client)
    # Happened after the first poll, so it is owed.
    server.ids.append(251)

    server.log_unreadable = False
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert fired == [251]

    server.ids.append(252)
    await coordinator.async_refresh()
    assert fired == [251, 252]
    key = f"{STORAGE_KEY_CURSOR}.{config_entry.entry_id}"
    assert hass_storage[key]["data"] == {"after_id": 252}


async def test_old_events_stay_quiet_when_the_catching_up_is_interrupted(
    hass, config_entry, mock_client, fired
):
    """The log fails again after its first page, and Home Assistant restarts."""
    server = Server(mock_client, 250)
    server.log_unreadable = True
    coordinator = await _setup(hass, config_entry, mock_client)

    async def one_page(after_id=None):
        server.log_unreadable = after_id != 0
        return await server.events(after_id)

    mock_client.async_get_events.side_effect = one_page
    await coordinator.async_refresh()
    assert await hass.config_entries.async_unload(config_entry.entry_id)

    server.log_unreadable = False
    mock_client.async_get_events.side_effect = server.events
    server.ids.append(251)
    await _setup(hass, config_entry, mock_client)
    assert fired == [251]


@pytest.mark.parametrize("restart", [False, True], ids=["running", "restarted"])
async def test_a_family_without_events_gets_its_first_one(
    hass, config_entry, mock_client, fired, restart
):
    server = Server(mock_client, 0)
    coordinator = await _setup(hass, config_entry, mock_client)
    await coordinator.async_refresh()
    if restart:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
    server.ids += [1, 2]
    if restart:
        coordinator = await _setup(hass, config_entry, mock_client)
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert fired == [1, 2]
