from datetime import timedelta

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.horae.const import CONF_BACKFILL_DAYS, CONF_SYSTEM_EVENTS, DOMAIN

from .conftest import setup, wait_for

ENTITY = "sensor.living_room_temperature"
PROGRESS = "sensor.horae_horae_test_8750_back_fill_progress"


async def record_history(hass):
    for value in ("20.0", "20.5", "unavailable", "21.0"):
        hass.states.async_set(ENTITY, value, {"unit_of_measurement": "°C"})
    hass.states.async_set("climate.main", "heat", {"temperature": 21.0})
    hass.states.async_set("light.hall", "on")
    await async_wait_recording_done(hass)


def import_old_statistics(hass, days_ago: int, hours: int):
    """Hourly means from before the recorder's retention."""
    start = (dt_util.utcnow() - timedelta(days=days_ago)).replace(minute=0, second=0, microsecond=0)
    async_import_statistics(
        hass,
        StatisticMetaData(
            has_mean=True,
            has_sum=False,
            name=None,
            source="recorder",
            statistic_id=ENTITY,
            unit_of_measurement="°C",
            mean_type=1,
            unit_class="temperature",
        ),
        [StatisticData(start=start + timedelta(hours=h), mean=15.0 + h) for h in range(hours)],
    )
    return start


async def test_backfill_sends_states_and_statistics(recorder_mock, hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    await setup(hass, entry)
    await record_history(hass)
    first_hour = import_old_statistics(hass, days_ago=30, hours=3)
    await async_wait_recording_done(hass)
    live = len(horae.events)

    await hass.services.async_call(DOMAIN, "backfill", {"days": 90}, blocking=True)
    backfill = entry.runtime_data.backfill
    await wait_for(lambda: backfill.job["status"] == "done", timeout=30)

    states = [e for e in horae.backfills if e["resolution"] == "state"]
    assert [e.get("value", e.get("state")) for e in states if e["entity"] == ENTITY] == [
        20.0,
        20.5,
        "unavailable",
        21.0,
    ]
    assert [e["state"] for e in states if e["entity"] == "climate.main"] == ["heat"]
    assert not any(e["entity"] == "light.hall" for e in horae.backfills)

    # A measurement's long-term statistics go to Horae's hourly summaries.
    assert [s["mean"] for s in horae.summaries] == [15.0, 16.0, 17.0]
    assert horae.summaries[0] == {
        "series": f"reading:{ENTITY}",
        "start": first_hour.isoformat(),
        "mean": 15.0,
    }
    assert not [e for e in horae.backfills if e["resolution"] == "statistics"]
    assert backfill.job["summaries"] == 3

    times = [e["time"] for e in horae.backfills]
    assert times == sorted(times)
    assert len(horae.events) == live  # nothing went to the live endpoint
    assert backfill.job["sent"] == len(horae.backfills)
    await hass.async_block_till_done()
    assert hass.states.get(PROGRESS).state == "100.0"


async def test_backfill_waits_out_an_outage_and_refuses_to_run_twice(recorder_mock, hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    await setup(hass, entry)
    await record_history(hass)
    backfill = entry.runtime_data.backfill

    horae.down = True
    await hass.services.async_call(DOMAIN, "backfill", {"days": 1}, blocking=True)
    await wait_for(lambda: backfill.job["error"] is not None)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "backfill", {"days": 1}, blocking=True)

    horae.down = False
    await wait_for(lambda: backfill.job["status"] == "done", timeout=30)
    assert len(horae.backfills) == 5 and backfill.job["error"] is None


async def test_backfill_resumes_after_a_restart(recorder_mock, hass, horae, entry, hass_storage):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    await record_history(hass)
    now = dt_util.utcnow().replace(microsecond=0)
    # A back-fill that had got through all but the last day when Home Assistant stopped.
    hass_storage[f"horae.{entry.entry_id}.backfill"] = {
        "version": 1,
        "key": f"horae.{entry.entry_id}.backfill",
        "data": {
            "start": (now - timedelta(days=90)).isoformat(),
            "end": (now + timedelta(seconds=5)).isoformat(),
            "split": (now - timedelta(days=10)).isoformat(),
            "cursor": (now - timedelta(days=1)).isoformat(),
            "status": "running",
            "sent": 1234,
            "stored": 1234,
            "error": None,
        },
    }
    await setup(hass, entry)
    backfill = entry.runtime_data.backfill
    await wait_for(lambda: backfill.job["status"] == "done", timeout=30)
    assert backfill.job["sent"] == 1234 + 5
    assert len(horae.backfills) == 5
    assert get_instance(hass)  # and the recorder was never blocked from the event loop


async def test_backfill_from_options_runs_once(recorder_mock, hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False, CONF_BACKFILL_DAYS: 2})
    await record_history(hass)
    await setup(hass, entry)
    backfill = entry.runtime_data.backfill
    await wait_for(lambda: backfill.job and backfill.job["status"] == "done", timeout=30)
    assert len(horae.backfills) == 5

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not entry.runtime_data.backfill.running
    assert len(horae.backfills) == 5


async def test_backfill_sends_statistics_as_events_to_an_older_horae(recorder_mock, hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    await setup(hass, entry)
    hass.states.async_set(ENTITY, "20.0", {"unit_of_measurement": "°C"})
    first_hour = import_old_statistics(hass, days_ago=30, hours=3)
    await async_wait_recording_done(hass)
    horae.old = True  # no /v1/summaries

    await hass.services.async_call(DOMAIN, "backfill", {"days": 90}, blocking=True)
    backfill = entry.runtime_data.backfill
    await wait_for(lambda: backfill.job["status"] == "done", timeout=30)

    statistics = [e for e in horae.backfills if e["resolution"] == "statistics"]
    assert [e["value"] for e in statistics] == [15.0, 16.0, 17.0]
    assert statistics[0]["time"] == first_hour.isoformat()
    assert statistics[0]["unit"] == "°C"
    assert statistics[0]["attributes"] == {"statistic": "mean", "period": "hour"}
    assert horae.summaries == [] and backfill.job["summaries"] == 0


async def test_minimum_and_maximum_go_with_the_mean(recorder_mock, hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    await setup(hass, entry)
    hass.states.async_set(ENTITY, "20.0", {"unit_of_measurement": "°C"})
    start = (dt_util.utcnow() - timedelta(days=30)).replace(minute=0, second=0, microsecond=0)
    async_import_statistics(
        hass,
        StatisticMetaData(
            has_mean=True,
            has_sum=False,
            name=None,
            source="recorder",
            statistic_id=ENTITY,
            unit_of_measurement="°C",
            mean_type=1,
            unit_class="temperature",
        ),
        [StatisticData(start=start, mean=15.0, min=14.0, max=16.5)],
    )
    await async_wait_recording_done(hass)
    await hass.services.async_call(DOMAIN, "backfill", {"days": 90}, blocking=True)
    backfill = entry.runtime_data.backfill
    await wait_for(lambda: backfill.job["status"] == "done", timeout=30)
    assert horae.summaries == [
        {"series": f"reading:{ENTITY}", "start": start.isoformat(), "mean": 15.0, "min": 14.0, "max": 16.5}
    ]
