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
- a bearer token for this Home Assistant.

Both are checked against `GET /v1/whoami`, which also says what the token may do.
If the token is later refused, Home Assistant asks for a new one. The URL can be
changed with **Reconfigure**.

A token in `HORAE_TOKENS` may do everything. A token from Horae's access file
holds only the roles it lists, and the integration offers only what those roles
allow:

| Role | Needed for |
|---|---|
| `read`, `ingest` | Anything at all: showing conclusions and sending data. Setup refuses a token without them. |
| `propose` | Asking for an investigation, proposing causes and reporting test stretches. |
| `execute` | Carrying out actions. |
| `approve` | Deciding on recommendations, approving and stopping plans, the stop switch. |

Give Home Assistant a token of its own, so Horae's audit log shows what it did.
On the Horae machine, make one and paste the entry it prints into the access file:

```sh
horae token --name home-assistant --roles read,ingest,propose,execute,approve --fronts
```

### Who decides

With `--fronts` the token approves nothing by itself: each decision (accepting,
rejecting or approving a recommendation, cancelling a plan, the stop switch) names
the Horae person who clicked, and Horae's audit log records it as, say,
`person:mike via home-assistant`. Declare each person in Horae's access file, then
link each Home Assistant user to theirs under **Configure → People**; a name Horae
does not know is refused there. A user with no person linked is not offered those
decisions, and the `horae.decide_recommendation` action refuses a call made by no
one in particular, such as an automation's.

A token without `--fronts` still decides as itself, and the names are not sent.

Needs Home Assistant 2026.2 or later. CI tests against 2026.2 and the current release.

## What is sent

Choose what to forward under **Configure → What to send to Horae**. An entity is forwarded if it matches
any of the chosen domains, areas, labels or entities, unless it is excluded. Until
you choose, the `climate`, `sensor` and `binary_sensor` domains are forwarded.
Horae's own entities are never sent back to it.

| Data | Endpoint | Notes |
|---|---|---|
| State changes | `POST /v1/events` | Numeric sensor states as `value` with their unit; everything else as `state`. `unavailable` and `unknown` are sent too, since Horae uses gaps as evidence. A change that alters neither the state nor a forwarded attribute is not sent. |
| Entities and topology | `POST /v1/entities`, `POST /v1/relations` | Each entity with its kind (below), area, integration, device and, where known, MAC and IP address; plus the devices, areas and integrations it refers to. Sent at startup and whenever a registry changes. A relation that stops holding is withdrawn. |
| Registration | `POST /v1/connectors` | What this integration does, and the entities Horae may ask it to set: exactly your allow-list. Sent at startup, every five minutes, and when the options change. |
| System events | `POST /v1/events` | Starts and stops, version changes (core, OS, add-ons, anything with an `update` entity), config entry failures, retries and reloads, and warnings and errors from the log. Can be turned off. |
| History | `POST /v1/backfill`, `POST /v1/summaries` | See below. |
| Renames | `POST /v1/aliases` | When a forwarded entity's id is changed, so its history in Horae moves to the new id. Kept until Horae has it, across outages and restarts, in order. |

Each entity is declared with a kind from Horae's connector contract, because the
kind decides which levers apply to it:

| Home Assistant | Kind |
|---|---|
| `switch`, `fan`, `light`, `input_boolean` | `switch` |
| `cover`; `binary_sensor` of class door, window, opening or garage door | `opening` |
| `binary_sensor` of class motion, occupancy or presence | `motion` |
| `binary_sensor` of class tamper; of class moisture | `tamper`; `leak` |
| `lock`, `siren`, `camera`; a camera's own detection sensors | `lock`, `siren`, `camera`; `camera` |
| `event` of class doorbell | `doorbell` |
| `device_tracker` from a network integration | `host` |
| `climate` | `thermostat` |
| `sensor`, `weather`, any other `binary_sensor` | `sensor` |

Anything else is declared with its domain as its kind, which Horae stores but
matches no lever to.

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
oldest first. Periods the recorder still has states for are sent as full-resolution
states (`"resolution": "state"`). Before that, history comes from the hourly
long-term statistics, which the recorder keeps indefinitely by default:

- a measurement's hourly mean, minimum and maximum go to `POST /v1/summaries`,
  which Horae keeps for years in its hourly and daily summaries;
- a meter's hourly reading goes as an event (`"resolution": "statistics"`).

So a back-fill can reach back years: set `days` as far as you want history, up to
3650. Horae skips summaries older than it keeps hourly ones (five years by
default) and hours it already has events for. A Horae from before summaries were
added is sent the means as events instead.

```yaml
action: horae.backfill
data:
  days: 90
```

Progress is saved after every window, so a back-fill carries on where it stopped
after a restart, and waits out a Horae outage. **Back-fill progress** shows how far
it has got. Setting *History to back-fill* in the options runs one automatically,
once, after setup.

## Using it in Home Assistant

Horae's conclusions turn up in four places, each chosen for what you do there.

| Where | What | What you do there |
|---|---|---|
| **Settings → Repairs** | Each recommendation Horae makes. | Decide: accept, reject, approve, report, mark done. |
| **Notifications** | Anomalies that matter. | Notice. |
| **The Horae device** | Sensors for objectives, anomalies and explanations; the stop switch. | Watch, and put on dashboards. |
| **Events and actions** | `horae_anomaly`, `horae_recommendation`, `horae_action`. | Automate. |

Horae is polled once a minute, and the integration also listens to Horae's event
stream (`GET /v1/stream`), so a change normally shows within a second or two.

### Recommendations (Repairs)

A recommendation is Horae suggesting that a person do something: run a test, apply
a remedy, follow a schedule, or look for more candidate causes. Each one appears as a repair. Opening
it shows the reason, what to do, the effort and risk, and what it is expected to do
to each objective, in that objective's own units. Those effects are listed, never
added together: seconds outside a comfort band and kilowatt-hours are not the same
thing. An effect counted in seconds is shown as a duration, such as *+1.5 hours
outside its bounds*.

A repair is shown only while the anomaly it is about is open. Horae keeps testing
an anomaly's causes after it ends, so it may keep the recommendation open; it still
counts on the recommendations sensor, but no longer asks you for anything. One you
have accepted or approved stays until it is finished, and one that is not about an
anomaly, such as a schedule, is always shown.

When Horae runs a learned decision model, the repair also shows that model's view:
the chance it gives this recommendation of being the one to take next. Unless Horae
has let the model rank recommendations, that is advice beside Horae's own order,
and the dialog says so.

From there you can:

- **Accept**: you will do it yourself. The repair stays open as "Accepted, to be
  done". For a test, open it again to **report each stretch** in which you held the
  condition on or off; when you have finished, **mark it as done**.
- **Reject**: Horae will not suggest it again for that hypothesis.
- **Approve**: let Home Assistant carry it out (see [Actions](#actions-optional)).
  Offered only when that is turned on and every entity it sets is on your list.
- **Decide later**: closes the dialog and changes nothing.
- **Propose a cause**: where Horae asks you to look for other causes. You can offer:
  - **the time of year, the day or daylight**: months, days of the week, days
    longer or shorter than so many hours, or the sun up or down. This covers causes
    outside the house, such as the birds singing more in spring. Day length and the
    sun are offered once Horae knows where the site is (`HORAE_LATITUDE`,
    `HORAE_LONGITUDE`).
  - **something in Home Assistant**: an entity in a state.
  - **a reading**: any series Horae receives, above or below a level.
  - **an idea in words**: Horae keeps your words with the question. If it has a
    language model, Horae writes them down as hypotheses in your name.

  Horae tests each cause against history like any other. A season is judged only
  after it has come round enough times. Until then Horae shows how strongly it goes
  with the effect but does not call it supported, because one spring looks like any
  slow change that happened over the same weeks. Needs the `propose` role, and a
  Horae recent enough to have calendar conditions and suggestions.

A **schedule** is a timed plan for one or more devices, such as when to run the
heating over the next twelve hours. Its repair lists each change with its local
time, and what Horae's model predicts for each target with the schedule against
leaving things alone. Horae plans it again every step, so approving names the
plan you were shown; if it has changed in the meantime, the dialog shows the new
one and asks again.

Deliberate tests are how Horae gets from "associated with" to "causes", so report
only stretches you chose to run as a test, at times picked without regard to the
effect. The integration never reports ordinary state changes as tests.

### Notifications

Horae rates every anomaly by the objectives it touches: `urgent` if one of them is
at risk or breached, `relevant` if they are fine, `informational` if it touches
none. By default only urgent anomalies raise a notification, which is dismissed
when the anomaly closes. Under **Configure → Notifications** you can widen that to
relevant or all anomalies, or turn it off. With no objectives declared in Horae,
every anomaly is informational and nothing notifies by default.

### The Horae device

| Entity | Shows |
|---|---|
| **Objective: _name_**, one per objective | `ok`, `at_risk`, `breached` or `unknown`, with Horae's figures as attributes: for a service-level objective `error_budget_left`, for a budget `spent_of_cap` and `projected`. |
| **Open anomalies** | How many, with counts by importance and the anomalies themselves as attributes. |
| **Open recommendations** | How many await a decision. Each carries the decision model's view as `decider`, when Horae gives one. For a schedule, the attributes carry its start, steps, `predicted` band and `if_left` values, one per step, for a chart card. |
| One sensor per open rival set | The leading hypothesis, with `probability`, `status`, `established`, `relationship`, `summary`, `rivals`, `latest_evidence` and `notes`. Removed when the set closes. |
| **Allow actions** (switch) | The stop control; only present when actions are turned on. |
| **Reachable**, **Buffered events**, **Dropped events**, **Back-fill progress** | Diagnostics. Reachable carries the server's version and the status of its LLM, forecast server and actions. |

Objectives are declared through Horae's API; the integration only shows them.

#### Reading a hypothesis

The integration keeps Horae's distinction between *associated with* and *causes*:

- `relationship` is `associated with` when the hypothesis has only been tested
  against history (`basis: observational`), and `causes` only when Horae has shown
  it by a deliberate test.
- `established` is true only when the hypothesis's `status` is `supported`.
- `summary` puts both into one sentence, for example
  *Not established: "Patio door open" may be associated with "Living room colder
  than forecast" (probability 62%).*

The leading hypothesis can be "coincidence" or "a cause nobody has proposed";
those are real rivals in every set and are shown as such.

`notes` holds remarks from the proposer that could not be made into a testable
hypothesis. Nothing in it has been tested.

### Actions (optional)

Off unless you turn it on. Horae never calls Home Assistant: it publishes requests,
and the integration decides whether to carry each one out. Three things must all
be true before anything is switched:

1. The Horae server runs with `HORAE_ACTIONS=approve`.
2. **Configure → Carrying out actions** is on, the entity is on the list of
   entities Horae may set, and the token has the `execute` role. Nothing is on
   that list by default. The integration registers the list with Horae, which
   marks a recommendation as something Home Assistant can carry out, and lets it
   claim an action, only for an entity on it.
3. You approved that plan in its repair. The dialog shows the whole plan first and
   sends nothing to Horae until you confirm; it then lists every action with its
   time. There is deliberately no action that approves a plan, so an automation
   cannot do it for you.

The integration then checks Horae every 30 seconds, and at once when the stream
says an action is due. The only thing it will do is turn a `switch`, `fan`, `light`
or `input_boolean` on or off. An action for an entity it has not registered is
left for another client. Any other request it is handed, or one the list no longer
allows, is refused and reported to Horae, which ends the plan and puts back
anything it had changed. Each action carried out, refused or failed fires `horae_action`.
A result that cannot reach Horae is kept, on disk, and sent when Horae is back,
even after a restart; the action is not carried out twice.

To stop:

- **One plan**: open its repair ("Home Assistant is carrying out…") and choose
  *Stop this plan*.
- **Everything**: turn off **Allow actions**. Horae abandons every plan, asks for
  changed devices to be put back, and accepts no new approvals until you turn it
  on again.

### Events and actions for automations

| Event | Fires when | `action` |
|---|---|---|
| `horae_anomaly` | An anomaly opens or closes. Carries its fields, including `importance`. | `opened`, `closed` |
| `horae_recommendation` | A recommendation is made, changes status, or goes. | `opened`, a status such as `accepted`, or `closed` |
| `horae_action` | The integration carried out, refused or failed an action. | (see `outcome`) |

```yaml
triggers:
  - trigger: event
    event_type: horae_anomaly
    event_data:
      action: opened
      importance: urgent
actions:
  - action: notify.mobile_app_phone
    data:
      message: "Horae: {{ trigger.event.data.series }} is {{ trigger.event.data.direction }}"
```

| Action | Does |
|---|---|
| `horae.investigate` | Asks Horae to propose and test hypotheses for an anomaly again. |
| `horae.decide_recommendation` | Accepts or rejects a recommendation, or marks it done. |
| `horae.report_intervention` | Reports a stretch of a deliberate test. |
| `horae.backfill` | Sends recorder history (see above). |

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
| `topology.py` | Entities, their kinds, and relations. |
| `connector.py` | Registering with Horae, and the heartbeat. |
| `system_events.py` | Home Assistant's own health. |
| `backfill.py` | Resumable history back-fill. |
| `coordinator.py` | Polling, the stream, events and notifications. |
| `repairs.py` | Recommendations as repairs, and their dialog. |
| `actions.py` | Carrying out approved actions against the allow-list. |
| `people.py` | Which Horae person a Home Assistant user is, for each decision. |
| `wording.py` | How a hypothesis is put into words. |

## Licence

[MIT](LICENSE).
