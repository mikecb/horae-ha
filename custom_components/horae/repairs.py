"""Recommendations, shown as repair issues a person decides on.

A recommendation is Horae suggesting that someone do something, which is what
Home Assistant's repairs are for. Each one that is waiting on a person has an
issue, and the issue's dialog is where it is accepted, rejected, approved for
Home Assistant to carry out, reported on, or marked done.

Approving is offered only here, where a person sees the whole plan first. It
is deliberately not an action an automation could call.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from .api import HoraeError, HoraeRequestError
from .const import CONF_ACTION_ENTITIES, CONF_ACTIONS_ENABLED, DOMAIN
from .coordinator import HoraeData
from .wording import describe_actions, describe_recommendation

HEADINGS = {
    "open": "Horae recommends: {title}",
    "accepted": "Accepted, to be done: {title}",
    "approved": "Home Assistant is carrying out: {title}",
}


def _issue_id(entry: ConfigEntry, rec_id: int) -> str:
    return f"{entry.entry_id}_recommendation_{rec_id}"


@callback
def sync_issues(hass: HomeAssistant, entry: ConfigEntry, data: HoraeData) -> None:
    """One issue per recommendation waiting on a person; none for the rest."""
    if not data.reachable:
        return
    wanted = {_issue_id(entry, rec_id): rec for rec_id, rec in data.recommendations.items()}
    registry = ir.async_get(hass)
    prefix = f"{entry.entry_id}_recommendation_"
    for domain, issue_id in list(registry.issues):
        if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in wanted:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    for issue_id, rec in wanted.items():
        heading = HEADINGS.get(rec["status"], "{title}").format(title=rec["title"])
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="recommendation",
            translation_placeholders={"heading": heading},
            data={"entry_id": entry.entry_id, "recommendation_id": rec["id"]},
        )


@callback
def remove_issues(hass: HomeAssistant, entry: ConfigEntry) -> None:
    prefix = f"{entry.entry_id}_recommendation_"
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


class RecommendationFlow(RepairsFlow):
    def __init__(self, entry: ConfigEntry, rec_id: int) -> None:
        self._entry = entry
        self._rec_id = rec_id
        self._plan: dict[str, Any] | None = None
        self._reported = 0
        # The start of the schedule a person was shown, which approving names.
        self._shown_start: str | None = None

    @property
    def _runtime(self) -> Any:
        return self._entry.runtime_data

    @property
    def _rec(self) -> dict[str, Any] | None:
        return self._runtime.coordinator.data.recommendations.get(self._rec_id)

    def _entities(self, rec: dict[str, Any]) -> list[str]:
        """The entities carrying out the recommendation would set: each lever
        of a schedule, or the one its hypothesis is about."""
        if rec.get("kind") == "schedule":
            return [lv["entity"] for lv in (rec.get("plan") or {}).get("levers", []) if lv.get("entity")]
        rival_set = self._runtime.coordinator.data.rival_sets.get(rec.get("rival_set_id")) or {}
        for hypothesis in rival_set.get("hypotheses", []):
            if hypothesis.get("id") == rec.get("hypothesis_id"):
                entity = (hypothesis.get("condition") or {}).get("entity")
                return [entity] if entity else []
        return []

    def _can_approve(self, rec: dict[str, Any]) -> tuple[bool, str]:
        """Whether Home Assistant may be asked to carry it out, and if not, a
        sentence saying what stands in the way."""
        if not rec.get("executable"):
            return False, ""
        options, data = self._entry.options, self._runtime.coordinator.data
        if not options.get(CONF_ACTIONS_ENABLED):
            return False, (
                "Home Assistant could carry this out for you. To allow that, turn on "
                "carrying out actions in the integration's options."
            )
        if not data.can("execute"):
            return False, "The Horae token in use cannot carry out actions: it needs the execute role."
        if data.actions_halted:
            return False, "Actions are stopped. Turn *Allow actions* back on to approve this."
        allowed = options.get(CONF_ACTION_ENTITIES, [])
        if missing := [e for e in self._entities(rec) if e not in allowed]:
            names = ", ".join(f"`{e}`" for e in missing)
            return False, (
                f"Home Assistant could carry this out for you, but {names} "
                f"{'is' if len(missing) == 1 else 'are'} not on the list of entities Horae may set. "
                "Add them in the integration's options to allow that."
            )
        return True, "Home Assistant can carry this out for you if you approve it."

    def _placeholders(self, rec: dict[str, Any], note: str = "") -> dict[str, str]:
        return {"title": rec["title"], "details": describe_recommendation(rec), "note": note}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        rec = self._rec
        if rec is None:
            return self.async_abort(reason="gone")
        data = self._runtime.coordinator.data
        # Deciding needs the approve role and reporting a test the propose
        # role; offer only what the token can do.
        deciding = data.can("approve")
        cannot = (
            ""
            if deciding
            else "The Horae token in use cannot decide on recommendations: that needs the approve role."
        )
        if rec["status"] == "approved":
            mine = [a for a in data.actions if a["recommendation_id"] == rec["id"]]
            note = "\n\n".join(p for p in ("**Still to do:**\n" + describe_actions(mine), cannot) if p)
            return self._menu(rec, ["cancel"] if deciding else [], note)
        if rec["status"] == "accepted":
            options = ["done"] if deciding else []
            notes = [cannot]
            if rec.get("kind") == "test" and rec.get("hypothesis_id") is not None and data.can("propose"):
                options.insert(0, "report")
                notes.insert(
                    0,
                    "Report each stretch in which you deliberately held the condition on or "
                    f"off. Reported so far in this dialog: {self._reported}.",
                )
            return self._menu(rec, options, "\n\n".join(n for n in notes if n))
        if not deciding:
            return self._menu(rec, [], cannot)
        approvable, note = self._can_approve(rec)
        return self._menu(rec, (["approve"] if approvable else []) + ["accept", "reject"], note)

    def _menu(self, rec: dict[str, Any], options: list[str], note: str) -> FlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=[*options, "leave"],
            description_placeholders=self._placeholders(rec, note),
        )

    async def _call(self, request: Any) -> FlowResult | None:
        """Make a call to Horae; return an abort if it fails."""
        try:
            self._plan = await request
        except HoraeError as exc:
            return self.async_abort(reason="failed", description_placeholders={"error": str(exc)})
        await self._runtime.coordinator.async_request_refresh()
        return None

    async def async_step_leave(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return self.async_abort(reason="left")

    async def async_step_accept(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self._call(self._runtime.client.decide(self._rec_id, "accept")) or (
            self.async_abort(reason="accepted")
        )

    async def async_step_reject(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self._call(self._runtime.client.decide(self._rec_id, "reject")) or (
            self.async_create_entry(data={})
        )

    async def async_step_done(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self._call(self._runtime.client.decide(self._rec_id, "done")) or (
            self.async_create_entry(data={})
        )

    async def async_step_approve(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Show the plan and ask. Nothing is sent to Horae until this is confirmed."""
        rec = self._rec
        if rec is None:
            return self.async_abort(reason="gone")
        if user_input is None:
            return self._show_approve(rec, "")
        schedule = rec.get("kind") == "schedule"
        try:
            self._plan = await self._runtime.client.approve(
                self._rec_id, self._shown_start if schedule else None
            )
        except HoraeRequestError as exc:
            if not (schedule and exc.status == 409):
                return self.async_abort(reason="failed", description_placeholders={"error": str(exc)})
            # A schedule is planned again at every step. Show the plan as it
            # is now, and ask again.
            await self._runtime.coordinator.async_refresh()
            if (rec := self._rec) is None or rec["status"] != "open":
                return self.async_abort(reason="gone")
            changed = (rec.get("plan") or {}).get("start") != self._shown_start
            note = (
                "**The plan changed after it was shown, so it was not approved.** This is the new "
                "one; approve it if it suits."
                if changed
                else f"**Horae did not approve it:** {exc.detail}"
            )
            return self._show_approve(rec, note)
        except HoraeError as exc:
            return self.async_abort(reason="failed", description_placeholders={"error": str(exc)})
        await self._runtime.coordinator.async_request_refresh()
        self._runtime.wake_actions()
        return await self.async_step_approved()

    def _show_approve(self, rec: dict[str, Any], note: str) -> FlowResult:
        self._shown_start = (rec.get("plan") or {}).get("start")
        if entities := self._entities(rec):
            names = ", ".join(f"`{e}`" for e in entities)
            note = "\n\n".join(
                p for p in (note, f"Home Assistant will set {names} as the plan requires.") if p
            )
        return self.async_show_form(
            step_id="approve",
            data_schema=vol.Schema({}),
            description_placeholders=self._placeholders(rec, note),
        )

    async def async_step_approved(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Show exactly what was approved: every action, with its time."""
        if user_input is None:
            actions = (self._plan or {}).get("actions", [])
            return self.async_show_form(
                step_id="approved",
                data_schema=vol.Schema({}),
                description_placeholders={"actions": describe_actions(actions)},
            )
        return self.async_abort(reason="approved")

    async def async_step_cancel(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is None:
            return self.async_show_form(step_id="cancel", data_schema=vol.Schema({}))
        if failed := await self._call(self._runtime.client.cancel(self._rec_id)):
            return failed
        self._runtime.wake_actions()  # putting the device back is itself an action
        return self.async_create_entry(data={})

    async def async_step_report(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Report one stretch of a deliberate test."""
        rec = self._rec
        if rec is None:
            return self.async_abort(reason="gone")
        errors: dict[str, str] = {}
        if user_input is not None:
            since = dt_util.as_utc(dt_util.parse_datetime(user_input["since"], raise_on_error=True))
            until = dt_util.as_utc(dt_util.parse_datetime(user_input["until"], raise_on_error=True))
            if until <= since:
                errors["base"] = "until_before_since"
            elif until > dt_util.utcnow():
                errors["base"] = "in_future"
            else:
                body = {
                    "hypothesis_id": rec["hypothesis_id"],
                    "recommendation_id": rec["id"],
                    "held": user_input["held"],
                    "since": since.isoformat(),
                    "until": until.isoformat(),
                }
                if failed := await self._call(self._runtime.client.report_intervention(body)):
                    return failed
                self._reported += 1
                return await self.async_step_init()
        schema = vol.Schema(
            {
                vol.Required("held", default=True): selector.BooleanSelector(),
                vol.Required("since"): selector.DateTimeSelector(),
                vol.Required("until"): selector.DateTimeSelector(),
            }
        )
        return self.async_show_form(
            step_id="report",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
            description_placeholders={"title": rec["title"]},
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    entry = hass.config_entries.async_get_entry((data or {}).get("entry_id", ""))
    assert entry is not None and data is not None
    return RecommendationFlow(entry, data["recommendation_id"])
