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
from .people import NOT_MAPPED, person_of, request_user
from .wording import MONTHS, WEEKDAYS, describe_actions, describe_calendar, describe_recommendation

DIRECTIONS = ["either", "increases", "decreases"]
RATIONALE = "Proposed by a person in Home Assistant."

HEADINGS = {
    "open": "Horae recommends: {title}",
    "accepted": "Accepted, to be done: {title}",
    "approved": "Home Assistant is carrying out: {title}",
}


def _choices(names: tuple[str, ...], first: int) -> list[selector.SelectOptionDict]:
    return [selector.SelectOptionDict(value=str(i + first), label=n) for i, n in enumerate(names)]


def _issue_id(entry: ConfigEntry, rec_id: int) -> str:
    return f"{entry.entry_id}_recommendation_{rec_id}"


def _alert_has_ended(rec: dict[str, Any], data: HoraeData) -> bool:
    """Whether an open recommendation is about an anomaly that has since closed.

    Horae keeps re-testing an anomaly's causes after it ends, so it may keep
    such a recommendation open for a long time. It stays in Horae and on the
    recommendations sensor; it just does not ask a person for anything here.
    One a person has already accepted or approved is always shown."""
    if rec.get("status") != "open":
        return False
    rival_set = data.rival_sets.get(rec.get("rival_set_id")) or {}
    anomaly_id = rival_set.get("anomaly_id")
    if anomaly_id is None:
        return False  # a schedule, a question a person asked, or a set not listed
    return anomaly_id not in {a.get("id") for a in data.anomalies}


@callback
def sync_issues(hass: HomeAssistant, entry: ConfigEntry, data: HoraeData) -> None:
    """One issue per recommendation waiting on a person, while the anomaly it
    is about is still open; none for the rest."""
    if not data.reachable:
        return
    wanted = {
        _issue_id(entry, rec_id): rec
        for rec_id, rec in data.recommendations.items()
        if not _alert_has_ended(rec, data)
    }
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
        self._proposed: list[str] = []  # causes offered in this dialog
        self._series: list[str] | None = None
        self._error = ""  # why Horae refused the last cause offered
        # The Home Assistant user deciding, from the request that opened the
        # dialog: a decision is recorded as theirs.
        self._user_id = request_user()

    @property
    def _runtime(self) -> Any:
        return self._entry.runtime_data

    @property
    def _person(self) -> str | None:
        """The person to name on a decision: only for a token that fronts people."""
        self._user_id = request_user() or self._user_id
        if not self._runtime.coordinator.data.fronts:
            return None
        return person_of(self._entry, self._user_id)

    def _cannot_decide(self, data: HoraeData) -> str:
        """Why the person here cannot decide on recommendations, if they cannot."""
        if not data.fronts:
            return (
                ""
                if data.can("approve")
                else ("The Horae token in use cannot decide on recommendations: that needs the approve role.")
            )
        person = self._person
        if person is None:
            return NOT_MAPPED
        if not data.may_approve(person):
            return f"Horae does not let {person} decide on recommendations: that needs the approve role."
        return ""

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
        # role; offer only what the token, and the person deciding, can do.
        cannot = self._cannot_decide(data)
        deciding = not cannot
        offer, offered = self._offer(rec)
        if rec["status"] == "approved":
            mine = [a for a in data.actions if a["recommendation_id"] == rec["id"]]
            note = "\n\n".join(p for p in ("**Still to do:**\n" + describe_actions(mine), cannot) if p)
            return self._menu(rec, ["cancel"] if deciding else [], note)
        if rec["status"] == "accepted":
            options = offer + (["done"] if deciding else [])
            notes = [offered, cannot]
            if rec.get("kind") == "test" and rec.get("hypothesis_id") is not None and data.can("propose"):
                options.insert(0, "report")
                notes.insert(
                    0,
                    "Report each stretch in which you deliberately held the condition on or "
                    f"off. Reported so far in this dialog: {self._reported}.",
                )
            return self._menu(rec, options, "\n\n".join(n for n in notes if n))
        if not deciding:
            return self._menu(rec, offer, "\n\n".join(n for n in (offered, cannot) if n))
        approvable, note = self._can_approve(rec)
        options = (["approve"] if approvable else []) + offer + ["accept", "reject"]
        return self._menu(rec, options, "\n\n".join(n for n in (offered, note) if n))

    def _offer(self, rec: dict[str, Any]) -> tuple[list[str], str]:
        """Where Horae asks for more causes, offer a way to propose one, and say
        what has been proposed in this dialog so far."""
        if rec.get("kind") != "investigate" or not rec.get("rival_set_id"):
            return [], ""
        if not self._runtime.coordinator.data.can("propose"):
            return [], "The Horae token in use cannot propose causes: that needs the propose role."
        if not self._proposed:
            return ["propose"], ""
        return ["propose"], "**Proposed in this dialog:**\n" + "\n".join(f"- {t}" for t in self._proposed)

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
        return await self._call(self._runtime.client.decide(self._rec_id, "accept", person=self._person)) or (
            self.async_abort(reason="accepted")
        )

    async def async_step_reject(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self._call(self._runtime.client.decide(self._rec_id, "reject", person=self._person)) or (
            self.async_create_entry(data={})
        )

    async def async_step_done(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self._call(self._runtime.client.decide(self._rec_id, "done", person=self._person)) or (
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
                self._rec_id, self._shown_start if schedule else None, person=self._person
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
        if failed := await self._call(self._runtime.client.cancel(self._rec_id, person=self._person)):
            return failed
        self._runtime.wake_actions()  # putting the device back is itself an action
        return self.async_create_entry(data={})

    # Proposing a cause

    async def async_step_propose(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        rec = self._rec
        if rec is None:
            return self.async_abort(reason="gone")
        return self.async_show_menu(
            step_id="propose",
            menu_options=["propose_calendar", "propose_state", "propose_series", "propose_words", "init"],
            description_placeholders={"title": rec["title"]},
        )

    async def _offer_hypothesis(
        self, user_input: dict[str, Any], condition: dict[str, Any], title: str
    ) -> dict[str, str]:
        """Send one hypothesis. Returns form errors, empty if Horae took it."""
        body: dict[str, Any] = {
            "title": (user_input.get("title") or "").strip() or title,
            "condition": condition,
            "lag_min_seconds": 0,
            "lag_max_seconds": int(user_input.get("lag_minutes") or 0) * 60,
            "rationale": RATIONALE,
            "source": "user",
        }
        if user_input.get("direction") in ("increases", "decreases"):
            body["direction"] = user_input["direction"]
        try:
            await self._runtime.client.add_hypothesis(self._rec["rival_set_id"], body)
        except HoraeRequestError as exc:
            self._error = exc.detail or str(exc)
            return {"base": "refused"}
        except HoraeError as exc:
            self._error = str(exc)
            return {"base": "refused"}
        self._proposed.append(body["title"])
        await self._runtime.coordinator.async_request_refresh()
        return {}

    def _common(self, lag: bool = True) -> dict[Any, Any]:
        fields: dict[Any, Any] = {
            vol.Required("direction", default="either"): selector.SelectSelector(
                selector.SelectSelectorConfig(options=DIRECTIONS, translation_key="direction")
            ),
        }
        if lag:
            fields[vol.Optional("lag_minutes", default=0)] = selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=1440, step=5, unit_of_measurement="min")
            )
        fields[vol.Optional("title")] = selector.TextSelector()
        return fields

    def _show_cause(self, step_id: str, schema: dict[Any, Any], user_input, errors, note: str = ""):
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(vol.Schema(schema), user_input or {}),
            errors=errors,
            description_placeholders={
                "title": self._rec["title"],
                "error": self._error,
                "note": note,
            },
        )

    async def async_step_propose_calendar(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """A cause outside the house: the season, the day of the week, daylight."""
        if self._rec is None:
            return self.async_abort(reason="gone")
        allowed = self._runtime.coordinator.data.health.get("calendar") or {}
        errors: dict[str, str] = {}
        if user_input is not None:
            condition: dict[str, Any] = {"kind": "calendar"}
            if user_input.get("months"):
                condition["months"] = sorted(int(m) for m in user_input["months"])
            if user_input.get("weekdays"):
                condition["weekdays"] = sorted(int(d) for d in user_input["weekdays"])
            daylight = user_input.get("daylight", "any")
            if daylight in ("above", "below"):
                condition[f"daylight_{daylight}"] = float(user_input.get("daylight_hours") or 12)
            if user_input.get("sun", "any") in ("up", "down"):
                condition["sun"] = user_input["sun"]
            if len(condition) == 1:
                errors["base"] = "nothing_chosen"
            elif not (
                errors := await self._offer_hypothesis(user_input, condition, describe_calendar(condition))
            ):
                return await self.async_step_init()
        schema: dict[Any, Any] = {
            vol.Optional("months"): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value=str(i + 1), label=m) for i, m in enumerate(MONTHS)
                    ],
                    multiple=True,
                )
            ),
            vol.Optional("weekdays"): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value=str(i), label=d) for i, d in enumerate(WEEKDAYS)
                    ],
                    multiple=True,
                )
            ),
        }
        if allowed.get("day_length"):
            schema[vol.Required("daylight", default="any")] = selector.SelectSelector(
                selector.SelectSelectorConfig(options=["any", "above", "below"], translation_key="daylight")
            )
            schema[vol.Optional("daylight_hours", default=12)] = selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=24, step=0.5, unit_of_measurement="h")
            )
        if allowed.get("sun"):
            schema[vol.Required("sun", default="any")] = selector.SelectSelector(
                selector.SelectSelectorConfig(options=["any", "up", "down"], translation_key="sun")
            )
        note = (
            ""
            if allowed.get("day_length")
            else "Day length and the sun can be offered once Horae is told where the site is "
            "(HORAE_LATITUDE and HORAE_LONGITUDE)."
        )
        return self._show_cause("propose_calendar", {**schema, **self._common()}, user_input, errors, note)

    async def async_step_propose_state(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """A cause in the house: an entity in a state."""
        if self._rec is None:
            return self.async_abort(reason="gone")
        errors: dict[str, str] = {}
        if user_input is not None:
            entity, state = user_input["entity"], user_input["state"].strip()
            condition = {"kind": "state", "entity": entity, "state": state}
            if not (errors := await self._offer_hypothesis(user_input, condition, f"{entity} is {state}")):
                return await self.async_step_init()
        schema = {
            vol.Required("entity"): selector.EntitySelector(),
            vol.Required("state"): selector.TextSelector(),
            **self._common(),
        }
        return self._show_cause("propose_state", schema, user_input, errors)

    async def async_step_propose_series(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """A cause among everything Horae receives: a series above or below a level."""
        if self._rec is None:
            return self.async_abort(reason="gone")
        if self._series is None:
            try:
                self._series = sorted(s["id"] for s in await self._runtime.client.series())
            except HoraeError as exc:
                return self.async_abort(reason="failed", description_placeholders={"error": str(exc)})
        errors: dict[str, str] = {}
        if user_input is not None:
            series, side, level = user_input["series"], user_input["side"], float(user_input["level"])
            condition = {"kind": "exceeds", "series": series, side: level}
            words = "above" if side == "above" else "below"
            if not (
                errors := await self._offer_hypothesis(user_input, condition, f"{series} {words} {level:g}")
            ):
                return await self.async_step_init()
        schema = {
            vol.Required("series"): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=self._series, custom_value=True, mode=selector.SelectSelectorMode.DROPDOWN
                )
            ),
            vol.Required("side", default="above"): selector.SelectSelector(
                selector.SelectSelectorConfig(options=["above", "below"], translation_key="side")
            ),
            vol.Required("level"): selector.NumberSelector(
                selector.NumberSelectorConfig(mode=selector.NumberSelectorMode.BOX, step="any")
            ),
            **self._common(),
        }
        return self._show_cause("propose_series", schema, user_input, errors)

    async def async_step_propose_words(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """An idea in words, for Horae's language model to write down as hypotheses."""
        if self._rec is None:
            return self.async_abort(reason="gone")
        errors: dict[str, str] = {}
        if user_input is not None:
            text = user_input["text"].strip()
            try:
                answer = await self._runtime.client.suggest(self._rec["rival_set_id"], text)
            except HoraeRequestError as exc:
                self._error = exc.detail or str(exc)
                errors["base"] = "refused"
            except HoraeError as exc:
                self._error = str(exc)
                errors["base"] = "refused"
            else:
                pending = answer.get("llm") == "pending"
                self._proposed.append(
                    f"“{text}”: "
                    + (
                        "Horae is writing it down as hypotheses to test."
                        if pending
                        else "kept as a note. Horae has no language model to turn it into a test, "
                        "so propose it as a condition if you can."
                    )
                )
                await self._runtime.coordinator.async_request_refresh()
                return await self.async_step_init()
        schema = {vol.Required("text"): selector.TextSelector(selector.TextSelectorConfig(multiline=True))}
        return self._show_cause("propose_words", schema, user_input, errors)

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
