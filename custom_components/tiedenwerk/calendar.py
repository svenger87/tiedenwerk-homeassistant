"""calendar.tiedenwerk_family — the household's calendar, in Home Assistant.

Home Assistant uses it in two ways. It asks for arbitrary windows, whatever the
user is looking at, which may be next month: `async_get_events` calls the server
for the window it was given. And it shows one event as the entity's state: `on`
while that event runs, `off` before it.

That one event comes from the appointments around now, which the coordinator
reads with every poll. Which of them is current is worked out from the clock
each time Home Assistant asks, and Home Assistant asks again at the event's
start and end, so the state changes on the minute and not at the next poll.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import TiedenwerkConfigEntry
from .api import TiedenwerkError
from .const import CALENDAR_FAMILY
from .entity import TiedenwerkEntity

# The widest window GET /calendar/events answers.
MAX_WINDOW = timedelta(days=370)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TiedenwerkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([TiedenwerkFamilyCalendar(entry.runtime_data)])


def _parse(value: Any) -> datetime | None:
    """Parse a timestamp from the API, or give up quietly.

    Returns None rather than raising: one malformed row must not take the whole
    calendar down. Home Assistant renders the events it understands and the bad
    one is simply absent, which is far better than an entity that fails to load.
    """
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    # In UTC, where the hours between two times are the hours that pass. Two
    # local times are subtracted and compared by the clock on the wall, which
    # is an hour out across a clock change.
    return dt_util.as_utc(parsed) if parsed else None


def _parse_day(value: Any) -> date | None:
    return dt_util.parse_date(value[:10]) if isinstance(value, str) else None


def _days_from_times(start: datetime, end: datetime) -> tuple[date, date]:
    """The first and last day of an all-day event given only as two times.

    A Tiedenwerk before 1.52 does not send the days. It stored such an event as
    12:00 UTC of its days (a subscribed calendar), as noon in the family's zone,
    or from midnight to the last millisecond before midnight. The twelve hours
    keep the day right when the family's zone is not Home Assistant's. This is
    the rule by which Tiedenwerk itself filled in the days in 1.52.
    """
    noon = (12, 0, 0, 0)

    def at_noon(value: datetime) -> bool:
        return (value.hour, value.minute, value.second, value.microsecond) == noon

    if at_noon(start) and at_noon(end):
        return start.date(), end.date()
    local_start, local_end = dt_util.as_local(start), dt_util.as_local(end)
    if at_noon(local_start) and at_noon(local_end):
        return local_start.date(), local_end.date()
    if end - start >= timedelta(hours=22):
        half = timedelta(hours=12)
        return dt_util.as_local(start + half).date(), dt_util.as_local(end - half).date()
    last = max(start, end - timedelta(milliseconds=1))
    return local_start.date(), dt_util.as_local(last).date()


def _span(row: dict[str, Any]) -> tuple[date, date] | tuple[datetime, datetime] | None:
    """When an event starts and ends, the way Home Assistant counts.

    Dates for an all-day event, times for any other. The end is exclusive in
    Home Assistant, while Tiedenwerk's `ends_on` is the last day the event
    covers, so the day after it is what Home Assistant has to be told.
    """
    start, end = _parse(row.get("start_at")), _parse(row.get("end_at"))
    if not row.get("all_day"):
        return None if start is None or end is None else (start, end)

    # The days themselves, not the date of the times beside them: those are
    # instants, and may be another day in Home Assistant's zone.
    first, last = _parse_day(row.get("starts_on")), _parse_day(row.get("ends_on"))
    if first is None or last is None:
        if start is None or end is None:
            return None
        first, last = _days_from_times(start, end)
    return first, max(first, last) + timedelta(days=1)


def _instant(value: date | datetime) -> datetime:
    """The moment a start or an end is, for comparing. A day begins at midnight."""
    if isinstance(value, datetime):
        return value
    return dt_util.as_utc(dt_util.start_of_local_day(value))


def _to_calendar_event(row: dict[str, Any]) -> CalendarEvent | None:
    """Convert one API row, or None if it cannot be represented."""
    span = _span(row)
    if span is None:
        return None
    start, end = span
    if isinstance(start, datetime) and isinstance(end, datetime) and start <= end:
        start, end = dt_util.as_local(start), dt_util.as_local(end)
        # In the night the clocks go back, 45 minutes can run from 02:30 to
        # 02:15. Home Assistant compares the two by the clock and refuses that,
        # so such an event is shown at its start, without its length.
        end = max(start, end)
    try:
        return CalendarEvent(
            start=start,
            end=end,
            summary=row.get("title") or "",
            description=row.get("description"),
            location=row.get("location"),
            uid=row.get("id"),
        )
    except HomeAssistantError:
        # It ends before it starts, for one.
        return None


class TiedenwerkFamilyCalendar(TiedenwerkEntity, CalendarEntity):
    """The consolidated family calendar."""

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, CALENDAR_FAMILY)

    @property
    def available(self) -> bool:
        # TiedenwerkEntity gates on the key being present in the summary, which
        # this entity does not use. It is available once the appointments have
        # been read: `off` before that would say that nothing is on.
        return (
            self.coordinator.last_update_success
            and self.coordinator.upcoming_events is not None
        )

    @property
    def event(self) -> CalendarEvent | None:
        """The event that is on now, else the next one.

        The first by start that has not ended, as Home Assistant's own
        calendars choose. So it stays until it ends, also when another one has
        started since.
        """
        now = dt_util.utcnow()
        waiting: list[tuple[datetime, dict[str, Any]]] = []
        for row in self.coordinator.upcoming_events or []:
            span = _span(row)
            if span is not None and _instant(span[1]) > now:
                waiting.append((_instant(span[0]), row))
        for _, row in sorted(waiting, key=lambda item: item[0]):
            if (event := _to_calendar_event(row)) is not None:
                return event
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Events overlapping the window Home Assistant asked for.

        A failure is raised, not answered with []: that would render as
        "nothing on", which is indistinguishable from an empty calendar.
        """
        # Tiedenwerk finds an all-day event by the family's days, and Home
        # Assistant's may begin at another moment. So a day more is asked for
        # on either side, as far as the limit allows, and cut off again here.
        start_date, end_date = dt_util.as_utc(start_date), dt_util.as_utc(end_date)
        spare = max(MAX_WINDOW - (end_date - start_date), timedelta(0)) / 2
        margin = min(timedelta(days=1), spare)
        try:
            rows = await self.coordinator.client.async_get_calendar_events(
                start_date - margin, end_date + margin
            )
        except TiedenwerkError as err:
            # The error Home Assistant's calendar expects and shows as one.
            raise HomeAssistantError(f"Could not read Tiedenwerk's calendar: {err}") from err
        events = []
        for row in rows:
            span = _span(row)
            if span is None:
                continue
            start, end = _instant(span[0]), _instant(span[1])
            # A reminder without a length is on at its own moment.
            if start < end_date and (end > start_date or start == end >= start_date):
                if (event := _to_calendar_event(row)) is not None:
                    events.append(event)
        return events
