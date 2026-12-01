"""Bringing an install over from the integration's previous name.

Tiedenwerk was called Kinboard, and so was this integration: domain
`kinboard`, entities `sensor.kinboard_*`, services `kinboard.*`, events
`kinboard_*`. To Home Assistant a new domain is a new integration, so nothing
carries over by itself. This module is what carries it.

What Home Assistant allows, and so how this has to work:

* An integration is only loaded when it has a config entry. A new domain has
  none, so no code here can run until the user adds Tiedenwerk once. The
  config flow then offers to take over the existing setup in one click; any
  further family follows by itself.
* HACS installs an update into the folder named after the new domain and
  leaves `custom_components/kinboard` where it was. Until Tiedenwerk is added,
  that old code keeps running the old entries, so updating breaks nothing.
* The old config entries stay in `.storage/core.config_entries` whether or not
  their code is still on disk, so their address, token and options can be
  read either way.

Taking over one family happens in `async_setup_entry`, before any platform is
set up, so no entity is ever created twice:

1. the old entry is unloaded if the old code is running it, so the two never
   poll, fire events or answer the same doorbell side by side;
2. its device and entities move onto the new entry. They are the same
   registry rows, so names, areas, icons, disabled state and recorder history
   all stay. Unique ids keep their shape, "<family id>_<key>"; the to-do
   lists' were "kinboard_<family id>_todo_<list>" and get the new prefix.
   Entity ids that start with `kinboard` are renamed to `tiedenwerk`; an id
   the user chose is theirs and is left alone;
3. the event cursor moves with it, so no event is delivered a second time;
4. the old entry is removed.

A repair issue then lists every renamed id and every automation, script and
dashboard that still mentions the old name. Once no old entry is left, the old
folder is deleted if its manifest shows it is this integration's.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .const import DOMAIN, STORAGE_KEY_CURSOR, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

LEGACY_DOMAIN = "kinboard"

# Passed to the import step: which old entry to take over.
CONF_LEGACY_ENTRY_ID = "legacy_entry_id"

ISSUE_RENAMED = "renamed_from_kinboard"
ISSUE_LEGACY_FOLDER = "legacy_folder"

# Where an old folder must say it came from before it is deleted. The
# repository was renamed, so a folder installed before that names the old one.
_OUR_REPOSITORIES = (
    "svenger87/kinboard-homeassistant",
    "svenger87/tiedenwerk-homeassistant",
)

# The leading word of an entity id the old integration generated.
_LEGACY_OBJECT_ID = re.compile(rf"^{LEGACY_DOMAIN}(?=_|$)")
# ... and of a unique_id that carried the domain (the to-do lists' did).
_LEGACY_UNIQUE_ID = re.compile(rf"^{LEGACY_DOMAIN}_")

# A repair issue is read, not scrolled; past this many lines it says how many
# more there are instead.
_LIST_LIMIT = 30

# hass.data flag: the reference scan has been scheduled for this run.
_SCAN_SCHEDULED = "rename_scan_scheduled"


# --------------------------------------------------------------------------
# Which old entries are there
# --------------------------------------------------------------------------


@callback
def legacy_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Every config entry the old integration left, loaded or not."""
    return hass.config_entries.async_entries(LEGACY_DOMAIN, include_ignore=False)


@callback
def entries_to_import(hass: HomeAssistant) -> list[ConfigEntry]:
    """Old entries for a family that has no Tiedenwerk entry yet."""
    taken = {e.unique_id for e in hass.config_entries.async_entries(DOMAIN)}
    return [e for e in legacy_entries(hass) if e.unique_id and e.unique_id not in taken]


# --------------------------------------------------------------------------
# Taking over one family
# --------------------------------------------------------------------------


async def async_take_over(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Move the old entry for this entry's family onto it. Returns old → new ids.

    Called on every setup; a no-op once nothing is left to take over. Whether
    this entry was created by the import step or typed in by hand does not
    matter: the same family under two names would otherwise poll twice and
    show every doorbell twice.
    """
    if not entry.unique_id:
        return {}
    renamed: dict[str, str] = {}
    took_over = False
    for old in legacy_entries(hass):
        if old.unique_id != entry.unique_id:
            continue
        took_over = True
        _LOGGER.info("Taking over the %s setup of %s", LEGACY_DOMAIN, old.title)
        await _async_unload(hass, old)
        renamed.update(_move_registry(hass, old, entry))
        await _move_cursor(hass, old, entry)
        await hass.config_entries.async_remove(old.entry_id)
    if took_over:
        # Even with no id renamed: the services and events were.
        _record_renames(hass, renamed)
    return renamed


async def _async_unload(hass: HomeAssistant, old: ConfigEntry) -> None:
    """Stop the old code running this family, if it is."""
    if old.state is ConfigEntryState.NOT_LOADED:
        return
    try:
        await hass.config_entries.async_unload(old.entry_id)
    except Exception:  # noqa: BLE001 — whatever the old code does, carry on
        # Its entities stay loaded and cannot be moved; they go with the old
        # entry and come back fresh under the new name. Worse, not broken.
        _LOGGER.warning("Could not stop the old %s integration for %s", LEGACY_DOMAIN, old.title, exc_info=True)


@callback
def _new_entity_id(entity_id: str) -> str | None:
    """`sensor.kinboard_tasks_due` → `sensor.tiedenwerk_tasks_due`; None if not generated."""
    platform, object_id = entity_id.split(".", 1)
    if not _LEGACY_OBJECT_ID.match(object_id):
        return None
    return f"{platform}.{_LEGACY_OBJECT_ID.sub(DOMAIN, object_id, count=1)}"


@callback
def _move_registry(hass: HomeAssistant, old: ConfigEntry, new: ConfigEntry) -> dict[str, str]:
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    renamed: dict[str, str] = {}
    for reg in er.async_entries_for_config_entry(ent_reg, old.entry_id):
        if reg.platform != LEGACY_DOMAIN:
            continue
        unique_id = _LEGACY_UNIQUE_ID.sub(f"{DOMAIN}_", reg.unique_id, count=1)
        if ent_reg.async_get_entity_id(reg.domain, DOMAIN, unique_id):
            # Already exists under the new name; the old one leaves with its entry.
            continue
        # Only when it changes: the registry checks a new unique_id against
        # every row, this one included, and would call itself a conflict.
        changes: dict[str, Any] = {}
        if unique_id != reg.unique_id:
            changes["new_unique_id"] = unique_id
        try:
            ent_reg.async_update_entity_platform(
                reg.entity_id, DOMAIN, new_config_entry_id=new.entry_id, **changes
            )
        except ValueError as err:
            _LOGGER.warning("Could not move %s, it will be created again: %s", reg.entity_id, err)
            continue
        wanted = _new_entity_id(reg.entity_id)
        if wanted is None:
            continue
        try:
            ent_reg.async_update_entity(reg.entity_id, new_entity_id=wanted)
        except ValueError:
            # Taken by something else. Stealing it would break whatever holds it.
            _LOGGER.warning("Kept %s: %s is already in use", reg.entity_id, wanted)
            continue
        renamed[reg.entity_id] = wanted

    # Devices after entities: taking the old entry off a device makes Home
    # Assistant delete that entry's entities on it, and they must have moved
    # by then.
    for device in dr.async_entries_for_config_entry(dev_reg, old.entry_id):
        identifiers = {
            (DOMAIN if domain == LEGACY_DOMAIN else domain, ident)
            for domain, ident in device.identifiers
        }
        try:
            # Added before removed: a device whose last entry is removed is
            # deleted on the spot.
            dev_reg.async_update_device(
                device.id, add_config_entry_id=new.entry_id, new_identifiers=identifiers
            )
            dev_reg.async_update_device(device.id, remove_config_entry_id=old.entry_id)
        except Exception:  # noqa: BLE001 — e.g. a Tiedenwerk device already exists
            _LOGGER.warning("Could not move device %s", device.name, exc_info=True)
    return renamed


async def _move_cursor(hass: HomeAssistant, old: ConfigEntry, new: ConfigEntry) -> None:
    """Carry the event cursor over, so events are not delivered twice.

    Without it the new entry would start from no cursor and fire the backlog
    again under the new names — a light flashing for a task done last week.
    """
    old_store: Store = Store(hass, STORAGE_VERSION, f"{LEGACY_DOMAIN}.event_cursor.{old.entry_id}")
    stored = await old_store.async_load()
    if isinstance(stored, dict) and isinstance(stored.get("after_id"), int):
        new_store: Store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY_CURSOR}.{new.entry_id}")
        current = await new_store.async_load()
        if not isinstance(current, dict) or not isinstance(current.get("after_id"), int):
            await new_store.async_save({"after_id": stored["after_id"]})
    await old_store.async_remove()


# --------------------------------------------------------------------------
# After a take-over: the other families, the old folder, the repair issue
# --------------------------------------------------------------------------


@callback
def async_continue(hass: HomeAssistant) -> None:
    """Import every family still on the old name, then tidy up when none is left."""
    for old in entries_to_import(hass):
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_IMPORT},
                data={CONF_LEGACY_ENTRY_ID: old.entry_id},
            ),
            f"{DOMAIN} import {old.title}",
        )

    if not legacy_entries(hass):
        # Home Assistant's own "integration kinboard not found", raised when
        # the old folder had already gone: there is nothing left to find.
        ir.async_delete_issue(hass, "homeassistant", f"integration_not_found.{LEGACY_DOMAIN}")
        hass.async_create_task(async_remove_legacy_folder(hass), f"{DOMAIN} remove old folder")

    data = hass.data.setdefault(DOMAIN, {})
    if not data.get(_SCAN_SCHEDULED):
        data[_SCAN_SCHEDULED] = True
        async_at_started(hass, async_refresh_issue)


def _remove_if_ours(path: Path) -> bool | None:
    """Delete the old folder if it is this integration's. None: nothing there."""
    if not path.exists() and not path.is_symlink():
        return None
    try:
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    where = f"{manifest.get('documentation', '')} {manifest.get('issue_tracker', '')}"
    if manifest.get("domain") != LEGACY_DOMAIN or not any(r in where for r in _OUR_REPOSITORIES):
        # Somebody else's integration of the same name. Not ours to delete.
        return False
    try:
        # rmtree refuses a symlink, which is right: a linked checkout is a
        # developer's, and they can delete it themselves.
        shutil.rmtree(path)
    except OSError:
        return False
    return True


async def async_remove_legacy_folder(hass: HomeAssistant) -> None:
    """Delete `custom_components/kinboard`, or ask the user to.

    Safe once no old entry is left: the old code then has nothing to run, and
    Home Assistant does not load an integration without entries. HACS cannot
    do it: it only knows the folder under the new name.
    """
    path = Path(hass.config.path("custom_components", LEGACY_DOMAIN))
    removed = await hass.async_add_executor_job(_remove_if_ours, path)
    if removed is False:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_LEGACY_FOLDER,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_LEGACY_FOLDER,
            translation_placeholders={"path": str(path)},
        )
        return
    if removed:
        _LOGGER.info("Removed the old integration folder %s", path)
    ir.async_delete_issue(hass, DOMAIN, ISSUE_LEGACY_FOLDER)


# --------------------------------------------------------------------------
# The repair issue
# --------------------------------------------------------------------------


@callback
def _issue_data(hass: HomeAssistant) -> tuple[ir.IssueEntry | None, dict[str, str], list[str] | None]:
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RENAMED)
    renamed: dict[str, str] = {}
    references: list[str] | None = None
    if issue is not None and issue.data:
        try:
            renamed = json.loads(str(issue.data.get("renamed") or "{}"))
            raw_refs = issue.data.get("references")
            references = json.loads(str(raw_refs)) if raw_refs is not None else None
        except ValueError:
            pass
    return issue, renamed, references


@callback
def _bullets(lines: list[str], empty: str) -> str:
    if not lines:
        return empty
    shown = [f"- {line}" for line in lines[:_LIST_LIMIT]]
    if len(lines) > _LIST_LIMIT:
        shown.append(f"- … and {len(lines) - _LIST_LIMIT} more")
    return "\n".join(shown)


@callback
def _publish(hass: HomeAssistant, renamed: dict[str, str], references: list[str] | None) -> None:
    entity_lines = [f"`{old}` → `{new}`" for old, new in sorted(renamed.items())]
    if references is None:
        reference_text = "Checking once Home Assistant has started…"
    else:
        reference_text = _bullets(
            references,
            "Nothing in your automations, scripts or dashboards uses the old names any more.",
        )
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_RENAMED,
        is_fixable=False,
        # Raised once, at the take-over, not re-detectable afterwards.
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_RENAMED,
        translation_placeholders={
            "entities": _bullets(entity_lines, "No entity id needed renaming."),
            "references": reference_text,
        },
        data={
            "renamed": json.dumps(renamed),
            "references": None if references is None else json.dumps(references),
        },
    )


@callback
def _record_renames(hass: HomeAssistant, renamed: dict[str, str]) -> None:
    _, known, references = _issue_data(hass)
    _publish(hass, {**known, **renamed}, references)
    if hass.data.get(DOMAIN, {}).get(_SCAN_SCHEDULED):
        # The scan for this run already happened; the new family needs one too.
        async_at_started(hass, async_refresh_issue)


def _mentions_old_name(config: Any) -> bool:
    return LEGACY_DOMAIN in json.dumps(config, default=str).lower()


async def async_find_references(hass: HomeAssistant) -> list[str]:
    """Automations, scripts and dashboards that still mention the old name.

    Read from what Home Assistant has loaded, so YAML and UI-made ones alike.
    Templates elsewhere (template sensors, Node-RED, AppDaemon) are not
    reachable from here; the issue text says so.
    """
    found: list[str] = []
    for domain, label in (("automation", "Automation"), ("script", "Script")):
        component = hass.data.get(domain)
        for entity in list(getattr(component, "entities", ()) or ()):
            raw = getattr(entity, "raw_config", None)
            if raw and _mentions_old_name(raw):
                state = hass.states.get(entity.entity_id)
                name = state.attributes.get("friendly_name") if state else None
                found.append(f"{label} **{name or entity.entity_id}** (`{entity.entity_id}`)")

    lovelace = hass.data.get("lovelace")
    dashboards = getattr(lovelace, "dashboards", None) or {}
    for url_path, dashboard in list(dashboards.items()):
        try:
            config = await dashboard.async_load(False)
        except Exception:  # noqa: BLE001 — an empty or broken dashboard has no references
            continue
        if _mentions_old_name(config):
            title = (getattr(dashboard, "config", None) or {}).get("title")
            found.append(f"Dashboard **{title or url_path or 'Overview'}**")
    return found


async def async_refresh_issue(hass: HomeAssistant) -> None:
    """Re-list where the old names are still used, while the issue is open."""
    issue, renamed, _ = _issue_data(hass)
    if issue is None or issue.dismissed_version is not None:
        return
    try:
        references = await async_find_references(hass)
    except Exception:  # noqa: BLE001 — the list is a help, never a reason to fail
        _LOGGER.warning("Could not check automations and dashboards for old names", exc_info=True)
        return
    _publish(hass, renamed, references)
