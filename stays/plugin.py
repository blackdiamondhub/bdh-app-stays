from bdh_sdk import PluginSpec, Setting
from bdh_sdk.plugins import BOOL, LIFECYCLE_ALWAYS, NETWORK_NONE

# No tiles or pages: the app tells the hub when guests (or the owners) are
# staying, which switches the homepage mode, and provides the lodge card.
spec = PluginSpec(
    id="stays",
    app="stays",
    stay="stays.homepage.current_stay",
    card="stays.card.lodge_card",
    settings=(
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