# Horae for Home Assistant

[![CI](https://github.com/mikecb/horae-ha/actions/workflows/ci.yml/badge.svg)](https://github.com/mikecb/horae-ha/actions/workflows/ci.yml)
[![Validate](https://github.com/mikecb/horae-ha/actions/workflows/validate.yml/badge.svg)](https://github.com/mikecb/horae-ha/actions/workflows/validate.yml)
[![HACS](https://img.shields.io/badge/HACS-custom-41BDF5.svg)](https://hacs.xyz)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)

The Home Assistant integration for [Horae](https://github.com/mikecb/horae). It sends
Home Assistant's data to a Horae server and shows what Horae concludes. It does no
analysis of its own: it forwards and displays, and Horae reasons.

The two meet only at Horae's HTTP API. Horae never calls Home Assistant.

## Install

With HACS: add `https://github.com/mikecb/horae-ha` as a custom repository of type
*Integration*, install **Horae**, and restart Home Assistant. Without HACS, copy
`custom_components/horae` into your `config/custom_components` directory.

Then go to **Settings → Devices & services → Add integration → Horae** and enter:

- the server's base URL, for example `http://nas.local:8750`;
- a bearer token, one of those in `HORAE_TOKENS` on the server.

Both are checked against `GET /v1/health`. If the token is later refused, Home
Assistant asks for a new one. The URL can be changed with **Reconfigure**.

Needs Home Assistant 2026.2 or later. CI tests against 2026.2 and the current release.

## What is sent

Choose what to forward under **Configure**. An entity is forwarded if it matches
any of the chosen domains, areas, labels or entities, unless it is excluded. Until
you choose, the `climate`, `sensor` and `binary_sensor` domains are forwarded.
Horae's own entities are never sent back to it.

| Data | Endpoint | Notes |
|---|---|---|
| State changes | `POST /v1/events` | Numeric sensor states as `value` with their unit; everything else as `state`. `unavailable` and `unknown` are sent too, since Horae uses gaps as evidence. A change that alters neither the state nor a forwarded attribute is not sent. |
| Entities and topology | `POST /v1/entities`, `POST /v1/relations` | Each entity with its area, integration, device and, where known, MAC and IP address; plus the devices, areas and integrations it refers to. Sent at startup and whenever a registry changes. A relation that stops holding is withdrawn. |
| System events | `POST /v1/events` | Starts and stops, version changes (core, OS, add-ons, anything with an `update` entity), config entry failures, retries and reloads, and warnings and errors from the log. Can be turned off. |
| History | `POST /v1/backfill` | See below. |

Attributes are limited to those that carry meaning for the entity type. For
`climate` that is current temperature, target temperature (and the high and low
targets), HVAC action, fan mode, preset and humidity; the HVAC mode is the state.

### Outages

Events are sent every five seconds, or sooner when 500 are waiting. If Horae
cannot be reached they are held in memory and sent in order when it returns,
retrying with a backoff of up to five minutes. Resending is safe because Horae
skips events it already has.

The buffer holds 100,000 events by default (configurable). When it is full the
oldest are dropped, and the **Dropped events** sensor counts them. The buffer is
not kept across a Home Assistant restart; on a clean shutdown it is flushed first.

Log entries are capped at 60 a minute so that a log storm cannot crowd out state
changes.

### Back-fill

The `horae.backfill` action sends recorder history for the selected entities,
oldest first. Periods the recorder has purged come from hourly long-term
statistics (`"resolution": "statistics"`); the rest from full-resolution states
(`"resolution": "state"`).

```yaml
action: horae.backfill
data:
  days: 90
```

Progress is saved after every window, so a back-fill carries on where it stopped
after a restart, and waits out a Horae outage. **Back-fill progress** shows how far
it has got. Setting *History to back-fill* in the options runs one automatically,
once, after setup.

## What is shown

| Entity | Shows |
|---|---|
| `binary_sensor.…_reachable` | Whether Horae answers. Attributes: version, LLM backend status, forecast server status, detection status. |
| `sensor.…_open_anomalies` | The number of open anomalies, with the anomalies as an attribute. |
| One sensor per open rival set | The leading hypothesis. Attributes: `probability`, `status`, `established`, `relationship`, `summary`, `rivals`, `latest_evidence` and `notes`. Removed when the set closes. |
| `sensor.…_dropped_events`, `…_buffered_events`, `…_back_fill_progress` | Diagnostics. |

Horae is polled once a minute. If the server offers `GET /v1/stream`, the
integration listens to it and refreshes at once when something happens; polling
continues underneath either way.

### Reading a hypothesis

The integration keeps Horae's distinction between *associated with* and *causes*:

- `relationship` is `associated with` when the hypothesis has only been tested
  against history (`basis: observational`), and `causes` only when Horae has shown
  it by intervention.
- `established` is true only when the hypothesis's `status` is `supported`.
- `summary` puts both into one sentence, for example
  *Not established: "Patio door open" may be associated with "Living room colder
  than forecast" (probability 62%).*

The leading hypothesis can be "coincidence" or "a cause nobody has proposed";
those are real rivals in every set and are shown as such.

`notes` holds remarks from the proposer that could not be made into a testable
hypothesis. Nothing in it has been tested.

### Events and actions

`horae_anomaly` fires when an anomaly opens and when it closes, with `action`
(`opened` or `closed`) and the anomaly's fields:

```yaml
triggers:
  - trigger: event
    event_type: horae_anomaly
    event_data:
      action: opened
actions:
  - action: notify.mobile_app_phone
    data:
      message: "Horae: {{ trigger.event.data.series }} is {{ trigger.event.data.direction }}"
```

`horae.investigate` asks Horae to propose and test hypotheses for an anomaly
again. Horae already does this by itself when a live anomaly opens.

```yaml
action: horae.investigate
data:
  anomaly_id: 12
```

## Not built yet

These wait on Horae endpoints that do not exist yet:

- **Recommendations** (`/v1/recommendations`): repair issues with accept and
  reject, and the `horae_recommendation` event.
- **Carrying out actions** (`/v1/actions`): mapping Horae's action requests to an
  allow-list of Home Assistant actions, with approval.

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements_test.txt ruff pre-commit
pre-commit install
pytest
```

The tests run the integration inside Home Assistant's test harness against a
mocked Horae API (`tests/conftest.py`). `ruff check .` and `ruff format --check .`
must pass.

Three workflows run on GitHub:

| Workflow | Runs |
|---|---|
| CI | Lint and tests, on pull requests and on `main`. |
| Validate | Home Assistant's `hassfest` and the HACS checks, on pull requests, on `main` and daily. |
| Release | Publishes a GitHub release when a `v*` tag is pushed. |

To release, set `version` in `custom_components/horae/manifest.json`, merge, and
push a matching tag (`v0.1.0` for version `0.1.0`). The release workflow refuses
a tag that does not match. HACS offers users the latest release.

| Module | Does |
|---|---|
| `api.py` | The HTTP client. The only place that knows Horae's paths. |
| `selection.py` | Which entities are forwarded. |
| `events.py` | Turns states and system happenings into Horae events. |
| `forwarder.py` | Batching, buffering and retry in front of `POST /v1/events`. |
| `topology.py` | Entities and relations. |
| `system_events.py` | Home Assistant's own health. |
| `backfill.py` | Resumable history back-fill. |
| `coordinator.py` | Polling, the stream, and `horae_anomaly`. |
| `wording.py` | How a hypothesis is put into words. |

## Licence

[MIT](LICENSE).
