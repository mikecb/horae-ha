"""How a hypothesis is put into words.

Horae separates "associated with" from "causes", and so must everything shown
here. A hypothesis tested only against history (basis observational) is
associated with the effect. Only one whose status is supported is presented
as established.
"""

from __future__ import annotations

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


def describe_anomaly(anomaly: dict[str, Any]) -> str:
    """One sentence for a notification."""
    subject = anomaly.get("entity") or anomaly.get("series", "A series")
    text = f"{subject} is {anomaly.get('direction', 'away')} against its forecast"
    observed, expected = anomaly.get("peak_observed"), anomaly.get("peak_expected")
    if observed is not None and expected is not None:
        text += f": {observed:g} where about {expected:g} was expected"
    importance = anomaly.get("importance")
    if importance == "urgent":
        text += ". It touches an objective that is at risk or breached"
    elif importance == "relevant":
        text += ". It touches an objective that is currently fine"
    return f"{text}. (Anomaly {anomaly.get('id')})"


def _duration(seconds: float) -> str:
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds / size
            return f"{n:g} {unit}{'' if n == 1 else 's'}"
    return f"{seconds:g} seconds"


def describe_effects(effects: list[dict[str, Any]] | None) -> list[str]:
    """What a recommendation would do to each objective, one line each, in that
    objective's own units. They are not comparable, so they are never summed."""
    lines = []
    for e in effects or []:
        change = e.get("change")
        amount = f"{change:+.3g} {e.get('unit', '')}".strip() if change is not None else "unknown"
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
        line = f"- `{target}`: about {mean:.3g} on average"
        if low is not None and high is not None:
            line += f" (90% band {low:.3g} to {high:.3g})"
        if (left := _mean((plan.get("if_left") or {}).get(target))) is not None:
            line += f"; about {left:.3g} if left alone"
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
    if effects := describe_effects(rec.get("effects")):
        parts.append(
            "**Expected effect on each objective** (each in its own units; they cannot be added "
            "together):\n" + "\n".join(f"- {line}" for line in effects)
        )
    return "\n\n".join(p for p in parts if p)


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
