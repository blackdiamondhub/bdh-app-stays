"""Assistant tools: admins list, add and cancel stays by voice or chat.

Admin-only (the ``Tool`` default): a voice session is admin only on a screen
an admin is signed in on, so guests never see who's booked. Adding and cancelling ask first (``confirm``). Door PINs are secrets
and are never in an answer; say "the Stays page" for those.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone

from bdh_sdk.location import tzinfo
from bdh_sdk.tools import Tool, ToolError

from . import availability, store, worker
from .models import Booking

LIST_STAYS = "list_stays"
ADD_STAY = "add_stay"
CANCEL_STAY = "cancel_stay"
MAX_LISTED = 20
# The model-facing name for Booking.owner. add_stay still accepts the old
# "owner" key, so callers from before the rename keep working.
ADMIN_KEY = "admin_stay"
LEGACY_ADMIN_KEY = "owner"


def _now():
    return datetime.now(timezone.utc)


def _params(props, required=()):
    return {"type": "object", "properties": props, "required": list(required)}


def _date(what):
    return {"type": "string", "minLength": 10, "maxLength": 10,
            "description": f"The {what} date, YYYY-MM-DD, in the lodge's time zone. Work out relative "
                           "dates (\"next Friday\") from today's date; list_stays gives it."}


def _clock(what, key):
    return {"type": "string", "minLength": 4, "maxLength": 5,
            "description": f"The {what} time, 24-hour HH:MM. Leave it out for the usual "
                           f"{store.default_time(key):%H:%M}."}


def tools(mode=None):
    return [
        Tool(LIST_STAYS, "List stays",
             "The lodge's stay in progress and the upcoming stays (guests, or admin stays by the household or staff): who, arrival and "
             "checkout, nights, notes, and each stay's id for cancel_stay. Also today's date at the lodge.",
             params=_params({}), readonly=True),
        Tool(ADD_STAY, "Add a stay",
             "Book a stay at the lodge, like the Stays page. Stays can't overlap (back-to-back is fine). "
             "Guest stays get a door PIN and the lodge is heated before arrival automatically when those "
             "are set up; admin stays get no PIN.",
             params=_params({
                 "guest": {"type": "string", "minLength": 1, "maxLength": store.MAX_GUEST,
                           "description": "Who's staying, e.g. The Smiths."},
                 "arrival_date": _date("arrival"),
                 "checkout_date": _date("checkout"),
                 "arrival_time": _clock("arrival", "arrival_time"),
                 "checkout_time": _clock("checkout", "checkout_time"),
                 ADMIN_KEY: {"type": "boolean",
                             "description": "True for an admin stay (the household or staff staying, not guests)."},
                 "notes": {"type": "string", "maxLength": store.MAX_NOTES,
                           "description": "Optional notes for admins: on the Stays page and in "
                                          "list_stays, never on the screens."},
             }, required=["guest", "arrival_date", "checkout_date"]),
             confirm=True),
        Tool(CANCEL_STAY, "Cancel a stay",
             "Cancel an upcoming stay or the one in progress, like Cancel on the Stays page: its door PIN "
             "and preheat are undone. Get the id from list_stays; if it's unclear which stay the user "
             "means, ask first.",
             params=_params({"stay_id": {"type": "string", "minLength": 36, "maxLength": 36,
                                         "description": "The stay's id from list_stays."}},
                            required=["stay_id"]),
             confirm=True),
    ]


def _label(when):
    local = when.astimezone(tzinfo())
    return f"{local:%a %b} {local.day}, {local:%H:%M}"


def _nights(b):
    tz = tzinfo()
    return (b.checkout.astimezone(tz).date() - b.arrival.astimezone(tz).date()).days


def _summary(b):
    nights = _nights(b)
    who = f"{b.guest} (admin stay)" if b.owner else b.guest
    return (f"{who}: {_label(b.arrival)} to {_label(b.checkout)}, "
            f"{nights} night{'' if nights == 1 else 's'}")


def _list_stays(args, now):
    found = list(Booking.objects.filter(checkout__gt=now).order_by("arrival")[:MAX_LISTED + 1])
    stays = [{
        "id": str(b.id), "guest": b.guest, ADMIN_KEY: b.owner,
        "in_progress": b.arrival <= now,
        "arrival": _label(b.arrival), "checkout": _label(b.checkout), "nights": _nights(b),
        **({"notes": b.notes} if b.notes else {}),
    } for b in found[:MAX_LISTED]]
    result = {"today": now.astimezone(tzinfo()).date().isoformat(), "stays": stays}
    if not stays:
        result["summary"] = "No stays are booked."
    if len(found) > MAX_LISTED:
        result["more"] = f"Only the next {MAX_LISTED} are listed; the Stays page has them all."
    return result


def _when(args, prefix):
    raw = str(args[f"{prefix}_date"]).strip()
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        raise ToolError(f"{raw!r} isn't a date: give {prefix}_date as YYYY-MM-DD.") from None
    raw = args.get(f"{prefix}_time")
    if raw is None:
        at = store.default_time(f"{prefix}_time")
    else:
        try:
            at = time.fromisoformat(str(raw).strip())
        except ValueError:
            raise ToolError(f"{raw!r} isn't a time: give {prefix}_time as 24-hour HH:MM.") from None
    return store.lodge_time(day, at)


def _admin(args):
    if ADMIN_KEY in args:
        return bool(args[ADMIN_KEY])
    return bool(args.get(LEGACY_ADMIN_KEY))


def _add_stay(args, now):
    arrival, checkout = _when(args, "arrival"), _when(args, "checkout")
    if checkout <= now:
        raise ToolError("That stay would already be over; check the dates.")
    try:
        b = store.save(args["guest"], arrival, checkout, owner=_admin(args),
                       notes=args.get("notes", ""))
    except store.Invalid as exc:
        raise ToolError(str(exc)) from None
    availability.publish_async()
    extra = ""
    if not b.owner and worker.pin_provider() != "none":
        extra = " Their door PIN will be on the Stays page."
    return f"Added {_summary(b)}.{extra}"


def _cancel_stay(args, now):
    from uuid import UUID

    try:
        stay_id = UUID(str(args["stay_id"]).strip())
    except ValueError:
        raise ToolError("That isn't a stay id; use one from list_stays.") from None
    b = Booking.objects.filter(id=stay_id).first()
    if b is None:
        raise ToolError("There's no such stay; list_stays has the current ones.")
    if b.checkout <= now:
        raise ToolError(f"{b.guest}'s stay is already over.")
    summary = _summary(b)
    store.cancel(b)
    availability.publish_async()
    return f"Cancelled {summary}."


_RUNNERS = {
    LIST_STAYS: _list_stays,
    ADD_STAY: _add_stay,
    CANCEL_STAY: _cancel_stay,
}


def run_tool(tool_id, args, mode=None):
    if tool_id not in _RUNNERS:
        raise ToolError(f"Unknown tool {tool_id!r}")
    return _RUNNERS[tool_id](args or {}, _now())
