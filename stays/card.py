"""The lodge card: who's here (or that nobody is), temperatures and problems.

The current and next stay come from the same place as the ``stay`` hook
(``homepage.source()``): this app's bookings, or the bdl_stays sensors in Home
Assistant. The bdl_modes executor's status, occupancy and a few temperatures
always come from Home Assistant, in a single request.
"""
import logging
from datetime import datetime, timedelta, timezone

from bdh_sdk import INFO, ON, WARN, Card, Reading
from bdh_sdk.ha import HAError, get_all_states
from bdh_sdk.location import tzinfo
from bdh_sdk.rpc import BrokerError, PermissionDenied
from bdh_sdk.settings import app_setting

from .homepage import NO_STAY, SOURCE_APP, UNKNOWN, _when, entity, source

log = logging.getLogger(__name__)

# The broker error codes that mean HA can't be reached right now.
OUTAGE_CODES = frozenset({"unavailable", "timeout"})

DEFAULTS = {
    "next_entity": "sensor.bdl_stay_next",
    "modes_entity": "sensor.bdl_modes_status",
    "occupancy_entity": "input_select.bdl_occupancy",
    "hot_tub_entity": "sensor.hot_tub_current_temperature",
    # The "Inside" reading: the main floor thermostat, not the floor sensors.
    "inside_entity": "sensor.main_floor_temperature",
    "card_url": "vacation_mode",
}


def _setting(key):
    return app_setting("stays", key, DEFAULTS[key])


def _value(states, entity_id):
    state = states.get(entity_id) or {}
    value = state.get("state")
    return value.strip() if isinstance(value, str) else ""


def _attrs(states, entity_id):
    return (states.get(entity_id) or {}).get("attributes") or {}


def _stay(states, entity_id):
    value = _value(states, entity_id)
    if value.lower() in UNKNOWN or value.lower() == NO_STAY:
        return None
    attrs = _attrs(states, entity_id)
    return {
        "guest": str(attrs.get("guest") or value),
        "owner": bool(attrs.get("owner")),
        "arrival": _when(attrs.get("arrival")),
        "checkout": _when(attrs.get("checkout")),
    }


def _booking(booking, tz):
    if booking is None:
        return None
    # Stored in UTC: shown in the lodge's time zone.
    return {
        "guest": booking.guest,
        "owner": booking.owner,
        "arrival": booking.arrival.astimezone(tz),
        "checkout": booking.checkout.astimezone(tz),
    }


def _now():
    return datetime.now(timezone.utc)


def _stays(states):
    """(current, next) lookups, from the same source as the ``stay`` hook.
    Each is a function, so the next stay is only looked up when it's shown."""
    if source() == SOURCE_APP:
        from . import store

        now, tz = _now(), tzinfo()
        return (lambda: _booking(store.current(now), tz),
                lambda: _booking(store.upcoming(now), tz))
    return (lambda: _stay(states, entity()),
            lambda: _stay(states, _setting("next_entity")))


def _celsius(state):
    try:
        value = float(state.get("state"))
    except (TypeError, ValueError):
        return None
    unit = (state.get("attributes") or {}).get("unit_of_measurement", "")
    return (value - 32) / 1.8 if unit.endswith("F") else value


def _when_text(when):
    # In the stay's own timezone: the hub's TIME_ZONE is UTC.
    if when is None:
        return ""
    today = _now().astimezone(when.tzinfo).date()
    if when.date() == today:
        day = "today"
    elif when.date() == today + timedelta(days=1):
        day = "tomorrow"
    else:
        day = f"{when:%a %b} {when.day}"
    hour = f"{when:%I}".lstrip("0")
    minutes = f":{when:%M}" if when.minute else ""
    return f"{day}, {hour}{minutes} {when:%p}"


def _readings(states):
    readings = []
    inside = _celsius(states.get(_setting("inside_entity")) or {})
    if inside is not None:
        readings.append(Reading("Inside", round(inside, 1), "C"))
    hot_tub = _celsius(states.get(_setting("hot_tub_entity")) or {})
    if hot_tub is not None:
        readings.append(Reading("Hot tub", round(hot_tub, 1), "C"))
    return tuple(readings)


def _header(states):
    """(title, detail, level) for the lodge's current state. ``states`` is
    empty when Home Assistant couldn't be read (app source only): no
    occupancy, so no preheat or vacation title."""
    current_stay, next_stay = _stays(states)
    current = current_stay()
    if current:
        leaving = _when_text(current["checkout"])
        if current["owner"]:
            return "Welcome back", f"Leaving {leaving}" if leaving else "", INFO
        return (f"Welcome, {current['guest']}",
                f"Checkout {leaving}" if leaving else "", INFO)

    upcoming = next_stay()
    occupancy = _value(states, _setting("occupancy_entity")).lower()
    if occupancy == "preheat":
        who = "your visit" if upcoming and upcoming["owner"] else \
            upcoming["guest"] if upcoming else "the next arrival"
        ready = _when_text(upcoming["arrival"]) if upcoming else ""
        return f"Preheating for {who}", f"Ready {ready}" if ready else "", ON

    if upcoming:
        who = "your visit" if upcoming["owner"] else upcoming["guest"]
        detail = f"Next: {who}, {_when_text(upcoming['arrival'])}"
    else:
        detail = "No upcoming stays"
    title = "Vacation mode" if occupancy == "away" else "Lodge empty"
    return title, detail, INFO


def _ha_down(exc):
    """Whether ``exc`` means HA (or the broker in front of it) is down or slow,
    as opposed to a refusal or a bug."""
    if isinstance(exc, PermissionDenied):
        return False
    if isinstance(exc, HAError):
        return True
    return isinstance(exc, BrokerError) and exc.code in OUTAGE_CODES


def _ha_states():
    """All HA states by entity id. With this app as the stay source the card
    doesn't need HA for who's staying, so an HA outage leaves out only the
    HA parts (readings, alerts, preheat/vacation); with the bdl_stays sensors
    it fails as before. Only an outage is caught: a refusal or a malformed
    answer still fails the card."""
    try:
        states = get_all_states()
    except (HAError, BrokerError) as exc:
        if source() != SOURCE_APP or not _ha_down(exc):
            raise
        log.warning("lodge card: Home Assistant unavailable (%s); showing the stays only",
                    type(exc).__name__)
        return {}
    return {s["entity_id"]: s for s in states}

def lodge_card():
    states = _ha_states()
    title, detail, level = _header(states)
    issues = _attrs(states, _setting("modes_entity")).get("issues") or []
    alerts = tuple(f"{issue}: didn't complete" for issue in issues)
    return Card(
        title=title,
        detail=detail,
        readings=_readings(states),
        alerts=alerts,
        url_name=_setting("card_url") or None,
        level=WARN if alerts else level,
    )
