"""Config and reauth flows.

RFC-001 section 10 requires setup to complete entirely in the UI with no YAML,
and requires connection failures and token expiry to be legible. That second
part is most of the code here: the difference between "wrong address",
"rejected token", "too old" and "missing scope" is exactly what a user cannot
work out for themselves, so each gets its own message.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from awesomeversion import AwesomeVersion

from .api import (
    TiedenwerkAuthError,
    TiedenwerkClient,
    TiedenwerkConnectionError,
    TiedenwerkVersionError,
)
from .const import (
    CONF_BASE_URL,
    CONF_TOKEN,
    DOMAIN,
    EVENTS_SCOPE,
    MIN_TIEDENWERK_VERSION,
    SERVICE_REQUIRED_SCOPES,
)
from .migration import CONF_LEGACY_ENTRY_ID, LEGACY_DOMAIN, entries_to_import

_LOGGER = logging.getLogger(__name__)

def _core_version(raw: str) -> AwesomeVersion:
    """The numeric core of a version, with any pre-release suffix removed.

    Semver sorts a pre-release BEFORE its release, so `1.9.0-rc.1 < 1.9.0` is
    true — and comparing raw versions therefore rejected release candidates of
    the very version being required. That is exactly backwards: the people
    running an rc are the testers, and the API they need landed before the rc
    was cut.

    Found by installing this into a real Home Assistant against Tiedenwerk
    1.9.0-rc.1, which refused with "unsupported_version".
    """
    return AwesomeVersion(re.split(r"[-+]", raw.strip(), maxsplit=1)[0])


STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_BASE_URL): str,
        vol.Required(CONF_TOKEN): str,
    }
)

# Reading is the floor: without it there is nothing to show. The others are
# listed once setup is done, not refused, because an install that only
# publishes entities to HA is a legitimate configuration.
REQUIRED_SCOPES = {"family:read"}
OPTIONAL_SCOPES = {EVENTS_SCOPE, *SERVICE_REQUIRED_SCOPES.values()} - REQUIRED_SCOPES


class TiedenwerkConfigFlow(ConfigFlow, domain=DOMAIN):
    """Connect Home Assistant to a Tiedenwerk instance."""

    VERSION = 1

    def __init__(self) -> None:
        self._reauth_entry_data: dict[str, Any] | None = None

    async def _validate(self, base_url: str, token: str) -> tuple[dict[str, Any] | None, str | None]:
        """Return (info, error_key). Exactly one is None."""
        session = async_get_clientsession(self.hass)
        client = TiedenwerkClient(session, base_url, token)
        try:
            info = await client.async_get_info()
        except TiedenwerkAuthError:
            return None, "invalid_auth"
        except TiedenwerkVersionError:
            return None, "unsupported_version"
        except TiedenwerkConnectionError:
            return None, "cannot_connect"
        except Exception:  # noqa: BLE001 — surfaced as "unknown", and logged
            _LOGGER.exception("Unexpected error validating the Tiedenwerk connection")
            return None, "unknown"

        version = info.get("version")
        if version and _core_version(version) < AwesomeVersion(MIN_TIEDENWERK_VERSION):
            return None, "unsupported_version"

        scopes = set(info.get("scopes") or [])
        if not REQUIRED_SCOPES.issubset(scopes):
            return None, "missing_scope"

        return info, None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None and entries_to_import(self.hass):
            # Home Assistant only loads this integration once it has an entry,
            # so this is the first moment it can notice the old setup. Make
            # taking it over the obvious choice, not something to know about.
            return await self.async_step_migrate()
        return await self.async_step_connect(user_input)

    async def async_step_migrate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        families = ", ".join(e.title for e in entries_to_import(self.hass))
        return self.async_show_menu(
            step_id="migrate",
            menu_options=["take_over", "connect"],
            description_placeholders={"families": families},
        )

    async def async_step_take_over(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """One click: the first old family now, the others follow by themselves."""
        pending = entries_to_import(self.hass)
        if not pending:
            return self.async_abort(reason="legacy_entry_gone")
        return await self._async_create_from_legacy(pending[0].entry_id)

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """Started by migration.async_continue for each remaining old family."""
        return await self._async_create_from_legacy(import_data[CONF_LEGACY_ENTRY_ID])

    async def _async_create_from_legacy(self, legacy_entry_id: str) -> ConfigFlowResult:
        """A new entry with the old one's address, token, title and options.

        Not checked against the server: the old entry worked, and a Tiedenwerk
        that happens to be down right now must not stop the move. A token that
        no longer works reaches reauth the usual way. The setup of the new
        entry does the rest (migration.async_take_over).
        """
        old = self.hass.config_entries.async_get_entry(legacy_entry_id)
        if old is None or old.domain != LEGACY_DOMAIN or not old.unique_id:
            return self.async_abort(reason="legacy_entry_gone")
        await self.async_set_unique_id(old.unique_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=old.title,
            data={CONF_BASE_URL: old.data.get(CONF_BASE_URL), CONF_TOKEN: old.data.get(CONF_TOKEN)},
            options=dict(old.options),
        )

    async def async_step_connect(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Address and token, typed in. Shown as the "user" step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            info, error = await self._validate(
                user_input[CONF_BASE_URL], user_input[CONF_TOKEN]
            )
            if error:
                errors["base"] = error
            else:
                assert info is not None
                # One config entry per family, not per URL: the same family
                # reached over Tailscale and over the LAN is one instance.
                await self.async_set_unique_id(info["family_id"])
                self._abort_if_unique_id_configured(updates=dict(user_input))
                missing = sorted(OPTIONAL_SCOPES - set(info.get("scopes") or []))
                return self.async_create_entry(
                    title=info.get("family_name") or "Tiedenwerk",
                    data=user_input,
                    description="missing_scopes" if missing else None,
                    description_placeholders={
                        "scopes": ", ".join(f"`{scope}`" for scope in missing)
                    },
                )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address or the token without starting again.

        Without this, moving Tiedenwerk to a different host — a new port, a
        Tailscale name, https — meant deleting the integration and adding it
        back, which throws away every entity id and silently breaks whatever
        automations referenced them. Reauth cannot serve: it only asks for a
        token, and the address is the thing that usually changed.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            info, error = await self._validate(
                user_input[CONF_BASE_URL], user_input[CONF_TOKEN]
            )
            if error:
                errors["base"] = error
            else:
                assert info is not None
                # Still the same family, or it is a different Tiedenwerk and the
                # entities would silently start describing another household.
                await self.async_set_unique_id(info["family_id"])
                self._abort_if_unique_id_mismatch(reason="wrong_family")
                return self.async_update_reload_and_abort(entry, data_updates=dict(user_input))

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA,
                {CONF_BASE_URL: entry.data.get(CONF_BASE_URL), CONF_TOKEN: ""},
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Token was revoked or rotated. Tiedenwerk tokens are designed to be
        rotated, so this is a routine path, not an exceptional one."""
        self._reauth_entry_data = dict(entry_data)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._reauth_entry_data is not None
        base_url = self._reauth_entry_data[CONF_BASE_URL]

        if user_input is not None:
            info, error = await self._validate(base_url, user_input[CONF_TOKEN])
            if error:
                errors["base"] = error
            else:
                entry = self.hass.config_entries.async_get_entry(
                    self.context["entry_id"]
                )
                if entry:
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, CONF_TOKEN: user_input[CONF_TOKEN]}
                    )
                    await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            description_placeholders={"base_url": base_url},
            errors=errors,
        )
