"""The "Lodge availability" calendar share.

One all-day "Booked" event per stay (owner visits too) from the arrival date
through the checkout date, marked free (TRANSP:TRANSPARENT) so calendars show
it without blocking the day. Nothing else about the stay is shared: no
names, notes or times, and the UID is a salted hash, not the stay's id.
Stays that have ended are dropped and only ``horizon_days`` ahead are
included. The feed is republished only when its content changes.
"""
import hashlib
import logging
import re
import secrets
import threading
import time as _time
from datetime import datetime, timedelta, timezone

from bdh_sdk import shares
from bdh_sdk.location import tzinfo
from bdh_sdk.settings import app_setting
from bdh_sdk.storage import app_state

log = logging.getLogger(__name__)

SHARE = "availability"
SUMMARY = "Booked"
PRODID = "-//BlackDiamondLodge//stays//EN"
CALNAME = "Lodge availability"
UID_DOMAIN = "stays.bdh"
DEFAULT_HORIZON = 90
MAX_HORIZON = 730
HASH_KEY = "availability_hash"
SALT_KEY = "availability_salt"
# How often a stay lookup may check whether the feed changed (stays ending,
# the horizon moving on); edits on the Stays page publish right away.
CHECK_EVERY = 15 * 60

_lock = threading.Lock()
_last_check = None


def horizon_days():
    try:
        days = int(app_setting("stays", "horizon_days", DEFAULT_HORIZON))
    except (TypeError, ValueError):
        days = DEFAULT_HORIZON
    return max(1, min(days, MAX_HORIZON))


def _salt():
    state = app_state("stays")
    salt = state.get(SALT_KEY)
    if not salt:
        salt = secrets.token_hex(16)
        state.set(SALT_KEY, salt)
    return salt


def uid(stay_id, salt):
    return hashlib.sha256(f"{salt}|{stay_id}".encode()).hexdigest()[:32] + "@" + UID_DOMAIN


def _date(d):
    return d.strftime("%Y%m%d")


def build(bookings, *, now, tz, salt, horizon):
    """The calendar as bytes, for ``bookings`` (objects with id/arrival/checkout)."""
    today = now.astimezone(tz).date()
    last = today + timedelta(days=horizon)
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", f"X-WR-CALNAME:{CALNAME}"]
    for b in sorted(bookings, key=lambda b: b.arrival):
        start = b.arrival.astimezone(tz).date()
        end = b.checkout.astimezone(tz).date()
        if end < today or start > last:
            continue
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid(b.id, salt)}",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{_date(start)}",
            f"DTEND;VALUE=DATE:{_date(end + timedelta(days=1))}",
            f"SUMMARY:{SUMMARY}",
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def feed(now=None):
    from .models import Booking

    now = now or datetime.now(timezone.utc)
    recent = Booking.objects.filter(checkout__gte=now - timedelta(days=2))
    return build(list(recent), now=now, tz=tzinfo(), salt=_salt(), horizon=horizon_days())


def digest(ics_bytes):
    """Hash of the feed ignoring DTSTAMP, so an unchanged feed isn't republished."""
    return hashlib.sha256(re.sub(rb"\r\nDTSTAMP:[^\r]*", b"", ics_bytes)).hexdigest()


def publish(now=None, force=False):
    """Publishes the feed if it changed. True if it did."""
    data = feed(now)
    new = digest(data)
    state = app_state("stays")
    if not force and state.get(HASH_KEY) == new:
        return False
    shares.publish(SHARE, data)
    state.set(HASH_KEY, new)
    log.info("availability calendar published (%d stays)", data.count(b"BEGIN:VEVENT"))
    return True


def _run(force):
    with _lock:  # one at a time; an edit made mid-publish is published next
        try:
            publish(force=force)
        except Exception:  # the broker being unreachable; the next check retries
            log.exception("couldn't publish the availability calendar")


def publish_async(force=False):
    global _last_check
    _last_check = _time.monotonic()
    threading.Thread(target=_run, args=(force,), name="stays-availability", daemon=True).start()


def maybe_publish_async():
    """Called with every stay lookup; checks the feed at most every CHECK_EVERY."""
    if _last_check is not None and _time.monotonic() - _last_check < CHECK_EVERY:
        return
    publish_async()
