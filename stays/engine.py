"""The stays engine: door PINs (UniFi Access visitors) and heat (bdl_modes).

Ported from bdl_stays' ``bs_engine`` (pure Python, no Django). The stays come
from a ``store`` (see ``worker.DbStore``) as plain dicts::

    id, guest, arrival, checkout (epoch seconds), owner, cancelled,
    pin, pin_source ("auto" | "manual"), visitor_id, access_status,
    synced, synced_pin, errors, notified, last_error, modes

Each :meth:`Engine.tick`:

1. gives every guest stay a PIN (an auto PIN generated once, unless the
   owners set one) and reconciles its Access visitor (create / update / PIN /
   delete) when an Access client is configured;
2. decides bdl_modes preheat / vacation requests when a bdl_modes client is
   configured;
3. finalizes cancelled stays (deletes them from the store) once their
   visitor is gone and their preheat withdrawn.

Everything is idempotent: the visitor id, the PIN and what was last pushed
to Access are stored per stay, so running again after a restart changes
nothing. PINs are never logged or put in alerts; use ``mask()``.
"""
import copy
import datetime as dt
import hashlib
import json
import logging
import re
import secrets
import threading
import time

log = logging.getLogger(__name__)

DEFAULTS = {
    "create_days_before": 14,       # create the Access visitor this early
    "early_access_h": 2.0,          # PIN works from arrival - early
    "late_access_h": 1.0,           # ... until checkout + late
    "cleanup_delay_h": 1.0,         # delete visitor at access end + this
    "pin_length": 4,
    "pin_blocklist": (),            # e.g. owner / staff codes
    "preheat_horizon_h": 48.0,
    "vacation_delay_h": 1.0,
    "vacation_max_late_h": 12.0,    # don't send a vacation this overdue
    "preheat_settle_min": 60.0,     # gap between our vacation and preheat
}

H = 3600.0
HOME_WAIT = "lodge already home"
FINAL_OPS = ("done", "failed", "cancelled", "superseded")
MARKER = "stays:%s "
REMARKS = "stays:%s (managed by the Stays app)"
REQUEST_PREFIX = "stays"
MIN_PIN, MAX_PIN = 4, 8

# Guards reading and writing stays (the engine thread vs. the Stays page). It
# is only ever held around database reads/writes, never across a call to
# Access or bdl_modes, so a page action never waits on a slow console.
LOCK = threading.RLock()

# Who writes what: the engine only its own fields; the page the stay itself
# and the PIN. The engine writes the PIN only if the page hasn't changed it
# since the engine read it.
ENGINE_KEYS = ("visitor_id", "access_status", "synced", "synced_pin", "last_error", "errors",
               "notified", "modes")
PIN_KEYS = ("pin", "pin_source")


class Invalid(ValueError):
    """A PIN action that can't be done; the message is shown on the page."""


def mask(pin):
    return "*" * len(str(pin)) if pin else "-"


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


# ------------------------------------------------------------------- PINs
def is_trivial(pin):
    """Same digit, straight runs (with wrap) or short repeating patterns."""
    d = [int(c) for c in pin]
    if len(set(d)) == 1:
        return True
    steps = {(b - a) % 10 for a, b in zip(d, d[1:])}
    if steps in ({1}, {9}):
        return True
    for period in (2, 3):
        if len(pin) > period and len(pin) % period == 0 and \
                pin == pin[:period] * (len(pin) // period):
            return True
    return False


def pin_error(pin, blocklist=(), taken=()):
    """Why ``pin`` can't be used for a stay, else None. Same rules as auto PINs."""
    if not re.fullmatch(r"\d{%d,%d}" % (MIN_PIN, MAX_PIN), pin or ""):
        return f"A door PIN is {MIN_PIN}–{MAX_PIN} digits."
    if is_trivial(pin):
        return "That PIN is too easy to guess."
    if pin in {str(b) for b in blocklist}:
        return "That PIN is reserved."
    if pin in {str(t) for t in taken if t}:
        return "Another stay already has that PIN."
    return None


def generate_pin(length=4, blocklist=(), avoid=(), rng=None):
    rng = rng or secrets.SystemRandom()
    bad = {str(b) for b in blocklist} | {str(a) for a in avoid if a}
    for _ in range(1000):
        pin = "".join(str(rng.randrange(10)) for _ in range(int(length)))
        if not is_trivial(pin) and pin not in bad:
            return pin
    raise RuntimeError("could not generate a PIN")


def parse_blocklist(text):
    return tuple(p for p in re.split(r"[\s,;]+", str(text or "")) if p.isdigit())


# ----------------------------------------------------------------- store
class MemoryStore:
    """In-memory store (tests). ``recs`` maps id -> record."""

    def __init__(self, recs=()):
        self.recs = {r["id"]: r for r in recs}

    def load(self):
        return copy.deepcopy(list(self.recs.values()))

    def get(self, stay_id):
        rec = self.recs.get(stay_id)
        return copy.deepcopy(rec) if rec is not None else None

    def save(self, rec, keys):
        cur = self.recs.get(rec["id"])
        if cur is not None:
            cur.update({k: copy.deepcopy(rec.get(k)) for k in keys})

    def finalize(self, stay_id):
        self.recs.pop(stay_id, None)


def record(stay_id, guest, arrival, checkout, owner=False, cancelled=False, **engine_fields):
    """A fresh stay record; ``engine_fields`` override the defaults."""
    rec = {"id": str(stay_id), "guest": guest, "arrival": float(arrival),
           "checkout": float(checkout), "owner": bool(owner), "cancelled": bool(cancelled),
           "pin": "", "pin_source": "auto", "visitor_id": None, "access_status": "",
           "synced": None, "synced_pin": None, "errors": {}, "notified": [],
           "last_error": None, "modes": {}}
    rec.update(engine_fields)
    return rec


# ----------------------------------------------------------------- engine
class Engine:
    def __init__(self, store, access=None, modes=None, tz=dt.timezone.utc, clock=time.time,
                 config=None, rng=None, notify=None, recover=None):
        """store:   load() -> [record], get(stay_id) -> record or None,
                 save(record, keys) (writes only ``keys``), finalize(stay_id)
        access:  access.AccessClient or None (door PINs off)
        modes:   object with status() -> dict and command(cmd, **data) ->
                 dict, raising on failure; or None (heat off)
        notify:  callable(record, kind, title, message), once per stay per
                 kind until it recovers
        recover: callable(record, kind) when it does"""
        self.store, self.access, self.modes = store, access, modes
        self.tz, self.clock, self.rng = tz, clock, rng
        self.cfg = dict(DEFAULTS)
        self.cfg.update(config or {})
        self.notify, self.recover = notify, recover
        self.recs = []
        self._loaded_pin = {}
        self._resources = None

    @property
    def idle(self):
        return self.access is None and self.modes is None

    # -------------------------------------------------------------- helpers
    def iso(self, ts):
        return dt.datetime.fromtimestamp(ts, self.tz).isoformat() if ts is not None else None

    def _label(self, r):
        return "%s (%s)" % (r["guest"], dt.datetime.fromtimestamp(
            r["arrival"], self.tz).strftime("%b %d"))

    def _scrub(self, msg):
        msg = str(msg)
        for o in self.recs:
            if o.get("pin"):
                msg = msg.replace(o["pin"], "******")
        return msg[:300]

    def _fail(self, r, kind, msg):
        msg = self._scrub(msg)
        errs = r.setdefault("errors", {})
        if errs.get(kind) != msg:   # don't repeat the same line every tick
            log.warning("%s: %s failed: %s", self._label(r), kind, msg)
        errs[kind] = msg
        r["last_error"] = f"{kind}: {msg}"
        notified = r.setdefault("notified", [])
        if kind not in notified:
            notified.append(kind)
            if self.notify:
                try:
                    self.notify(r, kind, "Stay: %s problem" % kind.replace("_", " "),
                                f"{self._label(r)}: {msg}")
                except Exception:  # noqa: BLE001 - never let an alert break the tick
                    log.exception("couldn't send the %s alert", kind)

    def _ok(self, r, *kinds):
        errs = r.setdefault("errors", {})
        for k in kinds:
            errs.pop(k, None)
            if k in r.get("notified", []):
                r["notified"].remove(k)
                self._recovered(r, k)
        if not errs:
            r["last_error"] = None

    def _recovered(self, r, kind):
        if self.recover:
            try:
                self.recover(r, kind)
            except Exception:  # noqa: BLE001
                log.exception("couldn't clear the %s alert", kind)

    def _access_end(self, r):
        return r["checkout"] + self.cfg["late_access_h"] * H

    def taken_pins(self, r, now):
        """PINs other stays still hand out (a new PIN must differ)."""
        return {o["pin"] for o in self.recs
                if o["id"] != r["id"] and o.get("pin") and not o.get("cancelled")
                and o.get("access_status") not in ("expired", "removed")
                and self._access_end(o) > now}

    def _new_auto_pin(self, r, now):
        return generate_pin(self.cfg["pin_length"], self.cfg["pin_blocklist"],
                            self.taken_pins(r, now), self.rng)

    def pin_of(self, r):
        """-> (pin, "manual"|"auto")."""
        return r.get("pin") or None, r.get("pin_source") or "auto"

    # ----------------------------------------------------------------- tick
    def tick(self):
        """One pass over the stays. False if there's nothing to do (no providers).

        The stays are read under LOCK, the calls to Access and bdl_modes are
        made without it, and each stay's result is written back under LOCK
        (see ``_commit``)."""
        if self.idle:
            return False
        now = self.clock()
        with LOCK:
            self.recs = self.store.load()
        self._loaded_pin = {r["id"]: (r.get("pin"), r.get("pin_source")) for r in self.recs}
        self._resources = None
        before = {r["id"]: copy.deepcopy(r) for r in self.recs}
        by_arrival = sorted(self.recs, key=lambda x: x["arrival"])
        if self.access is not None:
            for r in by_arrival:
                if not r.get("cancelled"):
                    self._ensure_pin(r, now)
            for r in by_arrival:
                self._reconcile_access(r, now)
        if self.modes is not None:
            self._modes_pass(now)
        for r in self.recs:
            if r.get("cancelled") and self._clean(r, now):
                with LOCK:
                    self.store.finalize(r["id"])
                for kind in list(r.get("notified") or ()):
                    self._recovered(r, kind)
                log.info("%s: cancelled stay cleaned up", self._label(r))
            elif r != before.get(r["id"]):
                self._commit(r)
        return True

    def _commit(self, r):
        """Writes the engine's fields of ``r``, and its PIN unless the page
        changed the PIN since this tick read it (then the page's PIN is kept
        and pushed next tick). False if the stay is gone."""
        with LOCK:
            cur = self.store.get(r["id"])
            if cur is None:
                return False
            keys = list(ENGINE_KEYS)
            if (cur.get("pin"), cur.get("pin_source")) == self._loaded_pin.get(r["id"]):
                keys += PIN_KEYS
            else:
                r["pin"], r["pin_source"] = cur.get("pin"), cur.get("pin_source")
            self.store.save(r, keys)
            self._loaded_pin[r["id"]] = (r.get("pin"), r.get("pin_source"))
            return True

    def _access_resources(self):
        """The visitors' doors, looked up once per tick (a failure too, so an
        outage costs one timeout per tick rather than one per stay)."""
        if self._resources is None:
            try:
                self._resources = ("ok", self.access.resources())
            except Exception as exc:  # noqa: BLE001
                self._resources = ("error", exc)
        state, value = self._resources
        if state == "error":
            raise value
        return value

    def _clean(self, r, now):
        """A cancelled stay has nothing left in Access or bdl_modes (and the
        vacation that withdrew its preheat has settled)."""
        if self.access is not None and r.get("visitor_id"):
            return False
        at = self._withdrawn_vac_at(r)
        if at and now - at < self.cfg["preheat_settle_min"] * 60:
            return False
        p = (r.get("modes") or {}).get("preheat")
        return not (self.modes is not None and p and p.get("owned") and not p.get("withdrawn"))

    def _ensure_pin(self, r, now):
        if r.get("owner"):
            # Owners use their own codes: no visitor, so no PIN to manage.
            r["pin"], r["pin_source"] = "", "auto"
        elif not r.get("pin") and now < self._access_end(r):
            r["pin"], r["pin_source"] = self._new_auto_pin(r, now), "auto"

    # --------------------------------------------------------------- access
    def _visitor_fields(self, r, resources):
        a = dt.datetime.fromtimestamp(r["arrival"], self.tz)
        return {"first_name": r["guest"][:60],
                "last_name": "Stay %s %d" % (a.strftime("%b"), a.day),
                "start": int(r["arrival"] - self.cfg["early_access_h"] * H),
                "end": int(self._access_end(r)),
                "resources": resources,
                "remarks": REMARKS % r["id"]}

    def _reconcile_access(self, r, now):
        access_end = self._access_end(r)
        try:
            if r.get("cancelled") or r.get("owner") or \
                    now >= access_end + self.cfg["cleanup_delay_h"] * H:
                if r.get("visitor_id"):
                    self.access.delete_visitor(r["visitor_id"])
                    log.info("%s: visitor deleted", self._label(r))
                    r["visitor_id"], r["synced"], r["synced_pin"] = None, None, None
                r["access_status"] = "removed" if r.get("cancelled") \
                    else "owner" if r.get("owner") else "expired"
                self._ok(r, "access", "access_delete", "pin_conflict")
                return
            due = r["arrival"] - self.cfg["create_days_before"] * 86400.0
            if now < due and not r.get("visitor_id"):
                r["access_status"] = "scheduled"
                return
            if now >= access_end and not r.get("visitor_id"):
                # Access is over: never create a visitor just to delete it.
                r["access_status"] = "expired"
                self._ok(r, "access", "pin_conflict")
                return
            self._push_visitor(r, now)
            r["access_status"] = "active"
            self._ok(r, "access")
        except Exception as exc:  # noqa: BLE001
            kind = "access_delete" if (r.get("cancelled") or now >= access_end) else "access"
            if getattr(exc, "pin_taken", False):
                kind = "pin_conflict"
            r["access_status"] = "error"
            msg = str(exc) if exc.__class__.__name__ == "AccessError" \
                else "%s: %s" % (type(exc).__name__, exc)
            self._fail(r, kind, msg)

    def _push_visitor(self, r, now):
        f = self._visitor_fields(r, self._access_resources())
        fp = fingerprint(f)
        args = (f["first_name"], f["last_name"], f["start"], f["end"], f["resources"],
                f["remarks"])
        if not r.get("visitor_id"):
            vid = self.access.find_visitor(f["first_name"], MARKER % r["id"])
            if vid:
                log.info("%s: adopted existing visitor", self._label(r))
                r["synced"] = None
            else:
                vid = self.access.create_visitor(*args)
                log.info("%s: visitor created", self._label(r))
                r["synced"] = fp
            r["visitor_id"], r["synced_pin"] = vid, None
            self._commit(r)         # crash-safe: never create twice
        if r["synced"] != fp:
            try:
                self.access.update_visitor(r["visitor_id"], *args)
            except Exception as exc:  # noqa: BLE001
                if not getattr(exc, "not_found", False):
                    raise
                log.warning("%s: visitor vanished from Access, recreating", self._label(r))
                r["visitor_id"] = self.access.create_visitor(*args)
                r["synced_pin"] = None
                self._commit(r)
            r["synced"] = fp
            log.info("%s: visitor updated", self._label(r))
        for _ in range(3):
            pin, source = self.pin_of(r)
            if not pin:
                return              # no PIN to give yet (e.g. access already over)
            if r.get("synced_pin") == fingerprint(pin):
                return
            try:
                self.access.set_visitor_pin(r["visitor_id"], pin)
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "pin_taken", False) and source == "auto":
                    log.warning("%s: generated PIN already used in Access, picking another",
                                self._label(r))
                    r["pin"] = self._new_auto_pin(r, now)
                    continue
                raise
            r["synced_pin"] = fingerprint(pin)
            self._ok(r, "pin_conflict")
            log.info("%s: PIN %s set (%s)", self._label(r), mask(pin), source)
            return
        raise RuntimeError("no free PIN after 3 tries")

    # ---------------------------------------------------------------- modes
    def _withdraw_preheat(self, r, now, occupied=False):
        """A cancelled stay's preheat: cancel it if nothing has run yet, or
        send vacation to undo a ramp already under way (unless another stay
        is in the lodge). Only the bdl_modes operation this app started is
        touched."""
        p = r["modes"].get("preheat")
        if not p or not p.get("owned") or p.get("withdrawn"):
            return
        label = self._label(r)
        try:
            act = (self.modes.status() or {}).get("active") or {}
            if act.get("id") != p.get("op_id") or act.get("status") in FINAL_OPS:
                p["withdrawn"] = "inactive"
                log.info("%s: cancelled; its preheat is no longer active", label)
                self._ok(r, "preheat_orphan")
                return
            started = any(g.get("status") in ("running", "retrying", "done", "failed")
                          for g in act.get("groups") or [])
            if started and not occupied:
                self.modes.command("vacation", request_id="%s:withdraw:%s:%d" % (
                    REQUEST_PREFIX, r["id"], p["arrival"]))
                p["withdrawn"], p["withdrawn_at"] = "vacation", now
            else:
                self.modes.command("cancel")
                p["withdrawn"] = "cancel"
        except Exception as exc:  # noqa: BLE001
            self._fail(r, "preheat_orphan", "stay was cancelled but its preheat could not be "
                       "withdrawn: %s" % exc)
            return
        self._ok(r, "preheat_orphan")
        log.info("%s: cancelled; bdl_modes %s (preheat withdrawn)", label, p["withdrawn"])
        return p["withdrawn"] == "vacation"

    @staticmethod
    def _withdrawn_vac_at(r):
        p = (r.get("modes") or {}).get("preheat") or {}
        return p.get("withdrawn_at") if p.get("withdrawn") == "vacation" else None

    def _preheats_undone(self, live, now):
        """A vacation this app just sent replaces any preheat it had started
        for a later stay. Forget those, so it isn't mistaken for a manual
        override and the stay gets one new preheat after the settle."""
        for o in live:
            p = o["modes"].get("preheat")
            if o["arrival"] > now and p and p.get("owned"):
                o["modes"].pop("preheat")
                log.info("%s: our vacation replaced its preheat; preheating again after "
                         "the settle", self._label(o))

    def _day(self, ts):
        """The lodge-local calendar date of ``ts``."""
        return dt.datetime.fromtimestamp(ts, self.tz).date()

    def _back_to_back(self, r, live):
        """The next live stay arriving on the checkout's lodge-local day or
        the day after (calendar days, not hours: the day-before preheat would
        already have started while ``r`` was in), else None."""
        last_day = self._day(r["checkout"]) + dt.timedelta(days=1)
        nxt = [o for o in live if o is not r and o["checkout"] > r["checkout"] and
               self._day(o["arrival"]) <= last_day]
        return min(nxt, key=lambda o: o["arrival"]) if nxt else None

    def _modes_pass(self, now):
        for r in self.recs:
            r.setdefault("modes", {})
        live = [r for r in self.recs if not r.get("cancelled")]
        current = [r for r in live if r["arrival"] <= now < r["checkout"]]
        withdrew_vac = False
        for r in self.recs:
            if r.get("cancelled"):
                withdrew_vac = bool(self._withdraw_preheat(r, now, bool(current))) or withdrew_vac
        if withdrew_vac:
            self._preheats_undone(live, now)
        delay = self.cfg["vacation_delay_h"] * H
        vacation_pending = False
        # A withdrawal's vacation settles like a checkout's (the cancelled
        # record is kept until then, see _clean).
        last_vac = max([self._withdrawn_vac_at(r) or 0 for r in self.recs] or [0]) or None
        for r in sorted(live, key=lambda x: x["checkout"]):
            if r["checkout"] > now:
                continue
            v = r["modes"].get("vacation")
            b2b = self._back_to_back(r, live)
            if v and v["checkout"] == r["checkout"]:
                if v["result"] == "sent":
                    last_vac = max(last_vac or 0, v["at"])
                # A skipped vacation is decided again if the next stay was
                # cancelled or moved out of the window.
                if v["result"] != "skipped_back_to_back" or b2b:
                    continue
                log.info("%s: back-to-back stay gone; deciding vacation again", self._label(r))
            due = r["checkout"] + delay
            if now < due:
                vacation_pending = True
                continue
            if now > due + self.cfg["vacation_max_late_h"] * H:
                self._record(r, "vacation", "missed", r["checkout"], now)
                log.info("%s: vacation not sent (checkout too long ago)", self._label(r))
                continue
            if b2b:
                self._record(r, "vacation", "skipped_back_to_back", r["checkout"], now)
                log.info("%s: no vacation, %s is back-to-back", self._label(r),
                         self._label(b2b))
                continue
            if withdrew_vac:
                # A cancelled stay's withdrawn preheat already sent vacation
                # this tick: don't send a second one.
                self._record(r, "vacation", "sent", r["checkout"], now, via="withdraw")
                last_vac = now
                continue
            if self._modes_call(r, "vacation", "vacation", r["checkout"], now,
                                request_id="%s:vacation:%s:%d" % (
                                    REQUEST_PREFIX, r["id"], r["checkout"])):
                last_vac = now
                self._preheats_undone(live, now)
            else:
                vacation_pending = True     # failed: retried next tick
        upcoming = sorted([r for r in live if r["arrival"] > now], key=lambda x: x["arrival"])
        if not upcoming:
            return
        n = upcoming[0]
        lead = n["arrival"] - now
        p = n["modes"].get("preheat")
        if p and p["arrival"] == n["arrival"]:
            return
        # A preheat already requested for this stay follows the arrival
        # even when it moves beyond the horizon.
        moved = bool(p)
        if (lead > self.cfg["preheat_horizon_h"] * H and not moved) or lead < 120:
            return
        wait = None
        if current:
            wait = "lodge occupied by %s" % self._label(current[0])
        elif vacation_pending:
            wait = "waiting for the previous stay's vacation"
        elif last_vac and now - last_vac < self.cfg["preheat_settle_min"] * 60:
            wait = "letting the vacation settle"
        if wait:
            self._wait(n, wait)
            return
        if n["modes"].get("preheat_wait") != HOME_WAIT:
            n["modes"].pop("preheat_wait", None)
        self._modes_call(n, "preheat", "preheat", n["arrival"], now)

    def _wait(self, r, wait):
        if r["modes"].get("preheat_wait") != wait:
            r["modes"]["preheat_wait"] = wait
            log.info("%s: preheat deferred (%s)", self._label(r), wait)

    def _record(self, r, key, result, ref, now, **extra):
        r["modes"][key] = dict({"result": result, "at": now,
                                ("checkout" if key == "vacation" else "arrival"): ref}, **extra)

    def _modes_call(self, r, key, cmd, ref, now, request_id=None):
        """Send a bdl_modes request. -> True if it was sent (or needn't be),
        False if it failed."""
        label = self._label(r)
        extra = {}
        try:
            if key == "preheat":
                prev = r["modes"].get("preheat")
                prev_op = prev.get("op_id") if prev else None
                owned = bool(prev_op and prev.get("owned"))
                status = self.modes.status() or {}
                act = status.get("active") or {}
                live = act.get("kind") == "preheat" and act.get("status") not in FINAL_OPS
                if prev_op and (act.get("id") != prev_op or not live):
                    # Cancelled, finished or replaced outside this app:
                    # don't fight a manual change.
                    result = "overridden"
                    extra = {"op_id": prev_op, "owned": False}
                    log.info("%s: preheat was changed outside the Stays app; not following "
                             "the new arrival", label)
                elif live:
                    if abs((act.get("arrival") or 0) - ref) < 60:
                        result = "already"
                    else:
                        self.modes.command("update_arrival", arrival=self.iso(ref))
                        result = "update_arrival"
                    extra = {"op_id": act.get("id"), "owned": owned}
                elif status.get("occupancy") == "home":
                    # Already Home (a back-to-back stay, or set by hand after
                    # a vacation): a preheat would turn Home into Preparing.
                    # Nothing recorded, so it's checked again next tick.
                    self._wait(r, HOME_WAIT)
                    self._ok(r, key)
                    return True
                else:
                    res = self.modes.command("preheat", arrival=self.iso(ref),
                                             request_id="%s:preheat:%s:%d" % (
                                                 REQUEST_PREFIX, r["id"], ref))
                    result = "preheat"
                    extra = {"op_id": ((res or {}).get("active") or {}).get("id"),
                             "owned": True}
            else:
                self.modes.command(cmd, request_id=request_id)
                result = "sent"
        except Exception as exc:  # noqa: BLE001
            if key == "preheat":
                r["modes"].pop("preheat_wait", None)
            self._fail(r, key, "bdl_modes %s failed: %s" % (cmd, exc))
            return False
        if key == "preheat":
            r["modes"].pop("preheat_wait", None)
        self._record(r, key, result, ref, now, **extra)
        if result == "overridden":
            return True
        self._ok(r, key)
        log.info("%s: bdl_modes %s (%s)", label, cmd, result)
        return True

    # ------------------------------------------------------------- commands
    def _get(self, stay_id):
        for r in self.recs:
            if r["id"] == str(stay_id) and not r.get("cancelled"):
                return r
        raise Invalid("That stay is gone.")

    def set_pin(self, stay_id, pin):
        """Owners' PIN for a stay; empty goes back to an auto PIN."""
        with LOCK:
            now = self.clock()
            self.recs = self.store.load()
            r = self._get(stay_id)
            if r.get("owner"):
                raise Invalid("Admin stays don't get a door PIN.")
            pin = re.sub(r"[\s-]", "", str(pin or ""))
            if not pin:
                if r.get("pin_source") == "manual" or not r.get("pin"):
                    r["pin"], r["pin_source"] = self._new_auto_pin(r, now), "auto"
                log.info("%s: PIN override cleared", self._label(r))
            else:
                err = pin_error(pin, self.cfg["pin_blocklist"], self.taken_pins(r, now))
                if err:
                    raise Invalid(err)
                r["pin"], r["pin_source"] = pin, "manual"
                log.info("%s: PIN set (%s)", self._label(r), mask(pin))
            self.store.save(r, PIN_KEYS)
            return r

    def regenerate_pin(self, stay_id):
        with LOCK:
            now = self.clock()
            self.recs = self.store.load()
            r = self._get(stay_id)
            if r.get("owner"):
                raise Invalid("Admin stays don't get a door PIN.")
            r["pin"], r["pin_source"] = self._new_auto_pin(r, now), "auto"
            log.info("%s: PIN regenerated", self._label(r))
            self.store.save(r, PIN_KEYS)
            return r
