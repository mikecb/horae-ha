"""Constants for the Horae integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "horae"
SOURCE = "home_assistant"
PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR, Platform.SWITCH]

CONF_URL = "url"
CONF_TOKEN = "token"

# Options
CONF_ENTITIES = "entities"
CONF_AREAS = "areas"
CONF_DOMAINS = "domains"
CONF_LABELS = "labels"
CONF_EXCLUDE_ENTITIES = "exclude_entities"
CONF_SYSTEM_EVENTS = "system_events"
CONF_BACKFILL_DAYS = "backfill_days"
CONF_BUFFER_SIZE = "buffer_size"

CONF_NOTIFY = "notify"
CONF_ACTIONS_ENABLED = "actions_enabled"
CONF_ACTION_ENTITIES = "action_entities"
# Which Horae person each Home Assistant user is: {user id: person name}.
CONF_PEOPLE = "people"

# A token that fronts people names the person who clicked in this header on
# every approving call (Horae's docs/access.md, People).
PERSON_HEADER = "X-Horae-Person"

# Which anomalies raise a notification, by Horae's importance. Each level
# includes those before it.
NOTIFY_LEVELS = ["none", "urgent", "relevant", "informational"]
DEFAULT_NOTIFY = "urgent"

DEFAULT_DOMAINS = ["climate", "sensor", "binary_sensor"]
DEFAULT_SYSTEM_EVENTS = True
DEFAULT_BACKFILL_DAYS = 0
DEFAULT_BUFFER_SIZE = 100_000
SERVICE_BACKFILL_DEFAULT_DAYS = 90

# Forwarding
FLUSH_INTERVAL = 5.0  # seconds between sends
FLUSH_SIZE = 500  # pending events that trigger a send at once
SEND_CHUNK = 1000  # events per request (Horae accepts 10,000)
BACKOFF_MIN = 5.0
BACKOFF_MAX = 300.0

# Topology
TOPOLOGY_DEBOUNCE = 30.0
TOPOLOGY_CHUNK = 5000

# Showing conclusions
POLL_INTERVAL = 60  # seconds
STREAM_RETRY_MIN = 5.0
STREAM_RETRY_MAX = 300.0
STREAM_RETRY_ABSENT = 3600.0  # the server has no stream endpoint yet

# Back-fill
BACKFILL_WINDOW_HOURS = 3
BACKFILL_STATISTICS_WINDOW_DAYS = 7
BACKFILL_CHUNK = 5000

# Renamed entities. A server too old to take them is asked again this often.
ALIAS_RETRY_ABSENT = 3600.0

# Registering as a connector. Horae counts one silent for fifteen minutes as gone.
REGISTER_INTERVAL = 300.0
REGISTER_RETRY = 30.0
REGISTER_RETRY_ABSENT = 3600.0  # the server is too old to take registrations

# Roles a token can hold. With Horae's simplest setup every token holds all.
ROLES = frozenset({"read", "ingest", "propose", "execute", "approve"})

# Carrying out actions
ACTION_POLL_INTERVAL = 30.0
# The only operation Horae asks for today, and the only domains it is mapped to.
ACTION_DOMAINS = ("switch", "fan", "light", "input_boolean")

EVENT_ANOMALY = "horae_anomaly"
EVENT_RECOMMENDATION = "horae_recommendation"
EVENT_ACTION = "horae_action"

SERVICE_BACKFILL = "backfill"
SERVICE_INVESTIGATE = "investigate"
SERVICE_REPORT_INTERVENTION = "report_intervention"
SERVICE_DECIDE = "decide_recommendation"
ATTR_ENTRY_ID = "config_entry_id"
ATTR_DAYS = "days"
ATTR_ANOMALY_ID = "anomaly_id"
ATTR_RECOMMENDATION_ID = "recommendation_id"
ATTR_HYPOTHESIS_ID = "hypothesis_id"
ATTR_DECISION = "decision"
ATTR_HELD = "held"
ATTR_SINCE = "since"
ATTR_UNTIL = "until"
ATTR_NOTE = "note"
