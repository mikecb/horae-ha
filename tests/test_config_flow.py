from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType

from custom_components.horae.const import (
    CONF_BACKFILL_DAYS,
    CONF_DOMAINS,
    CONF_SYSTEM_EVENTS,
    CONF_TOKEN,
    CONF_URL,
    DOMAIN,
)

from .conftest import TOKEN, URL, setup


async def _start(hass):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})


async def test_user_flow(hass, horae):
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: f" {URL}/v1/ ", CONF_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result.get("errors")
    assert result["data"] == {CONF_URL: URL, CONF_TOKEN: TOKEN}
    assert result["title"] == "Horae (horae.test:8750)"
    await hass.async_block_till_done()


async def test_user_flow_errors_then_recovers(hass, horae):
    result = await _start(hass)
    flow = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(flow, {CONF_URL: "horae.test"})
    assert result["errors"] == {"base": "invalid_url"}

    result = await hass.config_entries.flow.async_configure(flow, {CONF_URL: URL, CONF_TOKEN: "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}

    horae.down = True
    result = await hass.config_entries.flow.async_configure(flow, {CONF_URL: URL, CONF_TOKEN: TOKEN})
    assert result["errors"] == {"base": "cannot_connect"}

    horae.down = False
    result = await hass.config_entries.flow.async_configure(flow, {CONF_URL: URL, CONF_TOKEN: TOKEN})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_one_entry_per_server(hass, horae, entry):
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_when_token_is_refused(hass, horae, entry):
    horae.token = "rotated"
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["step_id"] for f in flows] == ["reauth_confirm"]

    result = await hass.config_entries.flow.async_configure(flows[0]["flow_id"], {CONF_TOKEN: "still-wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(flows[0]["flow_id"], {CONF_TOKEN: "rotated"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_TOKEN] == "rotated"
    assert hass.states.get("binary_sensor.horae_horae_test_8750_reachable").state == "on"


async def test_reconfigure_keeps_token_when_left_empty(hass, horae, entry):
    await setup(hass, entry)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_URL: URL, CONF_TOKEN: TOKEN}
    await hass.async_block_till_done()


async def test_options_flow(hass, horae, entry):
    await setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "forwarding"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_DOMAINS: ["climate"], CONF_SYSTEM_EVENTS: False, CONF_BACKFILL_DAYS: 30, "buffer_size": 5000},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_DOMAINS] == ["climate"]
    assert entry.options[CONF_BACKFILL_DAYS] == 30
    assert entry.runtime_data.system_events is None  # reloaded with the new options
