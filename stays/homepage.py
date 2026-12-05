"""The stay in progress, for the hub's ``stay`` hook.

``stay_source`` picks where it comes from: the bdl_stays AppDaemon app's HA
sensor (the default, until the switch to this app) or the stays entered on
the Stays page.
"""
import logging
from datetime import datetime

from bdh_sdk import Stay
from bdh_sdk.ha import get_all_states, get_entity_state
from bdh_sdk.settings import app_setting

from . import assistant

log = logging.getLogger(__name__)

SOURCE_HA = "ha_sensor"
SOURCE_APP = "app"
# Whether each source gives every stay a stable id (``Stay.id``): the same id
# for the same stay across edits, restarts and engine syncs, and a new id for
# the next stay. The hub follows admin stays (signs wall screens in and out,
# Settings -> Wall screens) only while the saved ``stay_source`` is a source
# with stable ids; it checks for the value "app" (wallscreens.core
# STAYS_SOURCE_WITH_IDS). This app's stays use the booking's UUID; the
# bdl_stays sensor has no id. A new source must be added here (tests check it).
STABLE_IDS = {SOURCE_APP: True, SOURCE_HA: False}
DEFAULT_ENTITY = "sensor.bdl_stay_current"
NO_STAY = "none"
# HA reports these when AppDaemon hasn't (re)published the sensor. Treat them
# as a failed lookup so the hub keeps the last known stay instead of
# dropping the welcome while guests are still there.
UNKNOWN = {"unknown", "unavailable", ""}


def source():
    value = app_setting("stays", "stay_source", SOURCE_HA)
    return SOURCE_APP if value == SOURCE_APP else SOURCE_HA


def entity():
    return app_setting("stays", "entity", DEFAULT_ENTITY)


def _when(value):
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else None


def current_stay():
    _check_availability()
    stay = _from_app() if source() == SOURCE_APP else _read()
    try:
        assistant.follow(stay)
    except Exception:  # never let it break the stay lookup
        log.exception("voice assistant stay check failed")
    return stay


def _check_availability():
    from . import availability

    try:
        availability.maybe_publish_async()
    except Exception:
        log.exception("availability check failed")


def _from_app():
    from . import store

    booking = store.current()
    if booking is None:
        return None
    return Stay(guest=booking.guest, arrival=booking.arrival, checkout=booking.checkout,
                admin=booking.owner, id=str(booking.id))


def _missing(entity_id):
    """True only when Home Assistant answered and doesn't have the entity
    (``get_entity_state`` returns None for that and for a failed call alike;
    ``get_all_states`` raises when the call fails)."""
    try:
        states = get_all_states()
    except Exception:  # noqa: BLE001 - HA or the broker failed: not "missing"
        return False
    if not isinstance(states, list):
        return False
    return not any(isinstance(s, dict) and s.get("entity_id") == entity_id for s in states)


def _read():
    entity_id = entity()
    state = get_entity_state(entity_id)
    if state is None and _missing(entity_id):
        # No such sensor (e.g. no bdl_stays AppDaemon app on this hub): no stay.
        return None
    if not isinstance(state, dict):
        raise RuntimeError(f"couldn't read {entity_id} from Home Assistant")
    value = state.get("state")
    value = value.strip() if isinstance(value, str) else ""
    if value.lower() in UNKNOWN:
        raise RuntimeError(f"{entity_id} is {value or 'empty'}")
    if value.lower() == NO_STAY:
        return None
    attrs = state.get("attributes") or {}
    # bdl_stays' sensor flags an admin stay with its "owner" attribute. It has
    # no stay id (STABLE_IDS), so the hub never follows these admin stays.
    return Stay(
        guest=str(attrs.get("guest") or value),
        arrival=_when(attrs.get("arrival")),
        checkout=_when(attrs.get("checkout")),
        admin=bool(attrs.get("owner")),
    )
