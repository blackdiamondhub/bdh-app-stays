"""The Stays page: owners add, edit and cancel stays."""
import uuid
from datetime import date, datetime, time, timedelta, timezone
from functools import wraps

from bdh_sdk import is_admin
from bdh_sdk.location import tzinfo
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse

from . import availability, engine, homepage, store, worker
from .models import Booking

NOTES = {
    "added": "Stay added.",
    "saved": "Stay saved.",
    "removed": "Stay cancelled.",
    "pin": "Door PIN changed.",
}
ACCESS_STATUS = {
    "scheduled": "Access visitor not created yet",
    "active": "Set in UniFi Access",
    "expired": "Expired",
    "removed": "Removed from UniFi Access",
    "error": "UniFi Access problem",
    "owner": "Owner visit: no PIN",
    "": "Not in UniFi Access yet",
}
PAST_DAYS = 30


def admin_required(view):
    """Non-admins, including signed-out visitors, get 403 (the container has no login page)."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not is_admin(request):
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return wrapper


def _parse(post, prefix):
    try:
        day = date.fromisoformat(post.get(f"{prefix}_date", ""))
    except ValueError:
        raise store.Invalid(f"Pick the {prefix} date.") from None
    try:
        at = time.fromisoformat(post.get(f"{prefix}_time", ""))
    except ValueError:
        raise store.Invalid(f"Pick the {prefix} time.") from None
    return store.lodge_time(day, at)


def _row(b, now, tz, pins_on=False):
    arrival, checkout = b.arrival.astimezone(tz), b.checkout.astimezone(tz)
    if b.checkout <= now:
        when = "past"
    elif b.arrival <= now:
        when = "now"
    else:
        when = "next"
    return {
        "id": str(b.id), "guest": b.guest, "owner": b.owner, "notes": b.notes, "when": when,
        "arrival_date": arrival.date().isoformat(), "arrival_time": arrival.strftime("%H:%M"),
        "checkout_date": checkout.date().isoformat(), "checkout_time": checkout.strftime("%H:%M"),
        "arrival_label": f"{arrival:%a %b} {arrival.day}, {arrival:%H:%M}",
        "checkout_label": f"{checkout:%a %b} {checkout.day}, {checkout:%H:%M}",
        "nights": (checkout.date() - arrival.date()).days,
        # Admins only (this page): the PIN is shown masked with a reveal.
        "door": pins_on and not b.owner,
        "pin": b.pin, "pin_source": b.pin_source,
        "access_status": ACCESS_STATUS.get(b.access_status, b.access_status),
        "last_error": b.last_error,
    }


def _pin_action(action, booking, post):
    if worker.pin_provider() == "none":
        raise engine.Invalid("Door PINs are off (see the app's settings).")
    eng = worker.make_engine()
    if action == "regenerate_pin":
        eng.regenerate_pin(booking.id)
    else:
        eng.set_pin(booking.id, post.get("pin", ""))
    worker.poke()


@admin_required
def stays_page(request):
    error, open_id, posted = "", "", None
    if request.method == "POST":
        action = request.POST.get("action", "")
        stay_id = request.POST.get("id", "")
        booking = None
        if stay_id:
            booking = Booking.objects.filter(id=_uuid(stay_id)).first()
            if booking is None:
                raise Http404
        if action == "delete" and booking:
            store.cancel(booking)
            availability.publish_async()
            return redirect(reverse("stays") + "?ok=removed")
        if action in ("regenerate_pin", "set_pin") and booking:
            try:
                _pin_action(action, booking, request.POST)
            except engine.Invalid as exc:
                error, open_id = str(exc), stay_id
            else:
                return redirect(reverse("stays") + "?ok=pin")
        elif action == "save":
            try:
                saved = store.save(
                    request.POST.get("guest", ""),
                    _parse(request.POST, "arrival"), _parse(request.POST, "checkout"),
                    owner=request.POST.get("owner") == "on",
                    notes=request.POST.get("notes", ""), booking=booking)
            except store.Invalid as exc:
                error, open_id, posted = str(exc), stay_id or "new", request.POST
            else:
                availability.publish_async()
                return redirect(reverse("stays") + ("?ok=saved" if booking else "?ok=added"))
        elif not error:
            return redirect("stays")

    now, tz = datetime.now(timezone.utc), tzinfo()
    pins_on = worker.pin_provider() != "none"
    rows = [_row(b, now, tz, pins_on) for b in Booking.objects.filter(
        checkout__gte=now - timedelta(days=PAST_DAYS)).order_by("arrival")]
    if posted is not None and open_id != "new":
        for row in rows:
            if row["id"] == open_id:
                row.update({k: posted.get(k, row[k]) for k in (
                    "guest", "notes", "arrival_date", "arrival_time", "checkout_date", "checkout_time")})
                row["owner"] = posted.get("owner") == "on"
    new = {
        "guest": "", "notes": "", "owner": False, "arrival_date": "", "checkout_date": "",
        "arrival_time": store.default_time("arrival_time").strftime("%H:%M"),
        "checkout_time": store.default_time("checkout_time").strftime("%H:%M"),
    }
    if posted is not None and open_id == "new":
        new.update({k: posted.get(k, new[k]) for k in (
            "guest", "notes", "arrival_date", "arrival_time", "checkout_date", "checkout_time")})
        new["owner"] = posted.get("owner") == "on"
    return render(request, "stays/stays.html", {
        "upcoming": [r for r in rows if r["when"] != "past"],
        "past": [r for r in rows if r["when"] == "past"][::-1],
        "new": new, "error": error, "open_id": open_id,
        "ok": NOTES.get(request.GET.get("ok", "")),
        "from_ha": homepage.source() == homepage.SOURCE_HA,
        "past_days": PAST_DAYS,
        "pins_on": pins_on,
    }, status=400 if error else 200)


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise Http404 from None
