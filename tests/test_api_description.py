"""The answers these tests play are answers Tiedenwerk gives.

Every other file here makes up what the server says. When that is wrong the
tests pass and the household finds out: events were written with `event_id`
here and sent as `id` there, and for months each one fired every minute. So the
made-up answers are held against Tiedenwerk's own description of its API, at
the commit in api_description.commit (see scripts/api_description.py).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml
from jsonschema import Draft202012Validator

from custom_components.tiedenwerk.const import (
    KNOWN_EVENTS,
    SERVICE_REQUIRED_SCOPES,
    TODO_LISTS,
)

from .conftest import INFO, REWARDS, SUMMARY
from .test_calendar import _all_day, _timed
from .test_doorbell import CAMERAS
from .test_event_stream import Server
from .test_todo import SHOPPING_ROWS

COPY = Path(__file__).resolve().parent.parent / ".api" / "integration-v1.yaml"

if not COPY.exists() and not os.environ.get("CI"):
    pytest.skip("run scripts/api_description.py first", allow_module_level=True)


@pytest.fixture(scope="module")
def api() -> dict[str, Any]:
    return yaml.safe_load(COPY.read_text())


def _resolve(api: dict, schema: dict) -> dict:
    while "$ref" in schema:
        found: Any = api
        for part in schema["$ref"].removeprefix("#/").split("/"):
            found = found[part]
        schema = found
    return schema


def _answer(api: dict, path: str) -> dict:
    ok = _resolve(api, api["paths"][path]["get"]["responses"]["200"])
    return ok["content"]["application/json"]["schema"]


def _unknown(api: dict, schema: dict, value: Any, where: str = "") -> list[str]:
    """Fields the description does not have, which validating alone lets pass."""
    schema = _resolve(api, schema)
    if isinstance(value, list):
        items = schema.get("items", {})
        return [u for v in value for u in _unknown(api, items, v, f"{where}[]")]
    known = schema.get("properties")
    if not isinstance(value, dict) or not known:
        return []
    found = [f"{where}.{key}" for key in value if key not in known]
    for key in value.keys() & known.keys():
        found += _unknown(api, known[key], value[key], f"{where}.{key}")
    return found


def _check(api: dict, path: str, answer: Any) -> None:
    schema = _answer(api, path)
    validator = Draft202012Validator({**schema, "components": api["components"]})
    problems = [f"{e.json_path}: {e.message}" for e in validator.iter_errors(answer)]
    found = problems + _unknown(api, schema, answer)
    assert not found, "\n".join(found)


def test_info(api):
    _check(api, "/info", INFO)


def test_the_summary(api):
    _check(
        api,
        "/family/summary",
        {"summary": SUMMARY, "generated_at": "2026-08-09T06:00:00Z", "today": "2026-08-09"},
    )


def test_the_calendar(api):
    rows = [
        _timed("Physio", "2026-08-10T10:00:00+00:00", "2026-08-10T11:00:00+00:00"),
        _all_day("Ferien", "2026-08-10", "2026-08-14"),
    ]
    _check(api, "/calendar/events", {"events": rows, "has_more": False})


async def test_the_events(api):
    server = Server(AsyncMock(), 3)
    _check(api, "/events", await server.events(1))
    # And the answer to a cursor from before a restore.
    page = await server.events(100)
    assert (page["reset"], page["cursor"]) == (True, 3)
    _check(api, "/events", page)


def test_the_lists(api):
    _check(api, "/lists/{list}", {"list": "shopping", "items": SHOPPING_ROWS, "has_more": False})
    lists = api["components"]["schemas"]["ListId"]["enum"]
    assert set(TODO_LISTS) <= set(lists)


def test_the_cameras(api):
    _check(api, "/cameras", {"cameras": CAMERAS})


def test_the_rewards(api):
    # REWARDS is a Tiedenwerk without the shop, and what the client keeps of its
    # answer. The rest of today's answer is added here.
    children = [
        {**child, "points": {"purchased": 0, **child["points"]}} for child in REWARDS["children"]
    ]
    _check(api, "/rewards", {**REWARDS, "children": children, "locale": "en"})


def test_every_event_name_is_one_the_server_sends(api):
    assert set(api["components"]["schemas"]["EventType"]["enum"]) == KNOWN_EVENTS


def test_every_permission_is_one_the_server_has(api):
    scopes = set(api["components"]["schemas"]["Scope"]["enum"])
    assert set(SERVICE_REQUIRED_SCOPES.values()) <= scopes
