"""Polling for entity state, plus the event stream.

Two different jobs with two different failure modes, so they are kept apart:

* Entity state is a poll. If one poll fails, the next one fixes it and nothing
  is lost — HA marks entities unavailable in the meantime.
* Events are a log with a cursor. A missed event is gone. So the cursor only
  advances after the events have been dispatched onto the bus, and it is
  persisted so a Home Assistant restart resumes instead of replaying. An entry
  that has no cursor yet starts at the newest event, not at the oldest one
  Tiedenwerk still keeps, and so does one whose cursor is ahead of the log
  because an older backup was restored.

RFC-001 section 7 requires that a restart of *either* system loses nothing.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    TiedenwerkAuthError,
    TiedenwerkClient,
    TiedenwerkError,
    TiedenwerkVersionError,
    async_scope_is_missing,
)
from .const import (
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DOMAIN,
    EVENTS_SCOPE,
    ISSUE_EVENTS_FORBIDDEN,
    KNOWN_EVENTS,
    bus_event_type,
    STORAGE_KEY_CURSOR,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)

# How many pages one poll will drain before leaving the rest for the next one.
# At the server's cap of 100 events per page this is 5,000 events per minute,
# enough to clear a long outage quickly, while still bounding a single cycle so
# a server that always answered `has_more` could not loop forever.
MAX_EVENT_PAGES_PER_CYCLE = 50

# How many consecutive auth rejections before believing the token is really
# dead. One is not enough: see the note in _async_update_data.
AUTH_FAILURES_BEFORE_REAUTH = 2

# Where that count lives.
#
# NOT on the coordinator. A failure during the first refresh fails setup, and
# Home Assistant then retries setup with a brand new coordinator — so a counter
# held here would reset to zero every time and a genuinely revoked token would
# never reach reauth at all. It would retry forever instead, which is a quieter
# but worse failure than the one being fixed. Keyed on the entry so it survives
# both the coordinator and a reload.
AUTH_FAILURE_COUNTS = "auth_failure_counts"

# How long an older Tiedenwerk (no /rewards) goes unasked before the integration
# looks again. Not every poll -- a 404 a minute for a feature that is not
# there -- and not never: a Tiedenwerk updated in place gains the endpoint, and
# the reward sensors then appear without a reload.
REWARDS_RECHECK_SECONDS = 3600

# Which appointments the calendar entity's state is worked out from: what runs
# now, and what comes next within the two weeks the summary looks ahead too.
# The two days back are for an all-day event, which lasts until midnight where
# Home Assistant is; the family's zone may already be on the next day.
# How much older than an empty log's answer an event may be and still count as new.
RESTART_MARGIN = timedelta(seconds=10)
CALENDAR_BACK = timedelta(days=2)
CALENDAR_AHEAD = timedelta(days=14)


def _monotonic() -> float:
    """The recheck clock. A function of its own so a test can move it."""
    return time.monotonic()


def _moment(value: Any) -> datetime | None:
    """A timestamp as a moment, or None if it is not one."""
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    return dt_util.as_utc(parsed) if parsed is not None else None


class TiedenwerkCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Keeps entity state fresh and forwards Tiedenwerk events onto the bus."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: TiedenwerkClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL_SECONDS),
        )
        self.client = client
        self.entry = entry
        self._store: Store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY_CURSOR}.{entry.entry_id}")
        self._cursor: int | None = None
        # Set while the log is read from its very beginning: events from before
        # this moment are passed over instead of fired. See _start_at_newest.
        self._skip_before: datetime | None = None
        self._cursor_loaded = False
        # Set once the token turns out to lack events:read. A token's scopes
        # never change, and entering another token reloads the entry, which
        # builds a new coordinator: so asking again here cannot succeed.
        self._events_forbidden = False
        # The DoorbellWatcher for this entry, set by async_setup_entry. Hung
        # here because the coordinator is the entry's runtime_data.
        self.doorbells: Any = None
        # The appointments around now, as the server sent them, for the calendar
        # entity's state. None until the first read; a later read that fails
        # keeps the last ones, which still say when each of them ends.
        self.upcoming_events: list[dict[str, Any]] | None = None
        self._calendar_failing = False
        # Points, creatures and rewards (GET /rewards), refreshed with every
        # poll. None until read, or while the last read failed. Kept apart
        # from `data`, which is the summary as the server sent it.
        self.rewards: dict[str, Any] | None = None
        # None until the first answer; False when this Tiedenwerk has no
        # /rewards (1.13.0-rc.14 or older): the feature is off, quietly, and
        # asked about again only every REWARDS_RECHECK_SECONDS.
        self.rewards_supported: bool | None = None
        self._rewards_failing = False
        self._rewards_recheck_at: float | None = None
        self._rewards_too_old_logged = False

    async def _load_cursor(self) -> None:
        if self._cursor_loaded:
            return
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            self._cursor = stored.get("after_id")
            self._skip_before = _moment(stored.get("skip_before"))
        self._cursor_loaded = True

    async def _save_cursor(self, after_id: int) -> None:
        self._cursor = after_id
        data: dict[str, Any] = {"after_id": after_id}
        if self._skip_before is not None:
            data["skip_before"] = self._skip_before.isoformat()
        await self._store.async_save(data)

    async def _async_update_data(self) -> dict[str, Any]:
        await self._load_cursor()
        try:
            summary = await self.client.async_get_summary()
        except TiedenwerkAuthError as err:
            # Reauth is a one-way door: Home Assistant stops polling entirely
            # and waits for somebody to re-enter a token. That is right for a
            # revoked token and badly wrong for a passing one.
            #
            # It happened: Tiedenwerk could not reach its database for a few
            # seconds during a restart, answered 401 because "no such token"
            # and "cannot check" shared a code path, and the integration went
            # dark until a human noticed. Tiedenwerk answers 503 now, but this
            # side should not depend on the other side being careful.
            #
            # So a rejection has to persist. Two failed cycles is two minutes
            # of a token being refused, which no restart lasts and no genuinely
            # revoked token survives.
            counts = self.hass.data.setdefault(DOMAIN, {}).setdefault(AUTH_FAILURE_COUNTS, {})
            counts[self.entry.entry_id] = counts.get(self.entry.entry_id, 0) + 1
            if counts[self.entry.entry_id] >= AUTH_FAILURES_BEFORE_REAUTH:
                raise ConfigEntryAuthFailed(str(err)) from err
            raise UpdateFailed(f"authentication rejected, retrying: {err}") from err
        except TiedenwerkError as err:
            raise UpdateFailed(str(err)) from err

        # Got a good answer, so any earlier rejection was transient.
        self.hass.data.get(DOMAIN, {}).get(AUTH_FAILURE_COUNTS, {}).pop(
            self.entry.entry_id, None
        )

        # Event delivery rides the same interval for now. When the WebSocket
        # transport lands this moves to a push subscription; the cursor
        # semantics are identical either way, which is why they live here and
        # not in the transport.
        await self._pump_events()
        await self._refresh_calendar()
        await self._refresh_rewards()
        return summary

    async def _refresh_calendar(self) -> None:
        """Read the appointments around now; never fails the poll.

        The summary's `next_family_event` cannot stand in for this: it has no
        end, does not say whether it lasts all day, and moves on to the next
        appointment the moment one starts.
        """
        now = dt_util.utcnow()
        try:
            self.upcoming_events = await self.client.async_get_calendar_events(
                now - CALENDAR_BACK, now + CALENDAR_AHEAD
            )
        except TiedenwerkError as err:
            level = logging.DEBUG if self._calendar_failing else logging.WARNING
            _LOGGER.log(level, "Could not read Tiedenwerk's calendar: %s", err)
            self._calendar_failing = True
            return
        if self._calendar_failing:
            _LOGGER.info("Tiedenwerk's calendar is readable again")
        self._calendar_failing = False

    async def _refresh_rewards(self) -> None:
        """Read points, creatures and rewards; never fails the poll.

        The summary is what every other entity needs, so a Tiedenwerk without
        rewards, or one whose rewards cannot be read right now, must not make
        it fail. Too old: off, said once at info level, as the doorbells do.
        Anything else: the reward entities go unavailable until the next poll.
        """
        if (
            self.rewards_supported is False
            and self._rewards_recheck_at is not None
            and _monotonic() < self._rewards_recheck_at
        ):
            return
        try:
            self.rewards = await self.client.async_get_rewards()
        except TiedenwerkVersionError:
            if not self._rewards_too_old_logged:
                _LOGGER.info(
                    "This Tiedenwerk has no points and rewards (needs a release newer than "
                    "1.13.0-rc.14); the points, creature and reward request sensors are off"
                )
                self._rewards_too_old_logged = True
            self.rewards_supported = False
            self._rewards_recheck_at = _monotonic() + REWARDS_RECHECK_SECONDS
            self.rewards = None
            return
        except TiedenwerkError as err:
            if not self._rewards_failing:
                _LOGGER.warning("Could not read Tiedenwerk's points and rewards: %s", err)
                self._rewards_failing = True
            else:
                _LOGGER.debug("Could not read Tiedenwerk's points and rewards: %s", err)
            self.rewards = None
            return
        if not isinstance(self.rewards, dict):
            self.rewards = None
            return
        if self._rewards_failing:
            _LOGGER.info("Tiedenwerk's points and rewards are readable again")
        elif self.rewards_supported is False:
            _LOGGER.info("This Tiedenwerk now has points and rewards; adding their sensors")
        self._rewards_failing = False
        self._rewards_too_old_logged = False
        self._rewards_recheck_at = None
        self.rewards_supported = True

    async def _start_at_newest(self) -> bool:
        """Give an entry without a cursor the newest event as its start.

        Asking for events without a cursor returns the oldest retained ones, up
        to 30 days back: adding the integration would fire a month of finished
        tasks at every automation at once. Returns whether there is a cursor.

        A 0 can mean two things. The family has no events yet, or, before
        Tiedenwerk 1.55, the log could not be read; GET /events then answers
        with an empty page, so asking there does not tell them apart either.
        So the entry starts at 0, which gives a new family its first event, and
        remembers when: whatever turns out to be older than that is passed over.
        """
        try:
            info = await self.client.async_get_info() or {}
        except TiedenwerkError as err:
            _LOGGER.debug("Could not read where the events start, will retry: %s", err)
            return False
        scopes = info.get("scopes")
        if isinstance(scopes, list) and EVENTS_SCOPE not in scopes:
            # No cursor is saved, so a token that may read events starts at
            # what is newest then, not at the day this one was entered.
            self._report_events_forbidden()
            return False
        newest = info.get("cursor")
        if not isinstance(newest, int):
            _LOGGER.debug("Tiedenwerk did not say where its events start, will retry")
            return False
        if newest == 0:
            self._skip_before = dt_util.utcnow()
        await self._save_cursor(newest)
        return True

    async def _follow_a_log_that_went_back(self, page: dict[str, Any]) -> None:
        """Move a cursor that is ahead of the log back to its newest event.

        After an older backup was restored, the ids start again below the
        cursor, and nothing would arrive until they had caught up. What the log
        holds by then is not fired: nearly all of it is from before the
        restore, and automations have had it already.
        """
        restart: int | None = None
        if page.get("reset"):
            restart = page.get("cursor")
        elif page.get("reset") is None:
            # A Tiedenwerk before 1.52 does not say it, but /info shows it. A 0
            # is not believed: it is also its answer when it could not look.
            try:
                newest = (await self.client.async_get_info() or {}).get("cursor")
            except TiedenwerkError:
                return
            if isinstance(newest, int) and newest > 0:
                restart = newest
        if isinstance(restart, int) and self._cursor is not None and restart < self._cursor:
            _LOGGER.info(
                "Tiedenwerk's event log went back from %s to %s, probably because a "
                "backup was restored; going on from there",
                self._cursor,
                restart,
            )
            if restart == 0:
                # An empty log says nothing about what a restore may bring back
                # into it: as in _start_at_newest, older events are passed over.
                # Not to the second, a server can hold its first event back
                # for a few and answer 0 until then.
                self._skip_before = dt_util.utcnow() - RESTART_MARGIN
            await self._save_cursor(restart)

    def _report_events_forbidden(self) -> None:
        self._events_forbidden = True
        _LOGGER.warning(
            "No Tiedenwerk events will arrive: the integration token lacks %s", EVENTS_SCOPE
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{ISSUE_EVENTS_FORBIDDEN}_{self.entry.entry_id}",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_EVENTS_FORBIDDEN,
            translation_placeholders={"family": self.entry.title},
        )

    async def _pump_events(self) -> None:
        if self._events_forbidden:
            return
        if self._cursor is None and not await self._start_at_newest():
            return
        for _ in range(MAX_EVENT_PAGES_PER_CYCLE):
            try:
                page = await self.client.async_get_events(after_id=self._cursor)
            except TiedenwerkError as err:
                if isinstance(err, TiedenwerkAuthError) and await async_scope_is_missing(
                    self.client, err, EVENTS_SCOPE
                ):
                    self._report_events_forbidden()
                    return
                # Not fatal: entity state is still good, and the cursor has not
                # moved, so nothing is lost. Next cycle retries from the same point.
                _LOGGER.debug("Event fetch failed, will retry from cursor %s: %s", self._cursor, err)
                return

            ir.async_delete_issue(
                self.hass, DOMAIN, f"{ISSUE_EVENTS_FORBIDDEN}_{self.entry.entry_id}"
            )

            events = page.get("events") or []
            if not events:
                await self._follow_a_log_that_went_back(page)
                return

            if not await self._dispatch(events):
                # Nothing moved the cursor, so asking again would fetch the
                # same page forever. Stop rather than spin.
                return

            if not page.get("has_more"):
                if self._skip_before is not None:
                    # Read to the end: all that follows is new.
                    self._skip_before = None
                    await self._save_cursor(self._cursor)
                return

    def _is_from_before_the_start(self, event: dict[str, Any]) -> bool:
        if self._skip_before is None:
            return False
        occurred = _moment(event.get("occurred_at"))
        return occurred is None or occurred < self._skip_before

    async def _dispatch(self, events: list[dict[str, Any]]) -> bool:
        """Fire one page onto the bus. Returns whether the cursor moved."""
        highest = self._cursor

        for event in events:
            event_type = bus_event_type(event.get("event_type"))
            # The server's key is `id` (DomainEvent in Tiedenwerk's
            # integration-v1.yaml); RFC-001 calls it `event_id`. Both are
            # read: with neither, the cursor would never move and every poll
            # would fire the same page again.
            event_id = event.get("id")
            if not isinstance(event_id, int):
                event_id = event.get("event_id")

            # Belt and braces against re-delivery. The server filters on
            # `id > after`, so this should not trigger — but "no duplicate
            # events" is a promise to every automation a household has written,
            # and it should not rest solely on the other side staying correct.
            # A doubled event means the lights flash twice or a task is created
            # twice, and nobody can diagnose that from the outside.
            if (
                isinstance(event_id, int)
                and self._cursor is not None
                and event_id <= self._cursor
            ):
                _LOGGER.debug("Skipping already-delivered event %s", event_id)
                continue

            if self._is_from_before_the_start(event):
                _LOGGER.debug("Passing over event %s from before the start", event_id)
            elif event_type not in KNOWN_EVENTS:
                # Forward-compatible: a newer Tiedenwerk may emit events this
                # version has never heard of. Ignoring them is correct; caring
                # about them would make every Tiedenwerk upgrade a breaking one.
                _LOGGER.debug("Ignoring unknown event type %s", event_type)
            else:
                self.hass.bus.async_fire(event_type, event.get("payload") or {})

            if isinstance(event_id, int) and (highest is None or event_id > highest):
                highest = event_id

        # Advance only after dispatch. Crashing between fire and save replays
        # an event, which consumers can dedupe on event_id; crashing the other
        # way round would drop it silently, which they cannot.
        if highest is not None and highest != self._cursor:
            await self._save_cursor(highest)
            return True
        return False
