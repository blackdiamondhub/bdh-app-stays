from bdh_sdk import OWNER_ONLY, PluginSpec, Setting, Tile
from bdh_sdk.plugins import BOOL, CHOICE, INT, LIFECYCLE_ALWAYS, NETWORK_NONE, TIME

SHARES = (
    {"name": "availability", "type": "text/calendar", "title": "Lodge availability"},
)

# The app tells the hub when guests (or the owners) are staying, which
# switches the homepage mode, and provides the lodge card. Owners manage the
# stays on its page; a "Booked" calendar of the dates is shared with other apps.
spec = PluginSpec(
    id="stays",
    app="stays",
    urls="stays.urls",
    tiles=(
        Tile(
            title="Stays",
            url_name="stays",
            icon="stays/hub/icon.svg",
            section="more",
            subtitle="Guests & bookings",
            order=25,
            modes=OWNER_ONLY,
        ),
    ),
    stay="stays.homepage.current_stay",
    card="stays.card.lodge_card",
    shares=SHARES,
    settings=(
        Setting("stay_source", "Stay source", CHOICE, "ha_sensor",
                choices=(("ha_sensor", "Home Assistant (bdl_stays sensor)"),
                         ("app", "This app's stays")),
                help="Where the hub gets the stay in progress. Switch to this app once "
                     "bdl_stays is turned off."),
        Setting("arrival_time", "Usual arrival time", TIME, "16:00",
                help="Filled in for new stays."),
        Setting("checkout_time", "Usual checkout time", TIME, "11:00",
                help="Filled in for new stays."),
        Setting("horizon_days", "Availability calendar covers", INT, 90, minimum=7,
                maximum=730, unit="days",
                help="How far ahead the shared \"Booked\" calendar shows stays."),
        Setting("assistant_on_each_stay", "Turn the voice assistant on for each stay", BOOL, True,
                help="Guests can switch the screens' voice assistant off; it stays off until "
                     "someone turns it back on. On: it's turned back on when a new stay "
                     "starts, so the next guests find it working."),
    ),
    api_version=2,
    # The default entities (see homepage.py and card.py). An entity set on the
    # Settings page outside these globs reads as missing.
    permissions=(
        "ha.read:sensor.bdl_stay_*",
        "ha.read:sensor.bdl_modes_status",
        "ha.read:input_select.bdl_occupancy",
        "ha.read:sensor.hot_tub_current_temperature",
        "ha.read:sensor.main_floor_temperature",
        # Turns the voice assistant back on when a new stay starts (see assistant.py).
        "assistant.control",
    ),
    # Only talks to the hub's broker.
    network=NETWORK_NONE,
    # The hub asks for the stay on every homepage request with a 3 s deadline,
    # too short to wake a stopped container.
    lifecycle=LIFECYCLE_ALWAYS,
    memory_mb=96,
)