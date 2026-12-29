"""The family calendar, as Home Assistant's calendar shows it.

Rows are written as GET /calendar/events sends them: an all-day event carries
its first and last day, both inclusive, beside the family's midnight and the
last millisecond of the last day.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.tiedenwerk.api import TiedenwerkConnectionError

CALENDAR = "calendar.tiedenwerk_family_calendar"
BERLIN = "Europe/Berlin"


def _timed(title: str, start: str, end: str) -> dict:
    return {
        "id": f"id-{title}", "title": title, "description": None, "location": None,
        "start_at": start, "end_at": end,
        "all_day": False, "starts_on": None, "ends_on": None, "person_id": None,
    }


def _all_day(title: str, first: str, last: str, zone: str = BERLIN) -> dict:
    tz = ZoneInfo(zone)
    start = datetime.fromisoformat(first).replace(tzinfo=tz)
    after = (datetime.fromisoformat(last) + timedelta(days=1)).replace(tzinfo=tz)
    end = after.astimezone(UTC) - timedelta(milliseconds=1)
    return {
        **_timed(title, start.astimezone(UTC).isoformat(), end.isoformat()),
        "all_day": True, "starts_on": first, "ends_on": last,
    }


def _before_1_52(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in ("starts_on", "ends_on")}


class Calendar:
    """GET /calendar/events: overlap, all-day events by the family's days."""

    def __init__(self, client, rows: list[dict], zone: str = BERLIN) -> None:
        self.rows, self.zone = rows, ZoneInfo(zone)
        client.async_get_calendar_events.side_effect = self.get

    async def get(self, start: datetime, end: datetime) -> list[dict]:
        assert end - start <= timedelta(days=370)
        first = start.astimezone(self.zone).date().isoformat()
        last = (end - timedelta(milliseconds=1)).astimezone(self.zone).date().isoformat()

        def overlaps(row: dict) -> bool:
            if row["all_day"] and row.get("starts_on"):
                return row["starts_on"] <= last and row["ends_on"] >= first
            return (
                datetime.fromisoformat(row["start_at"]) < end
                and datetime.fromisoformat(row["end_at"]) > start
            )

        return [row for row in self.rows if overlaps(row)]


@pytest.fixture
async def berlin(hass):
    await hass.config.async_set_time_zone(BERLIN)


async def _start(hass, entry, client):
    entry.add_to_hass(hass)
    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def _the_clock_says(hass, freezer, moment: str) -> None:
    """Time passes and nothing is polled: only what waits for the clock runs."""
    freezer.move_to(moment)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def _between(hass, start: str, end: str) -> list[dict]:
    answer = await hass.services.async_call(
        "calendar", "get_events",
        {"entity_id": CALENDAR, "start_date_time": start, "end_date_time": end},
        blocking=True, return_response=True,
    )
    return answer[CALENDAR]["events"]


# -- the days of an all-day event -----------------------------------------


@pytest.mark.parametrize("shape", [lambda row: row, _before_1_52], ids=["1.52", "older"])
@pytest.mark.parametrize(
    ("first", "last", "start", "end"),
    [
        ("2026-08-10", "2026-08-14", "2026-08-10", "2026-08-15"),
        ("2026-08-10", "2026-08-10", "2026-08-10", "2026-08-11"),
        # Over both clock changes, and the 25- and 23-hour days themselves.
        ("2026-10-24", "2026-10-26", "2026-10-24", "2026-10-27"),
        ("2026-10-25", "2026-10-25", "2026-10-25", "2026-10-26"),
        ("2026-03-29", "2026-03-29", "2026-03-29", "2026-03-30"),
    ],
)
async def test_an_all_day_event_lasts_through_its_last_day(
    hass, berlin, config_entry, mock_client, shape, first, last, start, end
):
    Calendar(mock_client, [shape(_all_day("Ferien", first, last))])
    await _start(hass, config_entry, mock_client)

    events = await _between(hass, "2026-03-01 00:00:00", "2026-12-01 00:00:00")
    assert [(e["start"], e["end"]) for e in events] == [(start, end)]


@pytest.mark.parametrize(
    ("start_at", "end_at"),
    [
        # A subscribed calendar, before Tiedenwerk 1.52: 12:00 UTC of each day.
        ("2026-08-10T12:00:00+00:00", "2026-08-11T12:00:00+00:00"),
        # Google: noon in the family's zone.
        ("2026-08-10T10:00:00+00:00", "2026-08-11T10:00:00+00:00"),
        # Midnight to the next midnight, and a family one zone to the west.
        ("2026-08-09T22:00:00+00:00", "2026-08-11T22:00:00+00:00"),
        ("2026-08-09T23:00:00+00:00", "2026-08-11T22:59:59.999+00:00"),
    ],
)
async def test_the_days_an_older_server_only_implied(
    hass, berlin, config_entry, mock_client, start_at, end_at
):
    row = {**_timed("Ferien", start_at, end_at), "all_day": True}
    mock_client.async_get_calendar_events.return_value = [_before_1_52(row)]
    await _start(hass, config_entry, mock_client)

    (event,) = await _between(hass, "2026-08-01 00:00:00", "2026-09-01 00:00:00")
    assert (event["start"], event["end"]) == ("2026-08-10", "2026-08-12")


async def test_the_familys_days_count_not_home_assistants(hass, config_entry, mock_client):
    """Home Assistant left on UTC, the family in Auckland: still the 10th."""
    await hass.config.async_set_time_zone("UTC")
    Calendar(
        mock_client, [_all_day("Geburtstag", "2026-08-10", "2026-08-10", "Pacific/Auckland")],
        "Pacific/Auckland",
    )
    await _start(hass, config_entry, mock_client)

    (event,) = await _between(hass, "2026-08-10 00:00:00", "2026-08-11 00:00:00")
    assert (event["start"], event["end"]) == ("2026-08-10", "2026-08-11")
    assert await _between(hass, "2026-08-11 00:00:00", "2026-08-12 00:00:00") == []
    assert await _between(hass, "2026-08-09 00:00:00", "2026-08-10 00:00:00") == []


async def test_a_short_window_at_midnight_finds_the_day_that_begins(
    hass, berlin, config_entry, mock_client
):
    """A calendar trigger asks for a few minutes at a time. The family is in New
    York, where it is still the 9th when the 10th begins in Home Assistant."""
    Calendar(
        mock_client, [_all_day("Geburtstag", "2026-08-10", "2026-08-10", "America/New_York")],
        "America/New_York",
    )
    await _start(hass, config_entry, mock_client)
    assert len(await _between(hass, "2026-08-10 00:00:00", "2026-08-10 00:15:00")) == 1


async def test_the_widest_window_is_still_asked_for(hass, berlin, config_entry, mock_client):
    Calendar(mock_client, [_all_day("Ferien", "2026-08-10", "2026-08-14")])
    await _start(hass, config_entry, mock_client)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    entity = hass.data["calendar"].get_entity(CALENDAR)
    assert len(await entity.async_get_events(hass, start, start + timedelta(days=370))) == 1


# -- timed events ----------------------------------------------------------


async def test_timed_events_keep_their_times(hass, berlin, config_entry, mock_client):
    Calendar(
        mock_client,
        [
            _timed("Nacht", "2026-08-10T20:00:00+00:00", "2026-08-11T04:00:00+00:00"),
            # 25 October, the clocks go back at 03:00: two hours, not one.
            _timed("Umstellung", "2026-10-24T23:30:00+00:00", "2026-10-25T01:30:00+00:00"),
        ],
    )
    await _start(hass, config_entry, mock_client)

    events = await _between(hass, "2026-08-01 00:00:00", "2026-12-01 00:00:00")
    assert [(e["start"], e["end"]) for e in events] == [
        ("2026-08-10T22:00:00+02:00", "2026-08-11T06:00:00+02:00"),
        ("2026-10-25T01:30:00+02:00", "2026-10-25T02:30:00+01:00"),
    ]


async def test_an_event_inside_the_hour_that_comes_twice_is_shown(
    hass, berlin, config_entry, mock_client
):
    """02:30 to 02:15 on the clock. Home Assistant can't hold that; the event
    is there all the same, at its start."""
    Calendar(
        mock_client,
        [_timed("Nachtdienst", "2026-10-25T00:30:00+00:00", "2026-10-25T01:15:00+00:00")],
    )
    await _start(hass, config_entry, mock_client)

    (event,) = await _between(hass, "2026-10-24 00:00:00", "2026-10-27 00:00:00")
    assert event["start"] == "2026-10-25T02:30:00+02:00"


async def test_one_broken_row_does_not_hide_the_others(hass, berlin, config_entry, mock_client):
    mock_client.async_get_calendar_events.return_value = [
        _timed("rückwärts", "2026-08-10T10:00:00+00:00", "2026-08-10T09:00:00+00:00"),
        _timed("kaputt", "morgen", "2026-08-10T09:00:00+00:00"),
        _timed("Physio", "2026-08-10T10:00:00+00:00", "2026-08-10T11:00:00+00:00"),
    ]
    await _start(hass, config_entry, mock_client)
    events = await _between(hass, "2026-08-10 00:00:00", "2026-08-11 00:00:00")
    assert [e["summary"] for e in events] == ["Physio"]


async def test_a_calendar_that_cannot_be_read_is_an_error_not_an_empty_one(
    hass, berlin, config_entry, mock_client
):
    await _start(hass, config_entry, mock_client)
    mock_client.async_get_calendar_events.side_effect = TiedenwerkConnectionError("restarting")
    with pytest.raises(HomeAssistantError, match="calendar"):
        await _between(hass, "2026-08-10 00:00:00", "2026-08-11 00:00:00")


# -- the entity's state ----------------------------------------------------


async def test_the_state_follows_the_clock_between_polls(
    hass, berlin, config_entry, mock_client, freezer
):
    """On at the start, on until the end, and then the next event."""
    freezer.move_to("2026-08-10T09:59:30+00:00")
    Calendar(
        mock_client,
        [
            _timed("Physio", "2026-08-10T10:00:00+00:00", "2026-08-10T12:30:00+00:00"),
            _timed("Elternabend", "2026-08-10T17:00:00+00:00", "2026-08-10T18:00:00+00:00"),
        ],
    )
    await _start(hass, config_entry, mock_client)
    # No poll from here on: what changes the state is the clock.
    config_entry.runtime_data.update_interval = None
    await config_entry.runtime_data.async_refresh()
    reads = mock_client.async_get_calendar_events.await_count

    state = hass.states.get(CALENDAR)
    assert (state.state, state.attributes["message"]) == ("off", "Physio")

    await _the_clock_says(hass, freezer, "2026-08-10T10:00:01+00:00")
    assert hass.states.get(CALENDAR).state == "on"

    # An hour in, which is as long as every event used to be.
    await _the_clock_says(hass, freezer, "2026-08-10T12:29:59+00:00")
    state = hass.states.get(CALENDAR)
    assert (state.state, state.attributes["message"]) == ("on", "Physio")
    assert state.attributes["end_time"] == "2026-08-10 14:30:00"

    await _the_clock_says(hass, freezer, "2026-08-10T12:30:01+00:00")
    state = hass.states.get(CALENDAR)
    assert (state.state, state.attributes["message"]) == ("off", "Elternabend")
    assert mock_client.async_get_calendar_events.await_count == reads


async def test_a_running_event_survives_a_poll(
    hass, berlin, config_entry, mock_client, freezer
):
    """The summary has gone on to the next appointment by then; this must not."""
    freezer.move_to("2026-08-10T10:30:00+00:00")
    Calendar(
        mock_client,
        [
            _timed("Physio", "2026-08-10T10:00:00+00:00", "2026-08-10T12:00:00+00:00"),
            _timed("Elternabend", "2026-08-10T17:00:00+00:00", "2026-08-10T18:00:00+00:00"),
        ],
    )
    await _start(hass, config_entry, mock_client)
    await config_entry.runtime_data.async_refresh()
    state = hass.states.get(CALENDAR)
    assert (state.state, state.attributes["message"]) == ("on", "Physio")


@pytest.mark.parametrize("shape", [lambda row: row, _before_1_52], ids=["1.52", "older"])
async def test_a_holiday_is_on_until_the_end_of_its_last_day(
    hass, berlin, config_entry, mock_client, freezer, shape
):
    freezer.move_to("2026-08-14T10:00:00+00:00")
    Calendar(mock_client, [shape(_all_day("Ferien", "2026-08-10", "2026-08-14"))])
    await _start(hass, config_entry, mock_client)
    state = hass.states.get(CALENDAR)
    assert state.state == "on"
    assert state.attributes["all_day"] is True
    assert state.attributes["end_time"] == "2026-08-15 00:00:00"

    config_entry.runtime_data.update_interval = None
    await config_entry.runtime_data.async_refresh()
    await _the_clock_says(hass, freezer, "2026-08-14T21:59:59+00:00")
    assert hass.states.get(CALENDAR).state == "on"
    await _the_clock_says(hass, freezer, "2026-08-14T22:00:01+00:00")
    assert hass.states.get(CALENDAR).state == "off"


async def test_two_events_that_overlap_leave_no_gap(
    hass, berlin, config_entry, mock_client, freezer
):
    freezer.move_to("2026-08-10T10:30:00+00:00")
    Calendar(
        mock_client,
        [
            _timed("Physio", "2026-08-10T10:00:00+00:00", "2026-08-10T12:00:00+00:00"),
            _timed("Kochen", "2026-08-10T11:00:00+00:00", "2026-08-10T13:00:00+00:00"),
        ],
    )
    await _start(hass, config_entry, mock_client)
    config_entry.runtime_data.update_interval = None
    await config_entry.runtime_data.async_refresh()

    await _the_clock_says(hass, freezer, "2026-08-10T12:00:01+00:00")
    state = hass.states.get(CALENDAR)
    assert (state.state, state.attributes["message"]) == ("on", "Kochen")
    await _the_clock_says(hass, freezer, "2026-08-10T13:00:01+00:00")
    assert hass.states.get(CALENDAR).state == "off"


async def test_a_failed_read_keeps_what_is_known(
    hass, berlin, config_entry, mock_client, freezer
):
    """Neither the running event nor the sensors go away over it."""
    freezer.move_to("2026-08-10T10:30:00+00:00")
    calendar = Calendar(
        mock_client, [_timed("Physio", "2026-08-10T10:00:00+00:00", "2026-08-10T12:00:00+00:00")]
    )
    mock_client.async_get_calendar_events.side_effect = TiedenwerkConnectionError("restarting")
    await _start(hass, config_entry, mock_client)
    coordinator = config_entry.runtime_data
    assert coordinator.last_update_success
    # Never read yet, which is not the same as "nothing is on".
    assert hass.states.get(CALENDAR).state == "unavailable"

    mock_client.async_get_calendar_events.side_effect = calendar.get
    await coordinator.async_refresh()
    assert hass.states.get(CALENDAR).state == "on"

    mock_client.async_get_calendar_events.side_effect = TiedenwerkConnectionError("restarting")
    await coordinator.async_refresh()
    assert hass.states.get(CALENDAR).state == "on"
    assert hass.states.get("sensor.tiedenwerk_shopping_items").state == "3"


async def test_the_day_follows_home_assistant_when_the_family_is_already_further(
    hass, config_entry, mock_client, freezer
):
    """23:30 on the 10th in Home Assistant is the 11th for the family, but the
    10th's event lasts until midnight here."""
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to("2026-08-10T23:30:00+00:00")
    Calendar(mock_client, [_all_day("Geburtstag", "2026-08-10", "2026-08-10")])
    await _start(hass, config_entry, mock_client)
    assert hass.states.get(CALENDAR).state == "on"
    entity = hass.data["calendar"].get_entity(CALENDAR)
    assert entity.event.start == date(2026, 8, 10)
