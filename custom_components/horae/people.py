"""Who decided: the Horae person a Home Assistant user is.

A token that fronts people (Horae's docs/access.md, People) approves nothing
by itself. Each call that needs Horae's approve role names the person who
clicked, and Horae records the decision as theirs, by way of this token. The
options map each Home Assistant user to a Horae person; a user with none
cannot decide from Home Assistant.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import ServiceValidationError

from .const import CONF_PEOPLE

NOT_MAPPED = (
    "Horae records who decides, and your Home Assistant user is not linked to a Horae "
    "person. Link it under the integration's options, People."
)


def person_of(entry: ConfigEntry, user_id: str | None) -> str | None:
    """The Horae person a Home Assistant user is, if the options say."""
    if user_id is None:
        return None
    return (entry.options.get(CONF_PEOPLE) or {}).get(user_id) or None


def request_user() -> str | None:
    """The Home Assistant user behind the HTTP request being answered, if any.
    A repair dialog is driven by such requests, and is not told who sent them."""
    from homeassistant.components.http.const import KEY_HASS_USER
    from homeassistant.helpers.http import current_request

    request = current_request.get()
    user = request.get(KEY_HASS_USER) if request is not None else None
    return user.id if user is not None else None


def approver(entry: ConfigEntry, user_id: str | None) -> str | None:
    """The person to name on an approving call made for this user: None for a
    token that does not front people, which approves as itself. Raises if the
    token fronts people and the user is not one."""
    data = entry.runtime_data.coordinator.data
    if not data.fronts:
        return None
    person = person_of(entry, user_id)
    if person is None:
        raise ServiceValidationError(NOT_MAPPED)
    return person
