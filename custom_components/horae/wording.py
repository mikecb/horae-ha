"""How a hypothesis is put into words.

Horae separates "associated with" from "causes", and so must everything shown
here. A hypothesis tested only against history (basis observational) is
associated with the effect. Only one whose status is supported is presented
as established.
"""

from __future__ import annotations

import math
from typing import Any

from homeassistant.util import dt as dt_util


def relationship(hypothesis: dict[str, Any]) -> str | None:
    """How the hypothesis relates to the effect, in Horae's terms."""
    if hypothesis.get("kind") != "cause":
        return None  # coincidence and the unproposed cause claim no relationship
    basis = hypothesis.get("basis")
    if basis == "interventional":
        return "causes"
    if basis == "observational":
        return "associated with"
    return "untested"


def established(hypothesis: dict[str, Any]) -> bool:
    return hypothesis.get("status") == "supported"


def summarize(hypothesis: dict[str, Any], effect_title: str) -> str:
    """One sentence that claims no more than the evidence does."""
    title = hypothesis.get("title", "Unnamed hypothesis")
    posterior = hypothesis.get("posterior")
    chance = f" (probability {posterior:.0%})" if posterior is not None else ""
    kind = hypothesis.get("kind")
    standing = "Supported" if established(hypothesis) else "Not established"
    if kind == "null":
        return f'{standing}: "{effect_title}" may be coincidence{chance}.'
    if kind == "catch_all":
        return f'{standing}: "{effect_title}" may have a cause nobody has proposed{chance}.'
    relation = relationship(hypothesis)
    if relation == "untested":
        return f'Not yet tested: "{title}" is proposed as an explanation of "{effect_title}".'
    if relation == "causes":
        verb = "causes" if established(hypothesis) else "may cause"
    else:
        verb = "is associated with" if established(hypothesis) else "may be associated with"
    return f'{standing}: "{title}" {verb} "{effect_title}"{chance}.'


def number(value: float, digits: int = 3) -> str:
    """A number to a few significant figures, never in scientific notation:
    5400 rather than 5.4e+03."""
    if not math.isfinite(value):
        return str(value)
    if value == 0:
        return "0"
    rounded = float(f"{value:.{digits}g}")
    decimals = max(digits - 1 - math.floor(math.log10(abs(rounded))), 0)
    text = f"{rounded:.{decimals}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def describe_anomaly(anomaly: dict[str, Any]) -> str:
    """One sentence for a notification."""
    subject = anomaly.get("entity") or anomaly.get("series", "A series")
    text = f"{subject} is {anomaly.get('direction', 'away')} against its forecast"
    observed, expected = anomaly.get("peak_observed"), anomaly.get("peak_expected")
    if observed is not None and expected is not None:
        text += f": {number(observed, 4)} where about {number(expected, 4)} was expected"
    importance = anomaly.get("importance")
    if importance == "urgent":
        text += ". It touches an objective that is at risk or breached"
    elif importance == "relevant":
        text += ". It touches an objective that is currently fine"
    return f"{text}. (Anomaly {anomaly.get('id')})"


def _duration(seconds: float) -> str:
    """A length of time in the largest unit that fits: 1.5 hours, 7 days."""
    magnitude = abs(seconds)
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        if magnitude >= size or unit == "second":
            n = number(magnitude / size)
            return f"{'-' if seconds < 0 else ''}{n} {unit}{'' if n == '1' else 's'}"
    raise AssertionError  # the loop always returns


def _amount(change: float, unit: str) -> str:
    """A change in an objective's own units, signed. A unit counted in seconds,
    such as seconds outside its bounds, is shown as a duration."""
    if unit == "seconds" or unit.startswith("seconds "):
        text = f"{_duration(change)}{unit.removeprefix('seconds')}"
    else:
        text = f"{number(change)} {unit}".strip()
    return text if text.startswith("-") or change == 0 else f"+{text}"


def describe_effects(effects: list[dict[str, Any]] | None) -> list[str]:
    """What a recommendation would do to each objective, one line each, in that
    objective's own units. They are not comparable, so they are never summed."""
    lines = []
    for e in effects or []:
        change = e.get("change")
        amount = _amount(change, e.get("unit") or "") if change is not None else "unknown"
        over = f" over {_duration(e['horizon_seconds'])}" if e.get("horizon_seconds") else ""
        lines.append(f"{e.get('name', 'Objective')} ({e.get('status', 'unknown')}): {amount}{over}")
    return lines


EFFORT = {1: "trivial", 2: "small", 3: "moderate", 4: "large", 5: "a project"}


def _at(when: str | None) -> str:
    """A time from Horae, in local time."""
    parsed = dt_util.parse_datetime(when or "")
    return dt_util.as_local(parsed).strftime("%a %d %b %H:%M") if parsed else "?"


def _mean(values: list[float] | None) -> float | None:
    found = [v for v in values or [] if v is not None]
    return sum(found) / len(found) if found else None


def describe_schedule(plan: dict[str, Any]) -> list[str]:
    """A schedule's changes, each with its time, and what the model predicts
    with the schedule beside what it predicts if things are left alone."""
    parts = []
    steps = [
        f"- {_at(step.get('at'))}: turn `{step.get('entity')}` {step.get('state')}"
        for step in plan.get("steps") or []
    ]
    if steps:
        parts.append("**The schedule:**\n" + "\n".join(steps))
    lines = []
    for target, band in (plan.get("predicted") or {}).items():
        mean = _mean(band.get("mean"))
        if mean is None:
            continue
        low, high = _mean(band.get("low")), _mean(band.get("high"))
        line = f"- `{target}`: about {number(mean)} on average"
        if low is not None and high is not None:
            line += f" (90% band {number(low)} to {number(high)})"
        if (left := _mean((plan.get("if_left") or {}).get(target))) is not None:
            line += f"; about {number(left)} if left alone"
        lines.append(line)
    if lines:
        parts.append("**Predicted over the plan** (a model's forecast, not a promise):\n" + "\n".join(lines))
    return parts


def describe_recommendation(rec: dict[str, Any]) -> str:
    """The reason, the plan and what it costs, as Markdown for a repair dialog."""
    parts = [rec.get("reason", "")]
    plan = rec.get("plan") or {}
    if rec.get("kind") == "schedule":
        parts.extend(describe_schedule(plan))
    elif steps := plan.get("steps"):
        parts.append(f"**What to do:** {steps}")
    facts = []
    if (effort := rec.get("effort")) is not None:
        facts.append(f"Effort: {effort} of 5 ({EFFORT.get(effort, '')})")
    if rec.get("risk"):
        facts.append(f"Risk: {rec['risk']}")
    if (chance := rec.get("chance_decisive")) is not None:
        facts.append(f"Chance the test settles it: {chance:.0%}")
    if facts:
        parts.append("\n".join(f"- {f}" for f in facts))
    if decider := describe_decider(rec.get("decider")):
        parts.append(decider)
    if effects := describe_effects(rec.get("effects")):
        parts.append(
            "**Expected effect on each objective** (each in its own units; they cannot be added "
            "together):\n" + "\n".join(f"- {line}" for line in effects)
        )
    return "\n\n".join(p for p in parts if p)


def describe_decider(decider: dict[str, Any] | None) -> str | None:
    """The learned decision model's view of a recommendation. Unless Horae is
    letting it rank, it is advice beside the rules' order, not Horae's choice."""
    if not decider or decider.get("probability") is None:
        return None
    model = f" ({decider['model']})" if decider.get("model") else ""
    text = (
        f"**The decision model's view**{model}: a {decider['probability']:.0%} chance this is the "
        "one to take next"
    )
    if decider.get("its_choice"):
        text += ", its first choice"
    if decider.get("wait") is not None:
        text += f"; {decider['wait']:.0%} that waiting is better"
    if decider.get("ranking"):
        return f"{text}. Horae orders recommendations by it, within the same question and urgency."
    return f"{text}. This is the model's view, not Horae's choice: the order shown is Horae's own."


def describe_actions(actions: list[dict[str, Any]]) -> str:
    """Every action of a plan with its time (local), as a Markdown list."""
    lines = []
    for a in sorted(actions, key=lambda a: a.get("not_before", "")):
        at = _at(a.get("not_before"))
        what = f"turn `{a.get('entity')}` {(a.get('operation') or {}).get('state')}"
        if a.get("kind") in ("restore", "rollback"):
            what += " (putting it back)"
        lines.append(f"- {at}: {what} [{a.get('status')}]")
    return "\n".join(lines) or "No actions."


MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _names(numbers: list[int], names: tuple[str, ...], offset: int) -> str:
    words = [names[n - offset] for n in sorted(numbers)]
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + f" or {words[-1]}"


def describe_calendar(condition: dict[str, Any]) -> str:
    """A calendar condition in words, as a title for the hypothesis."""
    parts = []
    if condition.get("months"):
        parts.append(f"in {_names(condition['months'], MONTHS, 1)}")
    if condition.get("weekdays"):
        parts.append(f"on {_names(condition['weekdays'], WEEKDAYS, 0)}")
    if condition.get("hour_from") is not None:
        parts.append(f"from {condition['hour_from']:02d}:00 to {condition['hour_to'] % 24:02d}:00")
    if condition.get("daylight_above") is not None:
        parts.append(f"with more than {number(condition['daylight_above'])} hours of daylight")
    if condition.get("daylight_below") is not None:
        parts.append(f"with less than {number(condition['daylight_below'])} hours of daylight")
    if condition.get("sun"):
        parts.append("while the sun is up" if condition["sun"] == "up" else "while the sun is down")
    text = " ".join(parts) or "at any time"
    return text[0].upper() + text[1:]
