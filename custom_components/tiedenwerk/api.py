"""Thin client for the Tiedenwerk Integration API.

Deliberately thin: it knows how to authenticate, how to raise the two errors
the config flow needs to distinguish, and nothing about Home Assistant. That
keeps it testable without a running HA instance, and it is the piece the Bridge
will need to reimplement in another language, so the surface stays small.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

import aiohttp
from yarl import URL

from .const import API_BASE_PATH

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)


class TiedenwerkError(Exception):
    """Base class for every failure this client raises."""


class TiedenwerkAuthError(TiedenwerkError):
    """The token was rejected, or lacks the scope for this call.

    Separate from TiedenwerkConnectionError because the config flow must react
    differently: a bad token needs reauth, an unreachable host needs a retry.

    `status` is the HTTP status. Tiedenwerk answers 401 for a dead token and
    for a missing scope alike, so a 401 on its own does not say which it was;
    `async_scope_is_missing` does.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class TiedenwerkConnectionError(TiedenwerkError):
    """Tiedenwerk could not be reached, or answered in a way we cannot parse."""


class TiedenwerkVersionError(TiedenwerkError):
    """Tiedenwerk is reachable but too old to serve the Integration API."""


class TiedenwerkRequestError(TiedenwerkConnectionError):
    """Tiedenwerk understood the request and refused it (HTTP 400 or 409).

    Carries the server's own explanation. "400 Bad Request" alone told nobody
    that the server wanted a field under a different name, which is exactly
    how add_pocket_money and dismiss_attention failed for their first months.

    A subclass of the connection error only so that every caller which already
    handled a 400 as one keeps doing so unchanged; the service handler is the
    one place that catches it separately.

    A 409 is the same kind of answer: Tiedenwerk read the request and says why it
    will not do it now ("not enough points for that reward"). It used to fall
    through to a bare "409 Conflict"; now it carries Tiedenwerk's reason too.
    `status` says which of the two it was.
    """

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class TiedenwerkRateLimitError(TiedenwerkConnectionError):
    """Tiedenwerk is rate limiting this call (HTTP 429).

    Its own type because a 429 is expected, not a fault: show_camera allows
    five calls per ten minutes per token, and a doorbell rung six times in a
    row should not read as Tiedenwerk being down. `retry_after` is the server's
    Retry-After in seconds, when it sent one.
    """

    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class TiedenwerkClient:
    """Talks to one Tiedenwerk instance with one integration token."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        token: str,
    ) -> None:
        self._session = session
        self._base = URL(base_url.rstrip("/"))
        self._token = token

    @property
    def base_url(self) -> str:
        return str(self._base)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        url = self._base.with_path(f"{API_BASE_PATH}{path}")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        # Every write carries an idempotency key. HA automations retry, and a
        # retried "add milk" must not add milk twice (RFC-001 section 3).
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key

        try:
            async with self._session.request(
                method, url, headers=headers, json=json, params=params,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status in (401, 403):
                    raise TiedenwerkAuthError(
                        f"{method} {path} rejected with HTTP {response.status}",
                        status=response.status,
                    )
                if response.status == 404:
                    # A 404 on the versioned base path means this Tiedenwerk
                    # predates the Integration API, not that the item is
                    # missing. Distinguishing the two is what stops the user
                    # chasing a phantom configuration problem.
                    raise TiedenwerkVersionError(
                        f"{path} not found — this Tiedenwerk may be older than the "
                        "Integration API"
                    )
                if response.status in (400, 409):
                    reason = None
                    try:
                        body = await response.json(content_type=None)
                        if isinstance(body, dict):
                            reason = body.get("error")
                    except (ValueError, aiohttp.ClientError):
                        pass
                    raise TiedenwerkRequestError(
                        str(reason)
                        if reason
                        else f"{method} {path} rejected with HTTP {response.status}",
                        status=response.status,
                    )
                if response.status == 429:
                    try:
                        retry_after = int(response.headers.get("Retry-After", ""))
                    except ValueError:
                        retry_after = None
                    raise TiedenwerkRateLimitError(
                        f"{method} {path} rate limited", retry_after=retry_after
                    )
                response.raise_for_status()
                if response.content_type == "application/json":
                    return await response.json()
                return None
        except aiohttp.ClientResponseError as err:
            raise TiedenwerkConnectionError(f"{method} {path} failed: {err}") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise TiedenwerkConnectionError(f"{method} {path} unreachable: {err}") from err

    # -- reads ------------------------------------------------------------

    async def async_get_info(self) -> dict[str, Any]:
        """Identify the instance and the token.

        Returns the Tiedenwerk version, the family, and the scopes this token
        actually carries — which is what lets the config flow tell someone up
        front that their token cannot create tasks, rather than letting the
        service call fail later.
        """
        return await self._request("GET", "/info")

    async def async_get_summary(self) -> dict[str, Any]:
        """One call backing every sensor.

        Deliberately a single endpoint rather than one per entity: HA polls on
        a fixed interval, and eight requests where one would do is eight times
        the load on a self-hosted stack that may be a Raspberry Pi.
        """
        payload = await self._request("GET", "/family/summary")
        # The endpoint wraps the sensor values: {summary, generated_at, today,
        # tomorrow}. Entities read `shopping_items` and friends straight off
        # coordinator.data, so the envelope is unwrapped here rather than in
        # every entity. Returning the envelope left every sensor unavailable —
        # found on the first real setup, because nothing below this line has an
        # opinion about the shape.
        if isinstance(payload, dict) and isinstance(payload.get("summary"), dict):
            return payload["summary"]
        return payload if isinstance(payload, dict) else {}

    async def async_get_calendar_events(
        self, start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        """Calendar events overlapping a window.

        Both bounds are sent explicitly because the server requires them — it
        refuses to guess, on the grounds that "today" and "everything" are both
        plausible defaults and differ enormously in cost.

        Not served from the summary: a CalendarEntity is asked for whatever
        window the user is looking at, which the summary never describes.
        """
        payload = await self._request(
            "GET",
            "/calendar/events",
            params={"start": start.isoformat(), "end": end.isoformat()},
        )
        return payload.get("events", []) if isinstance(payload, dict) else []

    async def async_get_events(self, after_id: int | None = None) -> dict[str, Any]:
        """Fetch one page of domain events after a cursor.

        The cursor is the monotonic domain_events id (RFC-001 section 6.2), not
        a timestamp — timestamps collide under concurrency and cannot be
        compared reliably.

        Returns the envelope rather than only the rows, because `has_more`
        carries something the caller cannot reconstruct. The server caps a page
        at 100 events and sets the flag to mean "come back immediately rather
        than waiting for your next poll"; ignoring it meant a consumer that had
        been offline for a few hours caught up at 100 events per minute.

        `reset` is True when `after_id` is beyond the newest event there is
        (an older backup was restored, or the events up to it have expired);
        `cursor` is then where to go on from. A Tiedenwerk before 1.52 never
        says, which is None rather than False: the caller has to look itself.
        """
        # names=tiedenwerk: the server sends tiedenwerk_* event types. A server
        # from before the rename ignores the parameter and sends kinboard_*,
        # which const.py translates, so both kinds of server work.
        params: dict[str, Any] = {"names": "tiedenwerk"}
        if after_id is not None:
            params["after"] = after_id
        payload = await self._request("GET", "/events", params=params)
        if not isinstance(payload, dict):
            return {"events": [], "has_more": False, "reset": None, "cursor": None}
        reset = payload.get("reset")
        cursor = payload.get("cursor")
        return {
            "events": payload.get("events") or [],
            "has_more": bool(payload.get("has_more")),
            "reset": reset if isinstance(reset, bool) else None,
            "cursor": cursor if isinstance(cursor, int) else None,
        }

    # -- lists ------------------------------------------------------------

    async def async_get_list(self, list_id: str) -> list[dict[str, Any]]:
        """The items on a list, already in Home Assistant's shape."""
        payload = await self._request("GET", f"/lists/{list_id}")
        return payload.get("items", []) if isinstance(payload, dict) else []

    async def async_add_list_item(
        self, list_id: str, summary: str, due: str | None, idempotency_key: str
    ) -> dict[str, Any] | None:
        body: dict[str, Any] = {"summary": summary}
        if due is not None:
            body["due"] = due
        return await self._request(
            "POST", f"/lists/{list_id}", json=body, idempotency_key=idempotency_key
        )

    async def async_update_list_item(
        self, list_id: str, item_id: str, patch: dict[str, Any]
    ) -> dict[str, Any] | None:
        # No idempotency key: this addresses one row by id, so repeating it is
        # already harmless. The server does not ask for one.
        return await self._request("PATCH", f"/lists/{list_id}/{item_id}", json=patch)

    async def async_delete_list_item(self, list_id: str, item_id: str) -> None:
        await self._request("DELETE", f"/lists/{list_id}/{item_id}")

    # -- writes -----------------------------------------------------------

    async def async_call_service(
        self, service: str, data: dict[str, Any], idempotency_key: str
    ) -> dict[str, Any] | None:
        """Invoke one of the services named in RFC-001 section 5.2."""
        return await self._request(
            "POST", f"/services/{service}", json=data,
            idempotency_key=idempotency_key,
        )

    # -- cameras ----------------------------------------------------------

    async def async_get_cameras(self) -> list[dict[str, Any]]:
        """The family's cameras: id, name, and the doorbell that shows each.

        Normalised so every row has all three keys. A Tiedenwerk before
        1.13.0-rc.7 does not send `doorbell_entity_id`, which means the same
        as null: no doorbell. One before 1.13.0-rc.6 has no endpoint at all,
        and the 404 surfaces as TiedenwerkVersionError for the caller to treat
        as "feature off".
        """
        payload = await self._request("GET", "/cameras")
        rows = payload.get("cameras") if isinstance(payload, dict) else None
        cameras: list[dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            bell = row.get("doorbell_entity_id")
            cameras.append(
                {
                    "id": row["id"],
                    "name": row.get("name") if isinstance(row.get("name"), str) else row["id"],
                    "doorbell_entity_id": bell if isinstance(bell, str) and bell else None,
                }
            )
        return cameras

    async def async_show_camera(
        self,
        camera: str,
        duration: int | None = None,
        target_devices: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any] | None:
        """Put a camera on the wall displays (needs `announcements:write`).

        `camera` is an id or an exact name. Optional fields are left out
        rather than sent as null, so the server's defaults apply: 60 seconds,
        every kiosk screen. A fresh idempotency key per call unless one is
        given: two rings are two takeovers, not a replay of the first.
        """
        body: dict[str, Any] = {"camera": camera}
        if duration is not None:
            body["duration"] = duration
        if target_devices:
            body["target_devices"] = list(target_devices)
        return await self.async_call_service(
            "show_camera", body, idempotency_key=idempotency_key or str(uuid.uuid4())
        )

    # -- points, creatures and rewards -------------------------------------

    async def async_get_rewards(self) -> dict[str, Any]:
        """Each child's points and creature stage, the rewards, and what waits.

        Normalised to `{"children": [...], "rewards": [...], "pending": [...]}`
        with every list present, rows that are not objects dropped. A Tiedenwerk
        without the endpoint answers 404, which surfaces as
        TiedenwerkVersionError for the caller to treat as "feature off".

        The creature's own name is never in this answer: Tiedenwerk keeps it on
        the family's screens.
        """
        payload = await self._request("GET", "/rewards")
        payload = payload if isinstance(payload, dict) else {}

        def rows(key: str) -> list[dict[str, Any]]:
            value = payload.get(key)
            return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []

        return {
            "children": [c for c in rows("children") if isinstance(c.get("person_id"), str)],
            "rewards": rows("rewards"),
            "pending": rows("pending"),
        }

    async def async_request_reward(
        self, child: str, reward: str, idempotency_key: str | None = None
    ) -> dict[str, Any] | None:
        """Ask for a reward for a child (needs `pocket_money:write`).

        It only asks: Tiedenwerk stores a pending request, as the child's own
        "Redeem" does, and a parent approves or declines it on Tiedenwerk with
        the settings PIN. `child` is a person_id or a child's name, `reward` a
        reward's id or title. A fresh idempotency key per call unless one is
        given: two asks are two requests.
        """
        return await self._request(
            "POST",
            "/rewards/requests",
            json={"child": child, "reward": reward},
            idempotency_key=idempotency_key or str(uuid.uuid4()),
        )


async def async_scope_is_missing(
    client: TiedenwerkClient, err: TiedenwerkAuthError, scope: str
) -> bool:
    """Whether a refused call was about the permission, not the token.

    Tiedenwerk answers 401 for both, so the status cannot tell. /info can: any
    live token may read it, and it lists the token's scopes.
    """
    if err.status == 403:
        return True
    try:
        info = await client.async_get_info() or {}
    except TiedenwerkError:
        # The token is dead, or Tiedenwerk is unreachable: not a missing scope
        # as far as anybody can tell.
        return False
    scopes = info.get("scopes")
    return isinstance(scopes, list) and scope not in scopes
