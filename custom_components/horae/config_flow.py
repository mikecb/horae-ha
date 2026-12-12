"""Config flow, re-authentication, reconfiguration and options."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    HoraeAuthError,
    HoraeClient,
    HoraeError,
    HoraeForbiddenError,
    HoraeRequestError,
    normalize_url,
)
from .const import (
    ACTION_DOMAINS,
    CONF_ACTION_ENTITIES,
    CONF_ACTIONS_ENABLED,
    CONF_AREAS,
    CONF_BACKFILL_DAYS,
    CONF_BUFFER_SIZE,
    CONF_DOMAINS,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    CONF_LABELS,
    CONF_NOTIFY,
    CONF_PEOPLE,
    CONF_SYSTEM_EVENTS,
    CONF_TOKEN,
    CONF_URL,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_BUFFER_SIZE,
    DEFAULT_DOMAINS,
    DEFAULT_NOTIFY,
    DEFAULT_SYSTEM_EVENTS,
    DOMAIN,
    NOTIFY_LEVELS,
)

_TOKEN = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))
_URL = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.URL))


def _schema(url: str = "") -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_URL, default=url or vol.UNDEFINED): _URL,
            vol.Optional(CONF_TOKEN): _TOKEN,
        }
    )


# What the integration cannot work without: reading conclusions, sending data.
REQUIRED_ROLES = ("read", "ingest")


class HoraeConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._placeholders: dict[str, str] = {}

    async def _check(self, url: str, token: str | None) -> dict[str, str]:
        """Validate the URL and token against GET /v1/whoami, which also says
        the token's roles. An older Horae without it is checked with /v1/health."""
        if not url.startswith(("http://", "https://")):
            return {"base": "invalid_url"}
        client = HoraeClient(async_get_clientsession(self.hass), url, token)
        try:
            try:
                roles = set((await client.whoami()).get("roles", []))
            except HoraeForbiddenError:
                roles = set()  # a token without even the read role
            except HoraeRequestError as exc:
                if exc.status not in (404, 405):
                    raise
                await client.health()
                return {}
        except HoraeAuthError:
            return {"base": "invalid_auth"}
        except HoraeError:
            return {"base": "cannot_connect"}
        if missing := [r for r in REQUIRED_ROLES if r not in roles]:
            self._placeholders = {"missing": ", ".join(missing)}
            return {"base": "missing_roles"}
        return {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            url = normalize_url(user_input[CONF_URL])
            token = user_input.get(CONF_TOKEN) or None
            if not (errors := await self._check(url, token)):
                await self.async_set_unique_id(url.lower())
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Horae ({url.split('://', 1)[1]})",
                    data={CONF_URL: url, CONF_TOKEN: token},
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(_schema(), user_input or {}),
            errors=errors,
            description_placeholders=self._placeholders,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input.get(CONF_TOKEN) or None
            if not (errors := await self._check(entry.data[CONF_URL], token)):
                return self.async_update_reload_and_abort(entry, data_updates={CONF_TOKEN: token})
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_TOKEN): _TOKEN}),
            description_placeholders={"url": entry.data[CONF_URL], **self._placeholders},
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            url = normalize_url(user_input[CONF_URL])
            # Leaving the token empty keeps the one already stored.
            token = user_input.get(CONF_TOKEN) or entry.data.get(CONF_TOKEN)
            if not (errors := await self._check(url, token)):
                if url.lower() != entry.unique_id:
                    await self.async_set_unique_id(url.lower())
                    self._abort_if_unique_id_configured()
                return self.async_update_reload_and_abort(
                    entry, unique_id=url.lower(), data_updates={CONF_URL: url, CONF_TOKEN: token}
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _schema(entry.data[CONF_URL]), {CONF_URL: (user_input or entry.data)[CONF_URL]}
            ),
            errors=errors,
            description_placeholders=self._placeholders,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HoraeOptionsFlow()


class HoraeOptionsFlow(OptionsFlow):
    """Short pages instead of one long one: what to send, when to notify,
    what Horae may be allowed to do, and who each person is to Horae."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["forwarding", "notifications", "actions", "people"]
        )

    def _save(self, cleared: dict[str, Any], user_input: dict[str, Any]) -> ConfigFlowResult:
        # A list the user emptied is left out of user_input, so start from
        # empty values for this page or the old ones would come back.
        return self.async_create_entry(data={**self.config_entry.options, **cleared, **user_input})

    async def async_step_forwarding(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        lists = (CONF_DOMAINS, CONF_AREAS, CONF_LABELS, CONF_ENTITIES, CONF_EXCLUDE_ENTITIES)
        if user_input is not None:
            user_input[CONF_BACKFILL_DAYS] = int(user_input[CONF_BACKFILL_DAYS])
            user_input[CONF_BUFFER_SIZE] = int(user_input[CONF_BUFFER_SIZE])
            return self._save(dict.fromkeys(lists, []), user_input)

        options = self.config_entry.options
        domains = sorted(
            {s.domain for s in self.hass.states.async_all()}
            | set(DEFAULT_DOMAINS)
            | set(options.get(CONF_DOMAINS, []))
        )
        entities = selector.EntitySelector(selector.EntitySelectorConfig(multiple=True))
        schema = vol.Schema(
            {
                vol.Optional(CONF_DOMAINS, default=[]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=domains,
                        multiple=True,
                        custom_value=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_AREAS, default=[]): selector.AreaSelector(
                    selector.AreaSelectorConfig(multiple=True)
                ),
                vol.Optional(CONF_LABELS, default=[]): selector.LabelSelector(
                    selector.LabelSelectorConfig(multiple=True)
                ),
                vol.Optional(CONF_ENTITIES, default=[]): entities,
                vol.Optional(CONF_EXCLUDE_ENTITIES, default=[]): entities,
                vol.Required(CONF_SYSTEM_EVENTS, default=DEFAULT_SYSTEM_EVENTS): bool,
                vol.Required(CONF_BACKFILL_DAYS, default=DEFAULT_BACKFILL_DAYS): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0,
                        max=3650,
                        step=1,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="days",
                    )
                ),
                vol.Required(CONF_BUFFER_SIZE, default=DEFAULT_BUFFER_SIZE): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1000,
                        max=2_000_000,
                        step=1000,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="events",
                    )
                ),
            }
        )
        current = {CONF_DOMAINS: DEFAULT_DOMAINS, **options}
        return self.async_show_form(
            step_id="forwarding", data_schema=self.add_suggested_values_to_schema(schema, current)
        )

    async def async_step_notifications(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._save({}, user_input)
        schema = vol.Schema(
            {
                vol.Required(CONF_NOTIFY, default=DEFAULT_NOTIFY): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=NOTIFY_LEVELS,
                        translation_key="notify",
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="notifications",
            data_schema=self.add_suggested_values_to_schema(schema, self.config_entry.options),
        )

    async def async_step_actions(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._save({CONF_ACTION_ENTITIES: []}, user_input)
        schema = vol.Schema(
            {
                vol.Required(CONF_ACTIONS_ENABLED, default=False): bool,
                # Nothing is allowed until it is listed here.
                vol.Optional(CONF_ACTION_ENTITIES, default=[]): selector.EntitySelector(
                    selector.EntitySelectorConfig(multiple=True, domain=list(ACTION_DOMAINS))
                ),
            }
        )
        return self.async_show_form(
            step_id="actions",
            data_schema=self.add_suggested_values_to_schema(schema, self.config_entry.options),
            description_placeholders={"roles": self._roles_note()},
        )

    def _roles_note(self) -> str:
        """What the token in use cannot do here, if anything."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        data = runtime.coordinator.data if runtime else None
        if data is None:
            return ""
        lacking = [
            text
            for role, text in (
                ("execute", "carry out actions (it needs the execute role)"),
                ("approve", "approve plans from Home Assistant (it needs the approve role)"),
            )
            if not (data.anyone_may_approve if role == "approve" else data.can(role))
        ]
        return f"**The token in use cannot {' or '.join(lacking)}.**" if lacking else ""

    async def async_step_people(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Which Horae person each Home Assistant user is. A token that fronts
        people approves only by naming the person who clicked, so a user with
        none cannot decide from Home Assistant."""
        users = [u for u in await self.hass.auth.async_get_users() if not u.system_generated and u.is_active]
        # The form's fields are the users' names, which are what a person
        # recognises; two users of one name are told apart by their id.
        names = [u.name or u.id for u in users]
        fields = {
            u.id: name if names.count(name) == 1 else f"{name} ({u.id[:6]})"
            for u, name in zip(users, names, strict=True)
        }
        current = self.config_entry.options.get(CONF_PEOPLE) or {}
        errors: dict[str, str] = {}
        if user_input is not None:
            people = {
                user_id: person
                for user_id, field_ in fields.items()
                if (person := (user_input.get(field_) or "").strip())
            }
            errors = await self._check_people(people, fields)
            if not errors:
                return self._save({}, {CONF_PEOPLE: people})
        schema = vol.Schema({vol.Optional(field_): str for field_ in fields.values()})
        suggested = user_input or {fields[u]: p for u, p in current.items() if u in fields}
        return self.async_show_form(
            step_id="people",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders={"fronts": self._fronts_note()},
        )

    async def _check_people(self, people: dict[str, str], fields: dict[str, str]) -> dict[str, str]:
        """Ask Horae about each name, where the token fronts people: a name it
        does not know is refused here rather than at the first decision."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None or not runtime.coordinator.data.fronts:
            return {}
        errors: dict[str, str] = {}
        for user_id, person in people.items():
            try:
                await runtime.client.whoami(person)
            except HoraeRequestError as exc:
                if exc.status not in (400, 403):
                    raise
                errors[fields[user_id]] = "unknown_person"
            except HoraeError:
                return {"base": "cannot_connect"}
        return errors

    def _fronts_note(self) -> str:
        runtime = getattr(self.config_entry, "runtime_data", None)
        data = runtime.coordinator.data if runtime else None
        if data is None or data.fronts:
            return ""
        return (
            "**The token in use does not front people, so Horae records decisions as the token's "
            "own and these names are not sent.** Mark it as fronting people in Horae's access file "
            "to record who decided."
        )
