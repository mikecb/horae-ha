"""How numbers, durations and the decision model's view are put into words,
and back-fill progress at its edges."""

from types import SimpleNamespace

import pytest

from custom_components.horae.backfill import Backfill
from custom_components.horae.wording import (
    describe_decider,
    describe_effects,
    describe_recommendation,
    number,
)


@pytest.mark.parametrize(
    ("value", "digits", "expected"),
    [
        (5400.0, 3, "5400"),
        (1234567.0, 3, "1230000"),
        (19.75, 3, "19.8"),
        (19.75, 4, "19.75"),
        (900.0, 4, "900"),
        (0.00123, 3, "0.00123"),
        (-7200.0, 3, "-7200"),
        (0.0, 3, "0"),
    ],
)
def test_numbers_never_use_scientific_notation(value, digits, expected):
    assert number(value, digits) == expected


def test_effects_counted_in_seconds_read_as_durations():
    """Issue #8: not "+5.4e+03 seconds outside its bounds"."""
    effects = [
        {"name": "Hall comfort", "status": "ok", "unit": "seconds outside its bounds",
         "change": 5400.0, "horizon_seconds": 604800},
        {"name": "Hall comfort", "status": "ok", "unit": "seconds outside its bounds", "change": -3600.0},
        {"name": "Uptime", "status": "ok", "unit": "seconds", "change": 45.0},
        {"name": "Heating energy", "status": "at_risk", "unit": "kWh", "change": -12345.0},
        {"name": "Odd", "status": "ok", "unit": None, "change": 0.0},
        {"name": "Unknown", "status": "unknown", "unit": "kWh", "change": None},
    ]  # fmt: skip
    assert describe_effects(effects) == [
        "Hall comfort (ok): +1.5 hours outside its bounds over 7 days",
        "Hall comfort (ok): -1 hour outside its bounds",
        "Uptime (ok): +45 seconds",
        "Heating energy (at_risk): -12300 kWh",
        "Odd (ok): 0",
        "Unknown (unknown): unknown",
    ]


def test_the_decision_models_view_is_advice_unless_it_ranks():
    """Issue #7: shown with its probability, and said to be the model's view,
    not Horae's choice, unless Horae is ranking by it."""
    advice = {"model": "clef", "probability": 0.62, "wait": 0.1, "its_choice": True, "ranking": False}
    text = describe_decider(advice)
    assert text.startswith("**The decision model's view** (clef): a 62% chance this is the one to take next")
    assert "its first choice" in text and "10% that waiting is better" in text
    assert "not Horae's choice" in text

    ranking = describe_decider({**advice, "its_choice": False, "ranking": True})
    assert "first choice" not in ranking and "not Horae's choice" not in ranking
    assert "Horae orders recommendations by it" in ranking

    assert describe_decider(None) is None
    assert describe_decider({"model": "clef"}) is None  # no probability, nothing to show
    rec = {"reason": "Because.", "decider": advice}
    assert "62% chance" in describe_recommendation(rec)
    assert "decision model" not in describe_recommendation({"reason": "Because."})


@pytest.mark.parametrize(
    ("job", "expected"),
    [
        (None, None),
        ({"start": "2026-11-01T00:00:00+00:00", "end": "2026-11-11T00:00:00+00:00",
          "cursor": "2026-11-06T00:00:00+00:00"}, 50.0),
        # Issue #8: an empty period is complete, not a division by zero.
        ({"start": "2026-11-01T00:00:00+00:00", "end": "2026-11-01T00:00:00+00:00",
          "cursor": "2026-11-01T00:00:00+00:00"}, 100.0),
        # A cursor past the end, or a job missing a field, stays in bounds.
        ({"start": "2026-11-01T00:00:00+00:00", "end": "2026-11-02T00:00:00+00:00",
          "cursor": "2026-11-03T00:00:00+00:00"}, 100.0),
        ({"start": "2026-11-01T00:00:00+00:00", "end": "2026-11-02T00:00:00+00:00"}, None),
    ],
)  # fmt: skip
def test_backfill_progress(job, expected):
    assert Backfill.progress.fget(SimpleNamespace(job=job)) == expected
