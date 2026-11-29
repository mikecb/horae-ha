"""How a hypothesis is put into words.

Horae separates "associated with" from "causes", and so must everything shown
here. A hypothesis tested only against history (basis observational) is
associated with the effect. Only one whose status is supported is presented
as established.
"""

from __future__ import annotations

from typing import Any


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
        return f"{standing}: \"{effect_title}\" may be coincidence{chance}."
    if kind == "catch_all":
        return f"{standing}: \"{effect_title}\" may have a cause nobody has proposed{chance}."
    relation = relationship(hypothesis)
    if relation == "untested":
        return f"Not yet tested: \"{title}\" is proposed as an explanation of \"{effect_title}\"."
    if relation == "causes":
        verb = "causes" if established(hypothesis) else "may cause"
    else:
        verb = "is associated with" if established(hypothesis) else "may be associated with"
    return f"{standing}: \"{title}\" {verb} \"{effect_title}\"{chance}."
