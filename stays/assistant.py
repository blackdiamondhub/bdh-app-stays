"""Turns the voice assistant back on when a new stay starts.

Guests can switch the wall screens' voice assistant off (the hub's switch;
it stays off until someone turns it back on). So the next guests find it on,
the first time the app sees a new stay it calls ``assistant.set`` once
(setting ``assistant_on_each_stay``, on by default). Only an opaque stay key
is remembered (app state), never a guest's name.
"""
import logging
import threading

from bdh_sdk import stays
from bdh_sdk.settings import app_setting, as_bool
from bdh_sdk.storage import app_state

log = logging.getLogger(__name__)

STATE_KEY = "assistant_stay"
REASON = "new stay"

_lock = threading.Lock()
_seen = None  # the stay key last handled in this process


def enabled():
    return app_setting("stays", "assistant_on_each_stay", True, cast=as_bool)


def stay_key(stay):
    return stays.key(stay.guest, stay.arrival) if stay else ""


def follow(stay):
    """Called with every stay lookup; does the work in the background once per new stay."""
    global _seen
    key = stay_key(stay)
    with _lock:
        if key == _seen:
            return
        _seen = key
    threading.Thread(target=_changed, args=(key,), name="stays-assistant", daemon=True).start()


def _changed(key):
    try:
        handle(key)
    except Exception:
        log.exception("couldn't turn the voice assistant on for the new stay")


def handle(key):
    """Records ``key``; turns the assistant on if it's a new stay. True if it did."""
    from bdh_sdk import assistant

    state = app_state("stays")
    last = state.get(STATE_KEY)
    if key == last:
        return False
    if last is not None and key and enabled():
        # Before recording the stay: if this fails, the next start tries again.
        assistant.set_enabled(True, REASON)
        log.info("new stay: voice assistant switch set on")
        state.set(STATE_KEY, key)
        return True
    state.set(STATE_KEY, key)  # first run (just remember), between stays, or turned off
    return False
