from bdh_sdk import ADMIN_ONLY, PluginSpec, Setting, Tile
from bdh_sdk.plugins import BOOL, CHOICE, INT, LIFECYCLE_ALWAYS, NETWORK_LAN, SECRET, TIME

SHARES = (
    {"name": "availability", "type": "text/calendar", "title": "Lodge availability"},
)

# The app tells the hub when guests are staying, or an admin stay (the hub can
# sign the wall screens in as admin for it; see homepage.STABLE_IDS), and
# provides the lodge card. Admins manage the stays on its page; a "Booked" calendar of the dates is shared with other apps.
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
            modes=ADMIN_ONLY,
        ),
    ),
    stay="stays.homepage.current_stay",
    card="stays.card.lodge_card",
    # Admins list, add and cancel stays through the hub's assistant (admin-only tools).
    tools="stays.assistant_tools.tools",
    run_tool="stays.assistant_tools.run_tool",
    shares=SHARES,
    settings=(
        Setting("stay_source", "Stay source", CHOICE, "ha_sensor",
                choices=(("ha_sensor", "Home Assistant (bdl_stays sensor)"),
                         ("app", "This app's stays")),
                help="Where the hub gets the stay in progress. Only this app's stays let the "
                     "wall screens follow admin stays (Settings → Wall screens)."),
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
        Setting("pin_provider", "Door PINs", CHOICE, "none",
                choices=(("none", "Off"), ("unifi_access", "UniFi Access")),
                help="Off: stays get no door PIN. UniFi Access: each guest stay gets a PIN "
                     "through an Access visitor that works from shortly before arrival to "
                     "shortly after checkout (admin stays get none)."),
        Setting("access_host", "UniFi Access console", default="https://192.168.10.1:12445",
                help="The Access developer API, https://<console>:12445 (self-signed "
                     "certificate)."),
        Setting("access_token", "UniFi Access API token", type=SECRET,
                help="Access > Settings > General > Advanced > API Token, with the "
                     "view:space and edit:visitor permissions."),
        Setting("door_names", "Doors", default="Front Door, Ski Room",
                help="The Access doors a guest PIN opens, comma-separated, as named in Access."),
        Setting("pin_length", "PIN length", INT, 4, minimum=4, maximum=8, unit="digits",
                help="For generated PINs."),
        Setting("pin_blocklist", "PINs never handed out", type=SECRET,
                help="Comma-separated, e.g. the household's and staff codes."),
        Setting("early_access_hours", "PIN works before arrival", INT, 2, minimum=0,
                maximum=24, unit="hours"),
        Setting("late_access_hours", "PIN works after checkout", INT, 1, minimum=0,
                maximum=24, unit="hours"),
        Setting("create_days_before", "Create the Access visitor", INT, 14, minimum=1,
                maximum=60, unit="days before arrival"),
        Setting("modes_provider", "Heat", CHOICE, "none",
                choices=(("none", "Off"), ("bdl_modes", "bdl_modes")),
                help="bdl_modes: preheat the lodge before each arrival and set vacation "
                     "mode after checkout (unless the next stay arrives within a day)."),
        Setting("modes_url", "bdl_modes URL",
                help="The bdl_modes AppDaemon endpoint, e.g. http://192.168.10.217:5050/api/"
                     "appdaemon/bdl_modes."),
        Setting("modes_api_key", "bdl_modes API key", type=SECRET),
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
        # Admin-only alerts when a door PIN or heat request fails (see worker.py),
        # also sent to the admin's phone.
        "alerts",
        "notify.phone",
    ),
    # The UniFi Access console and the bdl_modes AppDaemon endpoint are on the
    # lodge LAN (nothing is reached while both providers are off).
    network=NETWORK_LAN,
    # The hub asks for the stay on every homepage request with a 3 s deadline,
    # too short to wake a stopped container.
    lifecycle=LIFECYCLE_ALWAYS,
    memory_mb=96,
)