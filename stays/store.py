"""The stays entered on the Stays page: lookups and the rules a stay must meet.

Stays never overlap; back-to-back is fine (one checks out at 11:00, the next
arrives at 16:00 the same day, or even at 11:00).
"""
from datetime import datetime, time, timedelta, timezone

from bdh_sdk.location import tzinfo
from bdh_sdk.settings import app_setting
from django.db import transaction

from .models import Booking

MAX_GUEST = 100
MAX_NOTES = 2000
MAX_NIGHTS = 120
DEFAULT_ARRIVAL = "16:00"
DEFAULT_CHECKOUT = "11:00"


class Invalid(ValueError):
    """A stay that can't be saved; the message is shown on the page."""


def _now():
    return datetime.now(timezone.utc)


def default_time(key):
    fallback = DEFAULT_ARRIVAL if key == "arrival_time" else DEFAULT_CHECKOUT
    value = app_setting("stays", key, fallback)
    try:
        return time.fromisoformat(str(value))
    except ValueError:
        return time.fromisoformat(fallback)


def lodge_time(day, at):
    """The UTC instant of ``day`` at ``at`` in the lodge's time zone."""
    return datetime.combine(day, at, tzinfo=tzinfo()).astimezone(timezone.utc)


def short_date(when):
    local = when.astimezone(tzinfo())
    return f"{local:%b} {local.day}"


def current(now=None):
    now = now or _now()
    return Booking.objects.filter(arrival__lte=now, checkout__gt=now).order_by("arrival").first()


def upcoming(now=None):
    """The next stay to arrive after ``now`` (not the one in progress)."""
    now = now or _now()
    return Booking.objects.filter(arrival__gt=now).order_by("arrival").first()


def overlapping(arrival, checkout, exclude=None):
    found = Booking.objects.filter(arrival__lt=checkout, checkout__gt=arrival)
    return found.exclude(id=exclude) if exclude else found


def clean_guest(guest):
    guest = " ".join(str(guest or "").split())
    if not guest:
        raise Invalid("Enter who's staying.")
    if len(guest) > MAX_GUEST:
        raise Invalid(f"Keep the name under {MAX_GUEST} characters.")
    return guest


def check_times(arrival, checkout):
    if arrival.tzinfo is None or checkout.tzinfo is None:
        raise ValueError("stay times must be timezone-aware")
    if checkout <= arrival:
        raise Invalid("Checkout must be after arrival.")
    if checkout - arrival > timedelta(days=MAX_NIGHTS):
        raise Invalid(f"A stay can be at most {MAX_NIGHTS} nights.")


def save(guest, arrival, checkout, *, owner=False, notes="", booking=None):
    """Creates (or updates ``booking``) after checking the stay; raises Invalid."""
    guest = clean_guest(guest)
    notes = str(notes or "").strip()
    if len(notes) > MAX_NOTES:
        raise Invalid(f"Keep the notes under {MAX_NOTES} characters.")
    check_times(arrival, checkout)
    with transaction.atomic():
        clash = overlapping(arrival, checkout, exclude=booking.id if booking else None).first()
        if clash:
            raise Invalid(
                f"Overlaps {clash.guest} ({short_date(clash.arrival)} – {short_date(clash.checkout)}).")
        new = booking is None
        booking = booking or Booking()
        booking.guest, booking.arrival, booking.checkout = guest, arrival, checkout
        booking.owner, booking.notes = bool(owner), notes
        # Only the fields edited here: the engine writes the others meanwhile.
        booking.save(update_fields=None if new else
                     ["guest", "arrival", "checkout", "owner", "notes", "updated"])
    _poke()
    return booking


def cancel(booking):
    """Cancels a stay. While a provider is on, the stay is hidden at once
    (``cancelled``) and deleted by the engine once its visitor and preheat are
    undone; otherwise it goes now."""
    from . import engine, worker

    # Held only around database writes (never across a tick's network calls).
    with engine.LOCK, transaction.atomic():
        fresh = Booking.objects.filter(id=booking.id).first()
        if fresh is None:
            return
        if worker.needs_cleanup(fresh):
            Booking.all_objects.filter(id=fresh.id).update(cancelled=_now())
        else:
            fresh.delete()
    _poke()


def _poke():
    from . import worker

    worker.poke()
