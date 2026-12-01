"""Taking over a setup made under the integration's previous name.

The old entries are plain config entries of another domain, with no code
behind them in this test (as after the old folder is gone) unless a test
marks one as running. Everything an existing household has must arrive:
the connection, the entities as the same registry rows, the event cursor,
and a repair issue that says what changed.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tiedenwerk.const import CONF_BASE_URL, CONF_TOKEN, DOMAIN
from custom_components.tiedenwerk.migration import (
    ISSUE_LEGACY_FOLDER,
    ISSUE_RENAMED,
    LEGACY_DOMAIN,
)

from .conftest import FAMILY_ID, INFO

OLD_DATA = {CONF_BASE_URL: "http://tiedenwerk.test", CONF_TOKEN: "kbi_old"}
OTHER_FAMILY = "99999999-8888-7777-6666-555555555555"


def _old_entry(hass, unique_id=FAMILY_ID, title="Testfamilie") -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title=title,
        unique_id=unique_id,
        data=OLD_DATA,
        options={"kept": True},
    )
    entry.add_to_hass(hass)
    return entry


def _old_registry(hass, old: MockConfigEntry, family=FAMILY_ID):
    """What the old integration registered: one device, its entities."""
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=old.entry_id,
        identifiers={(LEGACY_DOMAIN, family)},
        name="Kinboard",
    )
    ent_reg = er.async_get(hass)
    birthday = ent_reg.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        f"{family}_birthdays_upcoming",
        suggested_object_id="kinboard_next_birthday",
        original_name="Next birthday",
        config_entry=old,
        device_id=device.id,
    )
    # Customised by the household: a name and an area must survive.
    ent_reg.async_update_entity(birthday.entity_id, name="Geburtstag", area_id="kitchen")
    chosen = ent_reg.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        f"{family}_tasks_due",
        suggested_object_id="aufgaben",
        original_name="Tasks due",
        config_entry=old,
        device_id=device.id,
    )
    # The to-do lists' unique_id carried the domain, unlike every other one.
    ent_reg.async_get_or_create(
        "todo",
        LEGACY_DOMAIN,
        f"{LEGACY_DOMAIN}_{family}_todo_shopping",
        suggested_object_id="kinboard_shopping_list",
        original_name="Shopping list",
        config_entry=old,
        device_id=device.id,
    )
    return device, birthday, chosen


async def _take_over_in_the_ui(hass, mock_client):
    """Add integration → Tiedenwerk → Take over the Kinboard setup."""
    with patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=mock_client):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        assert result["type"] is FlowResultType.MENU
        assert result["step_id"] == "migrate"
        assert result["menu_options"] == ["take_over", "connect"]
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "take_over"}
        )
        await hass.async_block_till_done()
    return result


async def test_an_old_entry_becomes_a_new_one(hass, hass_storage, mock_client):
    old = _old_entry(hass)
    device, birthday, chosen = _old_registry(hass, old)
    hass_storage[f"{LEGACY_DOMAIN}.event_cursor.{old.entry_id}"] = {
        "version": 1, "minor_version": 1,
        "key": f"{LEGACY_DOMAIN}.event_cursor.{old.entry_id}",
        "data": {"after_id": 42},
    }

    result = await _take_over_in_the_ui(hass, mock_client)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    new = result["result"]
    assert new.domain == DOMAIN
    assert new.state is ConfigEntryState.LOADED
    assert (new.title, new.unique_id, dict(new.data), dict(new.options)) == (
        "Testfamilie", FAMILY_ID, OLD_DATA, {"kept": True},
    )
    # The old entry is gone, not left half-configured.
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []

    ent_reg = er.async_get(hass)
    moved = ent_reg.async_get("sensor.tiedenwerk_next_birthday")
    assert moved is not None
    # The same registry row, so the recorder history and settings stay.
    assert moved.id == birthday.id
    assert (moved.platform, moved.config_entry_id, moved.unique_id) == (
        DOMAIN, new.entry_id, f"{FAMILY_ID}_birthdays_upcoming",
    )
    assert (moved.name, moved.area_id) == ("Geburtstag", "kitchen")
    assert ent_reg.async_get("sensor.kinboard_next_birthday") is None

    # An id the household chose is theirs, and moves without being renamed.
    kept = ent_reg.async_get("sensor.aufgaben")
    assert (kept.id, kept.platform) == (chosen.id, DOMAIN)

    # The to-do list's unique_id lost the old prefix, so the running list
    # found its row instead of registering a second one as `..._2`.
    todo = ent_reg.async_get("todo.tiedenwerk_shopping_list")
    assert todo.unique_id == f"{DOMAIN}_{FAMILY_ID}_todo_shopping"
    assert ent_reg.async_get("todo.tiedenwerk_shopping_list_2") is None

    # Not one entity of the new entry is a duplicate of a moved one.
    ours = er.async_entries_for_config_entry(ent_reg, new.entry_id)
    assert len({e.unique_id for e in ours}) == len(ours)
    assert not [e for e in ours if LEGACY_DOMAIN in e.entity_id and e.id != chosen.id]

    moved_device = dr.async_get(hass).async_get(device.id)
    assert moved_device.identifiers == {(DOMAIN, FAMILY_ID)}
    assert moved_device.config_entries == {new.entry_id}
    assert moved_device.name == "Tiedenwerk"

    # The event cursor came along: no replay of events already delivered.
    mock_client.async_get_events.assert_any_call(after_id=42)
    assert hass_storage[f"{DOMAIN}.event_cursor.{new.entry_id}"]["data"] == {"after_id": 42}


async def test_the_take_over_raises_a_repair_issue_with_the_mapping(hass, mock_client):
    old = _old_entry(hass)
    _old_registry(hass, old)

    await _take_over_in_the_ui(hass, mock_client)

    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RENAMED)
    assert issue is not None
    assert issue.is_persistent
    assert issue.severity is ir.IssueSeverity.WARNING
    assert "`sensor.kinboard_next_birthday` → `sensor.tiedenwerk_next_birthday`" in (
        issue.translation_placeholders["entities"]
    )
    # The chosen id `sensor.aufgaben` was not renamed, so it is not listed.
    assert json.loads(issue.data["renamed"]) == {
        "sensor.kinboard_next_birthday": "sensor.tiedenwerk_next_birthday",
        "todo.kinboard_shopping_list": "todo.tiedenwerk_shopping_list",
    }


async def test_the_issue_says_where_the_old_names_are_still_used(hass, mock_client):
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "id": "bday",
                    "alias": "Birthday light",
                    "triggers": [{"trigger": "state", "entity_id": "sensor.kinboard_next_birthday"}],
                    "actions": [],
                },
                {
                    "id": "shopping",
                    "alias": "Milk when the fridge opens",
                    "triggers": [{"trigger": "event", "event_type": "kinboard_task_completed"}],
                    "actions": [{"action": "kinboard.add_shopping_item", "data": {"name": "Milch"}}],
                },
                {
                    "id": "unrelated",
                    "alias": "Hall light",
                    "triggers": [{"trigger": "state", "entity_id": "light.hall"}],
                    "actions": [],
                },
            ]
        },
    )
    assert await async_setup_component(
        hass,
        "script",
        {"script": {"remind": {"sequence": [{"action": "kinboard.create_task", "data": {"title": "x"}}]}}},
    )
    await hass.async_block_till_done()
    old = _old_entry(hass)
    _old_registry(hass, old)

    await _take_over_in_the_ui(hass, mock_client)

    text = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RENAMED).translation_placeholders[
        "references"
    ]
    assert "Birthday light" in text
    assert "Milk when the fridge opens" in text
    assert "script.remind" in text
    assert "Hall light" not in text


async def test_every_family_comes_along_with_one_click(hass, mock_client):
    _old_entry(hass)
    _old_entry(hass, unique_id=OTHER_FAMILY, title="Oma und Opa")

    await _take_over_in_the_ui(hass, mock_client)

    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert sorted(e.unique_id for e in hass.config_entries.async_entries(DOMAIN)) == sorted(
        [FAMILY_ID, OTHER_FAMILY]
    )


async def test_typing_the_same_family_in_by_hand_takes_it_over_too(hass, mock_client):
    """Otherwise the family runs twice: two polls, every doorbell shown twice."""
    old = _old_entry(hass)
    _, birthday, _ = _old_registry(hass, old)

    flow_client = AsyncMock()
    flow_client.async_get_info.return_value = INFO
    with (
        patch("custom_components.tiedenwerk.config_flow.TiedenwerkClient", return_value=flow_client),
        patch("custom_components.tiedenwerk.TiedenwerkClient", return_value=mock_client),
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "connect"}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_BASE_URL: "http://tiedenwerk.test", CONF_TOKEN: "kbi_new"},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data[CONF_TOKEN] == "kbi_new"
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert er.async_get(hass).async_get("sensor.tiedenwerk_next_birthday").id == birthday.id


async def test_a_running_old_integration_is_stopped_before_its_entities_move(hass, mock_client):
    """While the old folder is still installed, its code runs the old entry."""
    old = _old_entry(hass)
    _old_registry(hass, old)
    old.mock_state(hass, ConfigEntryState.LOADED)

    real_unload = hass.config_entries.async_unload
    unloaded = []

    async def _unload(entry_id, **kwargs):
        unloaded.append(entry_id)
        return await real_unload(entry_id, **kwargs)

    with patch.object(hass.config_entries, "async_unload", side_effect=_unload):
        await _take_over_in_the_ui(hass, mock_client)

    assert unloaded[0] == old.entry_id
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert er.async_get(hass).async_get("sensor.tiedenwerk_next_birthday") is not None


async def test_without_an_old_setup_the_flow_asks_for_address_and_token(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_home_assistants_not_found_notice_goes_once_nothing_is_left(hass, mock_client):
    """Raised by Home Assistant itself when the old folder was already gone."""
    _old_entry(hass)
    ir.async_create_issue(
        hass, "homeassistant", f"integration_not_found.{LEGACY_DOMAIN}",
        is_fixable=True, severity=ir.IssueSeverity.ERROR,
        translation_key="integration_not_found",
    )

    await _take_over_in_the_ui(hass, mock_client)

    assert ir.async_get(hass).async_get_issue(
        "homeassistant", f"integration_not_found.{LEGACY_DOMAIN}"
    ) is None


def _old_folder(root, documentation):
    folder = root / "custom_components" / LEGACY_DOMAIN
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(
        json.dumps({"domain": LEGACY_DOMAIN, "documentation": documentation}), encoding="utf-8"
    )
    (folder / "__init__.py").write_text("", encoding="utf-8")
    return folder


async def test_the_old_folder_is_removed_once_nothing_needs_it(hass, mock_client, tmp_path):
    hass.config.config_dir = str(tmp_path)
    folder = _old_folder(tmp_path, "https://github.com/svenger87/kinboard-homeassistant")
    _old_entry(hass)

    await _take_over_in_the_ui(hass, mock_client)

    assert not folder.exists()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_LEGACY_FOLDER) is None


async def test_a_folder_that_is_not_ours_is_left_and_reported(hass, mock_client, tmp_path):
    hass.config.config_dir = str(tmp_path)
    folder = _old_folder(tmp_path, "https://example.com/somebody-elses-kinboard")
    _old_entry(hass)

    await _take_over_in_the_ui(hass, mock_client)

    assert folder.exists()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_LEGACY_FOLDER)
    assert issue is not None
    assert issue.translation_placeholders["path"] == str(folder)


async def test_nothing_happens_on_an_install_that_never_had_the_old_name(hass, setup_integration):
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RENAMED) is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_LEGACY_FOLDER) is None
