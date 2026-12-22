"""The stays engine without Django: PIN rules, the UniFi Access visitor of each
stay and the bdl_modes preheat / vacation rules (ported from bdl_stays)."""
import datetime as dt
import logging
import random
import unittest

from stays import engine
from stays.access import PIN_EXISTS_CODE, AccessClient, AccessError, scrub

TZ = dt.timezone(dt.timedelta(hours=-7))     # BC, permanent UTC-7
H = 3600.0
D = 86400.0


def ts(m, d, h=0, mi=0, y=2026):
    return dt.datetime(y, m, d, h, mi, tzinfo=TZ).timestamp()


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakeAccess(AccessClient):
    def __init__(self):
        self.visitors = {}
        self.calls = []
        self.fail = {}          # method -> exception to raise
        self.used_pins = set()  # PINs owned by other Access users
        self.n = 0

    def _maybe_fail(self, name):
        exc = self.fail.get(name)
        if exc:
            raise exc

    def resources(self):
        return [{"id": "door-front", "type": "door"}]

    def create_visitor(self, first, last, start, end, res, remarks):
        self.calls.append("create")
        self._maybe_fail("create")
        self.n += 1
        vid = "v%d" % self.n
        self.visitors[vid] = {"first": first, "last": last, "start": start, "end": end,
                              "resources": res, "remarks": remarks, "pin": None}
        return vid

    def update_visitor(self, vid, first, last, start, end, res, remarks):
        self.calls.append("update")
        self._maybe_fail("update")
        if vid not in self.visitors:
            raise AccessError("PUT: gone", code="CODE_NOT_EXISTS")
        self.visitors[vid].update(first=first, last=last, start=start, end=end,
                                  resources=res, remarks=remarks)

    def delete_visitor(self, vid):
        self.calls.append("delete")
        self._maybe_fail("delete")
        self.visitors.pop(vid, None)

    def set_visitor_pin(self, vid, pin):
        self.calls.append("pin")
        self._maybe_fail("pin")
        if pin in self.used_pins:
            raise AccessError("PUT pin: taken", code=PIN_EXISTS_CODE)
        self.visitors[vid]["pin"] = pin

    def find_visitor(self, keyword, marker):
        self.calls.append("find")
        for vid, v in self.visitors.items():
            if v["first"].startswith(keyword) and marker in v["remarks"]:
                return vid
        return None


class ModesError(Exception):
    pass


class FakeModes:
    def __init__(self):
        self.active = None
        self.occupancy = "away"     # status()'s top-level "occupancy": home / preheat / away
        self.cmds = []
        self.fail = None
        self.status_fail = None
        self.n = 0

    def status(self):
        if self.status_fail:
            raise ModesError(self.status_fail)
        return {"active": self.active, "occupancy": self.occupancy}

    def command(self, cmd, **data):
        if self.fail:
            raise ModesError(self.fail)
        self.cmds.append((cmd, data))
        self.n += 1
        if cmd == "preheat":
            self.occupancy = "preheat"
            self.active = {"id": "op%d" % self.n, "kind": "preheat", "status": "scheduled",
                           "groups": [{"status": "pending"}, {"status": "pending"}],
                           "arrival": dt.datetime.fromisoformat(data["arrival"]).timestamp()}
        elif cmd == "update_arrival":
            self.active["arrival"] = dt.datetime.fromisoformat(data["arrival"]).timestamp()
        elif cmd == "cancel":
            self.active["status"] = "cancelled"
        else:
            self.occupancy = {"vacation": "away", "home": "home"}.get(cmd, self.occupancy)
            self.active = {"id": "op%d" % self.n, "kind": cmd, "status": "running"}
        return {"active": self.active}


class Base(unittest.TestCase):
    use_access = True
    use_modes = True
    config = None

    def setUp(self):
        self.clock = Clock(ts(12, 1, 12))
        self.access = FakeAccess()
        self.modes = FakeModes()
        self.store = engine.MemoryStore()
        self.notes, self.recovered = [], []
        self.e = self.make()

    def make(self):
        return engine.Engine(
            self.store, self.access if self.use_access else None,
            self.modes if self.use_modes else None, tz=TZ, clock=self.clock,
            config=self.config, rng=random.Random(7),
            notify=lambda r, kind, t, m: self.notes.append((kind, t, m)),
            recover=lambda r, kind: self.recovered.append(kind))

    def add(self, sid="u1", guest="Henderson family", arrival=None, checkout=None, **kw):
        self.store.recs[sid] = engine.record(
            sid, guest, arrival or ts(12, 20, 16), checkout or ts(12, 27, 11), **kw)

    def edit(self, sid="u1", **fields):
        self.store.recs[sid].update(fields)

    def tick(self, at=None):
        if at is not None:
            self.clock.t = at
        return self.e.tick()

    def stay(self, sid="u1"):
        return self.store.recs.get(sid)

    def cmds(self):
        return [c for c, _ in self.modes.cmds]


# --------------------------------------------------------------------- PINs
class PinTests(unittest.TestCase):
    def test_trivial(self):
        for p in ("123456", "654321", "111111", "890123", "121212", "123123", "0000", "9876",
                  "1234", "1111", "1212"):
            self.assertTrue(engine.is_trivial(p), p)
        for p in ("204917", "43219", "583920", "1357"):
            self.assertFalse(engine.is_trivial(p), p)

    def test_generate_rules(self):
        class Seq:
            def __init__(self, digits):
                self.d = iter(digits)

            def randrange(self, n):
                return next(self.d)
        # 111111 (trivial), 123456 (trivial), 204917 (blocklisted),
        # 583920 (used by another stay), then 731904.
        digits = [1] * 6 + [1, 2, 3, 4, 5, 6] + [2, 0, 4, 9, 1, 7] + \
            [5, 8, 3, 9, 2, 0] + [7, 3, 1, 9, 0, 4]
        self.assertEqual(engine.generate_pin(6, ["204917"], ["583920"], Seq(digits)), "731904")

    def test_generate_random(self):
        rng = random.Random(1)
        for _ in range(200):
            p = engine.generate_pin(4, rng=rng)
            self.assertRegex(p, r"^\d{4}$")
            self.assertFalse(engine.is_trivial(p))
        self.assertRegex(engine.generate_pin(8, rng=rng), r"^\d{8}$")

    def test_manual_pin_rules(self):
        self.assertIsNone(engine.pin_error("1357"))
        self.assertIsNone(engine.pin_error("20491735"))
        for pin, blocklist, taken in (("123", (), ()), ("123456789", (), ()), ("12a4", (), ()),
                                      ("1111", (), ()), ("1234", (), ()), ("1212", (), ()),
                                      ("4826", ["4826"], ()), ("4826", (), ["4826"])):
            with self.subTest(pin=pin):
                self.assertIsNotNone(engine.pin_error(pin, blocklist, taken))

    def test_blocklist_setting(self):
        self.assertEqual(engine.parse_blocklist("4826, 1357;  9999 x"), ("4826", "1357", "9999"))
        self.assertEqual(engine.parse_blocklist(None), ())

    def test_scrub_never_echoes_pins(self):
        self.assertNotIn("4826", scrub("PIN 4826 already used"))
        self.assertNotIn("abc", scrub("token abc", ["abc"]))


# ------------------------------------------------------------ access cycle
class AccessLifecycleTests(Base):
    use_modes = False

    def test_scheduled_then_created(self):
        self.add()
        self.tick()                                         # 19 days out
        self.assertEqual(self.stay()["access_status"], "scheduled")
        self.assertEqual(self.access.calls, [])
        pin = self.stay()["pin"]
        self.assertRegex(pin, r"^\d{4}$")                   # known ahead of time
        self.assertEqual(self.stay()["pin_source"], "auto")
        self.tick(ts(12, 6, 16))                            # 14 days out
        self.assertEqual(self.stay()["access_status"], "active")
        self.assertEqual(self.access.calls, ["find", "create", "pin"])
        v = self.access.visitors["v1"]
        self.assertEqual(v["first"], "Henderson family")
        self.assertEqual(v["last"], "Stay Dec 20")
        self.assertEqual(v["start"], ts(12, 20, 14))        # arrival - 2 h
        self.assertEqual(v["end"], ts(12, 27, 12))          # checkout + 1 h
        self.assertEqual(v["resources"], [{"id": "door-front", "type": "door"}])
        self.assertEqual(v["pin"], pin)
        self.assertIn("stays:u1 ", v["remarks"])
        self.tick(ts(12, 6, 16, 5))                         # nothing to do
        self.assertEqual(self.access.calls, ["find", "create", "pin"])
        self.assertEqual(self.stay()["pin"], pin)

    def test_configurable_windows(self):
        self.config = {"early_access_h": 4, "late_access_h": 2, "create_days_before": 3}
        self.e = self.make()
        self.add()
        self.tick(ts(12, 10))
        self.assertEqual(self.access.calls, [])
        self.tick(ts(12, 17, 16))
        v = self.access.visitors["v1"]
        self.assertEqual((v["start"], v["end"]), (ts(12, 20, 12), ts(12, 27, 13)))

    def test_stay_changes_update_visitor(self):
        self.add()
        self.tick(ts(12, 10))
        self.access.calls.clear()
        self.edit(arrival=ts(12, 21, 16), guest="Hendersons")
        self.tick()
        self.assertEqual(self.access.calls, ["update"])
        v = self.access.visitors["v1"]
        self.assertEqual((v["start"], v["first"]), (ts(12, 21, 14), "Hendersons"))

    def test_owner_visit_gets_no_visitor_or_pin(self):
        self.add(owner=True)
        self.tick(ts(12, 10))
        self.assertEqual(self.access.calls, [])
        self.assertEqual(self.stay()["access_status"], "owner")
        self.assertEqual(self.stay()["pin"], "")
        with self.assertRaises(engine.Invalid):
            self.e.set_pin("u1", "1357")
        with self.assertRaises(engine.Invalid):
            self.e.regenerate_pin("u1")

    def test_guest_stay_switched_to_owner_drops_visitor(self):
        self.add()
        self.tick(ts(12, 10))
        self.assertIn("v1", self.access.visitors)
        self.edit(owner=True)
        self.tick()
        self.assertNotIn("v1", self.access.visitors)
        self.assertEqual(self.stay()["access_status"], "owner")

    def test_cancelled_stay_deletes_visitor_then_goes(self):
        self.add()
        self.tick(ts(12, 10))
        self.edit(cancelled=True)
        self.access.fail["delete"] = AccessError("DELETE: HTTP 500", code="HTTP_500")
        self.tick()
        self.assertIn("v1", self.access.visitors)
        self.assertEqual(self.stay()["access_status"], "error")
        self.assertEqual([n[0] for n in self.notes], ["access_delete"])
        self.access.fail.clear()
        self.tick()
        self.assertEqual(self.access.visitors, {})
        self.assertIsNone(self.stay())                  # finalized
        self.assertEqual(self.recovered, ["access_delete"])

    def test_cancelled_stay_without_visitor_goes_at_once(self):
        self.add()
        self.tick()                                     # scheduled, no visitor
        self.edit(cancelled=True)
        self.tick()
        self.assertIsNone(self.stay())
        self.assertEqual(self.access.calls, [])

    def test_cleanup_after_checkout(self):
        self.add()
        self.tick(ts(12, 10))
        self.tick(ts(12, 27, 12, 30))                   # in the late window
        self.assertIn("v1", self.access.visitors)
        self.tick(ts(12, 27, 13))                       # +late +cleanup
        self.assertEqual(self.access.visitors, {})
        self.assertEqual(self.stay()["access_status"], "expired")
        self.tick(ts(12, 28))
        self.assertEqual(self.access.calls.count("create"), 1)

    def test_restart_is_idempotent(self):
        self.add()
        self.add("u2", "Smith", ts(12, 12, 16), ts(12, 14, 11))
        self.e.set_pin("u2", "8642")
        self.tick(ts(12, 10))
        pins = {k: r["pin"] for k, r in self.store.recs.items()}
        self.assertEqual(self.access.calls.count("create"), 2)
        for _ in range(2):              # two restarts
            self.e = self.make()
            self.tick(self.clock() + 300)
        self.assertEqual(self.access.calls.count("create"), 2)
        self.assertEqual(self.access.calls.count("pin"), 2)
        self.assertEqual({k: r["pin"] for k, r in self.store.recs.items()}, pins)

    def test_adopts_visitor_created_before_crash(self):
        self.access.visitors["vX"] = {
            "first": "Henderson family", "last": "", "start": 0, "end": 0, "resources": [],
            "remarks": "stays:u1 (managed by the Stays app)", "pin": None}
        self.add()
        self.tick(ts(12, 10))
        self.assertNotIn("create", self.access.calls)
        self.assertEqual(self.stay()["visitor_id"], "vX")
        self.assertEqual(self.access.visitors["vX"]["start"], ts(12, 20, 14))
        self.assertIsNotNone(self.access.visitors["vX"]["pin"])

    def test_visitor_deleted_in_access_is_recreated(self):
        self.add()
        self.tick(ts(12, 10))
        del self.access.visitors["v1"]
        self.edit(arrival=ts(12, 21, 16))
        self.tick()
        self.assertEqual(self.stay()["visitor_id"], "v2")
        self.assertIsNotNone(self.access.visitors["v2"]["pin"])

    def test_auto_pin_collision_picks_new_pin(self):
        self.add()
        self.tick(ts(12, 1))
        first = self.stay()["pin"]
        self.access.used_pins.add(first)
        self.tick(ts(12, 10))
        pin = self.stay()["pin"]
        self.assertNotEqual(pin, first)
        self.assertEqual(self.access.visitors[self.stay()["visitor_id"]]["pin"], pin)
        self.assertEqual(self.notes, [])

    def test_manual_pin_collision_notifies_once(self):
        self.add()
        self.e.set_pin("u1", "2468")
        self.access.used_pins.add("2468")
        for h in range(3):
            self.tick(ts(12, 10, h))
        self.assertEqual(self.stay()["access_status"], "error")
        self.assertEqual([n[0] for n in self.notes], ["pin_conflict"])
        self.assertIn("pin conflict", self.notes[0][1])
        self.access.used_pins.clear()
        self.tick()
        self.assertEqual(self.stay()["access_status"], "active")
        self.assertIsNone(self.stay()["last_error"])
        self.assertEqual(self.recovered, ["pin_conflict"])

    def test_access_errors_notify_once_per_kind(self):
        self.add()
        self.access.fail["create"] = AccessError("POST /visitors: HTTP 500", code="HTTP_500")
        for h in range(3):
            self.tick(ts(12, 10, h))
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(self.stay()["access_status"], "error")
        self.assertIn("access", self.stay()["last_error"])
        self.access.fail.clear()
        self.tick()
        self.assertEqual(self.stay()["access_status"], "active")
        self.access.fail["update"] = AccessError("PUT: HTTP 500", code="HTTP_500")
        self.edit(arrival=ts(12, 21, 16))
        self.tick()
        self.assertEqual(len(self.notes), 2)     # recovered, so alerts again

    def test_set_and_regenerate_pin(self):
        self.add()
        self.add("u2", "Smith", ts(12, 12, 16), ts(12, 14, 11))
        self.tick(ts(12, 10))
        with self.assertRaises(engine.Invalid):
            self.e.set_pin("u1", "12")
        with self.assertRaises(engine.Invalid):
            self.e.set_pin("u1", "1234")                # trivial
        with self.assertRaises(engine.Invalid):
            self.e.set_pin("u1", self.stay("u2")["pin"])   # another stay's
        with self.assertRaises(engine.Invalid):
            self.e.set_pin("nope", "4826")
        self.e.set_pin("u1", "97531")
        self.tick()
        self.assertEqual(self.access.visitors[self.stay()["visitor_id"]]["pin"], "97531")
        self.assertEqual(self.e.pin_of(self.stay()), ("97531", "manual"))
        self.e.regenerate_pin("u1")
        self.tick()
        pin, src = self.e.pin_of(self.stay())
        self.assertEqual(src, "auto")
        self.assertNotEqual(pin, "97531")
        self.assertEqual(self.access.visitors[self.stay()["visitor_id"]]["pin"], pin)
        self.e.set_pin("u1", "86420")
        self.e.set_pin("u1", "")                        # back to a generated PIN
        self.assertEqual(self.stay()["pin_source"], "auto")
        self.assertNotIn(self.stay()["pin"], ("86420", ""))

    def test_blocklist_is_never_handed_out(self):
        self.config = {"pin_blocklist": ("4826",)}
        self.e = self.make()
        self.add()
        with self.assertRaises(engine.Invalid):
            self.e.set_pin("u1", "4826")

    def test_pins_never_logged_or_alerted(self):
        self.add()
        self.e.set_pin("u1", "2468")
        self.access.used_pins.add("2468")
        with self.assertLogs("stays.engine", logging.INFO) as logs:
            self.tick(ts(12, 10))
            self.access.used_pins.clear()
            self.e.set_pin("u1", "97531")
            self.tick()
            self.e.regenerate_pin("u1")
            self.tick()
        text = " ".join(logs.output) + " ".join(t + m for _, t, m in self.notes)
        for p in {"2468", "97531", self.stay()["pin"]}:
            self.assertNotIn(p, text)

    def test_idle_without_providers(self):
        self.use_access = self.use_modes = False
        self.e = self.make()
        self.add()
        self.assertTrue(self.e.idle)
        self.assertFalse(self.tick(ts(12, 20, 17)))
        self.assertEqual(self.stay()["pin"], "")
        self.assertEqual(self.access.calls, [])
        self.assertEqual(self.modes.cmds, [])

    def test_no_visitor_once_access_has_ended(self):
        # Checked out 1.5 h ago (access ended 30 min ago, cleanup not due yet)
        # and never got a PIN: nothing to create, and no "None" PIN pushed.
        self.use_modes = False
        self.e = self.make()
        self.add(arrival=ts(11, 28, 16), checkout=ts(12, 1, 10, 30))
        self.tick(ts(12, 1, 12))
        self.assertEqual(self.access.calls, [])
        self.assertEqual((self.stay()["pin"], self.stay()["access_status"]), ("", "expired"))
        self.assertEqual(self.notes, [])

    def test_door_lookup_failure_costs_one_call_per_tick(self):
        self.use_modes = False
        self.e = self.make()
        lookups = []

        def down():
            lookups.append(1)
            raise AccessError("GET /doors: timed out", code="TIMEOUT")

        self.access.resources = down
        self.add()
        self.add("u2", "Smith", ts(12, 12, 16), ts(12, 14, 11))
        self.tick(ts(12, 10))
        self.assertEqual(len(lookups), 1)
        self.assertEqual([self.stay(s)["access_status"] for s in ("u1", "u2")],
                         ["error", "error"])
        self.tick()
        self.assertEqual(len(lookups), 2)

    def test_tick_does_not_hold_the_lock_across_access_calls(self):
        import threading

        self.use_modes = False
        self.e = self.make()
        self.add()
        entered, release = threading.Event(), threading.Event()

        def slow_find(keyword, marker):
            entered.set()
            release.wait(10)
            return None

        self.access.find_visitor = slow_find
        self.clock.t = ts(12, 10)
        t = threading.Thread(target=self.e.tick)
        t.start()
        try:
            self.assertTrue(entered.wait(5))
            got = engine.LOCK.acquire(timeout=2)
            self.assertTrue(got, "tick held the lock while waiting on Access")
            engine.LOCK.release()
            self.make().set_pin("u1", "97531")        # the page, mid-tick
        finally:
            release.set()
            t.join(10)
        self.assertEqual(self.e.pin_of(self.stay()), ("97531", "manual"))
        self.assertEqual(self.access.visitors[self.stay()["visitor_id"]]["pin"], "97531")


# -------------------------------------------------------------------- modes
class ModesTests(Base):
    use_access = False

    def test_no_pins_without_access(self):
        self.add(arrival=ts(12, 3, 16), checkout=ts(12, 5, 11))
        self.tick(ts(12, 2))
        self.assertEqual(self.stay()["pin"], "")
        self.assertEqual(self.cmds(), ["preheat"])

    def test_preheat_window_and_once(self):
        self.add(arrival=ts(12, 3, 16), checkout=ts(12, 5, 11))
        self.tick(ts(12, 1, 15))                        # 49 h: too early
        self.assertEqual(self.modes.cmds, [])
        self.tick(ts(12, 1, 16))                        # 48 h
        self.assertEqual(self.modes.cmds, [("preheat", {
            "arrival": "2026-12-03T16:00:00-07:00",
            "request_id": "stays:preheat:u1:%d" % ts(12, 3, 16)})])
        self.tick(ts(12, 1, 17))
        self.assertEqual(len(self.modes.cmds), 1)
        # Arrival moved: update_arrival on the active preheat.
        self.edit(arrival=ts(12, 3, 19))
        self.tick()
        self.assertEqual(self.modes.cmds[-1], (
            "update_arrival", {"arrival": "2026-12-03T19:00:00-07:00"}))
        self.assertEqual(self.modes.active["arrival"], ts(12, 3, 19))

    def test_existing_preheat_for_same_arrival(self):
        self.modes.active = {"kind": "preheat", "status": "scheduled", "arrival": ts(12, 3, 16)}
        self.add(arrival=ts(12, 3, 16), checkout=ts(12, 5, 11))
        self.tick(ts(12, 2))
        self.assertEqual(self.modes.cmds, [])
        self.assertEqual(self.stay()["modes"]["preheat"]["result"], "already")

    def test_finished_preheat_is_not_updated(self):
        self.modes.active = {"kind": "preheat", "status": "done", "arrival": ts(11, 20, 16)}
        self.add(arrival=ts(12, 3, 16), checkout=ts(12, 5, 11))
        self.tick(ts(12, 2))
        self.assertEqual(self.cmds(), ["preheat"])

    def test_vacation_after_checkout(self):
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.tick(ts(12, 3, 11, 30))
        self.assertEqual(self.modes.cmds, [])
        self.tick(ts(12, 3, 12))
        self.assertEqual(self.modes.cmds, [("vacation", {
            "request_id": "stays:vacation:u1:%d" % ts(12, 3, 11)})])
        self.tick(ts(12, 3, 13))
        self.assertEqual(len(self.modes.cmds), 1)

    def test_old_checkout_not_sent(self):
        self.add(arrival=ts(11, 25, 16), checkout=ts(11, 28, 11))
        self.tick(ts(12, 1))
        self.assertEqual(self.modes.cmds, [])
        self.assertEqual(self.stay()["modes"]["vacation"]["result"], "missed")

    def test_back_to_back_skips_vacation(self):
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.add("u2", "B", ts(12, 3, 16), ts(12, 6, 11))
        self.tick(ts(12, 2))
        self.assertEqual(self.modes.cmds, [])           # occupied: no preheat
        self.tick(ts(12, 3, 11, 30))
        self.assertEqual(self.modes.cmds, [])           # vacation decision pending
        self.tick(ts(12, 3, 12))
        self.assertEqual(self.cmds(), ["preheat"])
        self.assertEqual(self.stay()["modes"]["vacation"]["result"], "skipped_back_to_back")

    def test_gap_vacation_then_preheat_after_settle(self):
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.add("u2", "B", ts(12, 5, 9), ts(12, 6, 11))        # two days later (46 h)
        self.tick(ts(12, 3, 12))
        self.assertEqual(self.cmds(), ["vacation"])
        self.tick(ts(12, 3, 12, 30))
        self.assertEqual(len(self.modes.cmds), 1)       # settling
        self.tick(ts(12, 3, 13))
        self.assertEqual(self.cmds(), ["vacation", "preheat"])
        self.run_ticks(ts(12, 3, 13, 30), ts(12, 5, 8))
        self.assertEqual(self.cmds(), ["vacation", "preheat"])

    # Back-to-back is by lodge-local calendar day, not hours (#20).
    def run_ticks(self, start, end, step=30 * 60):
        t = start
        while t <= end:
            self.tick(t)
            t += step

    def _b2b_case(self, checkout, arrival, first_tick, last_tick=None):
        self.modes.occupancy = "home"                   # the stay leaves it Home
        self.add(arrival=checkout - 2 * D, checkout=checkout)
        self.add("u2", "B", arrival, arrival + 2 * D)
        self.run_ticks(first_tick, last_tick or arrival - 5 * 60)

    def test_next_day_arrival_is_back_to_back_whatever_the_hours(self):
        # (checkout, next arrival): 29 h; 35 h where UTC puts the arrival two
        # days later (22:00 -07:00 is 05:00Z next day); same day; just after
        # lodge midnight.
        for co, arr in [((12, 3, 11), (12, 4, 16)),
                        ((12, 3, 11), (12, 4, 22)),
                        ((12, 3, 11), (12, 3, 16)),
                        ((12, 3, 23, 30), (12, 4, 23, 59))]:
            with self.subTest(checkout=co, arrival=arr):
                self.setUp()
                # Delayed first tick: the engine was down past checkout + 1 h.
                self._b2b_case(ts(*co), ts(*arr), ts(*co) + 3 * H)
                self.assertEqual(self.modes.cmds, [])   # no vacation, no preheat
                self.assertEqual(self.stay()["modes"]["vacation"]["result"],
                                 "skipped_back_to_back")
                self.assertEqual(self.stay("u2")["modes"]["preheat_wait"], engine.HOME_WAIT)
                self.assertNotIn("preheat", self.stay("u2")["modes"])

    def test_two_lodge_days_later_gets_vacation_though_utc_says_next_day(self):
        # 22:00 -> 01:00 two lodge days on (27 h); in UTC it's only one day later.
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 22))
        self.add("u2", "B", ts(12, 5, 1), ts(12, 7, 11))
        self.run_ticks(ts(12, 3, 22, 30), ts(12, 4, 23))
        self.assertEqual(self.cmds(), ["vacation", "preheat"])
        self.assertEqual(self.modes.cmds[0][1]["request_id"],
                         "stays:vacation:u1:%d" % ts(12, 3, 22))

    def test_back_to_back_preheats_if_lodge_is_not_home(self):
        self.modes.occupancy = "away"                   # someone set Away by hand
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.add("u2", "B", ts(12, 4, 16), ts(12, 6, 11))
        self.run_ticks(ts(12, 3, 12), ts(12, 4, 15))
        self.assertEqual(self.cmds(), ["preheat"])
        self.assertNotIn("preheat_wait", self.stay("u2")["modes"])

    def test_sent_vacation_then_manual_home_gets_no_preheat_until_away(self):
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.add("u2", "B", ts(12, 5, 9), ts(12, 6, 11))
        self.tick(ts(12, 3, 12))
        self.assertEqual(self.cmds(), ["vacation"])
        # Someone puts the lodge back to Home by hand during the settle.
        self.modes.active = {"id": "manual", "kind": "home", "status": "running"}
        self.modes.occupancy = "home"
        self.run_ticks(ts(12, 3, 12, 30), ts(12, 4, 10))
        self.assertEqual(self.cmds(), ["vacation"])     # Home is never turned into Preparing
        self.assertEqual(self.stay("u2")["modes"]["preheat_wait"], engine.HOME_WAIT)
        self.assertNotIn("preheat", self.stay("u2")["modes"])
        # Later set to Away: the normal preheat runs (bdl_modes clamps a late start).
        self.modes.active = {"id": "manual2", "kind": "vacation", "status": "done"}
        self.modes.occupancy = "away"
        self.run_ticks(ts(12, 4, 10, 30), ts(12, 5, 8))
        self.assertEqual(self.cmds(), ["vacation", "preheat"])
        self.assertNotIn("preheat_wait", self.stay("u2")["modes"])

    def test_status_failure_while_waiting_keeps_retrying(self):
        self._b2b_case(ts(12, 3, 11), ts(12, 4, 16), ts(12, 3, 12), ts(12, 4, 8))
        self.modes.status_fail = "HTTP 500"
        self.modes.occupancy = "away"
        self.tick(ts(12, 4, 9))
        self.assertEqual(self.modes.cmds, [])
        self.assertEqual([n[0] for n in self.notes], ["preheat"])
        self.modes.status_fail = None
        self.tick(ts(12, 4, 9, 30))
        self.assertEqual(self.cmds(), ["preheat"])
        self.assertEqual(self.recovered, ["preheat"])

    def test_skipped_vacation_is_sent_once_if_next_stay_cancelled(self):
        self._b2b_case(ts(12, 3, 11), ts(12, 4, 16), ts(12, 3, 12), ts(12, 3, 14))
        self.assertEqual(self.modes.cmds, [])
        self.edit("u2", cancelled=True)
        self.run_ticks(ts(12, 3, 14, 30), ts(12, 4, 20))
        self.assertEqual(self.modes.cmds, [("vacation", {
            "request_id": "stays:vacation:u1:%d" % ts(12, 3, 11)})])
        self.assertIsNone(self.stay("u2"))

    def test_skipped_vacation_is_sent_once_if_next_stay_moved_out(self):
        self.modes.occupancy = "home"
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.add("u2", "B", ts(12, 4, 16), ts(12, 6, 11))
        self.run_ticks(ts(12, 3, 12), ts(12, 3, 14))
        self.assertEqual(self.modes.cmds, [])
        self.edit("u2", arrival=ts(12, 5, 16), checkout=ts(12, 7, 11))
        self.run_ticks(ts(12, 3, 15), ts(12, 5, 15))
        self.assertEqual(self.cmds(), ["vacation", "preheat"])

    def test_moved_out_after_our_preheat_gets_one_new_preheat(self):
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.add("u2", "B", ts(12, 4, 16), ts(12, 6, 11))
        self.tick(ts(12, 3, 12))                        # lodge away: preheat for u2
        self.assertEqual(self.cmds(), ["preheat"])
        self.edit("u2", arrival=ts(12, 5, 12), checkout=ts(12, 7, 11))
        self.run_ticks(ts(12, 3, 13), ts(12, 3, 13, 30))
        # Our reopened vacation replaces our own preheat: not a manual override.
        self.assertEqual(self.cmds(), ["preheat", "vacation"])
        self.run_ticks(ts(12, 3, 14), ts(12, 5, 11))
        self.assertEqual(self.cmds(), ["preheat", "vacation", "preheat"])
        self.assertEqual(self.modes.cmds[2][1]["arrival"], "2026-12-05T12:00:00-07:00")
        self.assertEqual(self.stay("u2")["modes"]["preheat"]["result"], "preheat")

    def test_withdrawal_vacation_settles_before_the_next_preheat(self):
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.add("u2", "B", ts(12, 4, 16), ts(12, 5, 11))
        self.add("u3", "C", ts(12, 5, 16), ts(12, 7, 11))
        self.run_ticks(ts(12, 3, 12), ts(12, 4, 8, 30))  # lodge away: preheat for u2
        self.assertEqual(self.cmds(), ["preheat"])
        self.modes.active["groups"][0]["status"] = "running"
        self.edit("u2", cancelled=True)                 # after u1's vacation window
        self.run_ticks(ts(12, 4, 9), ts(12, 4, 9, 30))
        self.assertEqual(self.cmds(), ["preheat", "vacation"])     # no preheat while settling
        self.assertIsNotNone(self.stay("u2"))           # kept until the vacation settles
        self.run_ticks(ts(12, 4, 10), ts(12, 5, 15))
        self.assertEqual(self.cmds(), ["preheat", "vacation", "preheat"])
        self.assertEqual(self.modes.cmds[2][1]["arrival"], "2026-12-05T16:00:00-07:00")
        self.assertIsNone(self.stay("u2"))
        self.assertEqual(self.stay()["modes"]["vacation"]["result"], "missed")

    def test_skipped_vacation_not_sent_when_cancelled_too_late(self):
        self._b2b_case(ts(12, 3, 11), ts(12, 4, 16), ts(12, 3, 12), ts(12, 3, 14))
        self.edit("u2", cancelled=True)
        self.tick(ts(12, 4, 1))                         # > checkout + 1 h + 12 h
        self.assertEqual(self.modes.cmds, [])
        self.assertEqual(self.stay()["modes"]["vacation"]["result"], "missed")

    def test_withdrawn_preheat_and_reopened_vacation_send_one_vacation(self):
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.add("u2", "B", ts(12, 4, 16), ts(12, 6, 11))
        self.tick(ts(12, 3, 12))                        # lodge away: preheat for u2
        self.assertEqual(self.cmds(), ["preheat"])
        self.modes.active["groups"][0]["status"] = "done"
        self.edit("u2", cancelled=True)
        self.run_ticks(ts(12, 3, 13), ts(12, 4, 20))
        self.assertEqual(self.cmds(), ["preheat", "vacation"])
        self.assertEqual(self.modes.cmds[1][1]["request_id"],
                         "stays:withdraw:u2:%d" % ts(12, 4, 16))
        self.assertEqual(self.stay()["modes"]["vacation"]["result"], "sent")

    def test_modes_failure_notifies_once_and_retries(self):
        self.modes.fail = "HTTP 500: boom"
        self.add(arrival=ts(12, 3, 16), checkout=ts(12, 5, 11))
        self.tick(ts(12, 2))
        self.tick(ts(12, 2, 1))
        self.assertEqual([n[0] for n in self.notes], ["preheat"])
        self.modes.fail = None
        self.tick(ts(12, 2, 2))
        self.assertEqual(self.cmds(), ["preheat"])
        self.assertIsNone(self.stay()["last_error"])
        self.assertEqual(self.recovered, ["preheat"])

    def test_cancelled_stay_gets_no_vacation(self):
        self.add(arrival=ts(12, 1, 16), checkout=ts(12, 3, 11))
        self.tick(ts(12, 2))
        self.edit(cancelled=True)
        self.tick(ts(12, 2, 1))
        self.assertIsNone(self.stay())                  # nothing to undo: gone
        self.tick(ts(12, 3, 12))
        self.assertEqual(self.modes.cmds, [])

    def _preheated(self):
        self.add(arrival=ts(12, 3, 16), checkout=ts(12, 5, 11))
        self.tick(ts(12, 2))
        self.assertEqual(self.cmds(), ["preheat"])

    def _cancel(self, *at):
        self.edit(cancelled=True)
        self.tick(ts(*at))

    def test_cancelled_stay_cancels_unstarted_preheat(self):
        self._preheated()
        self._cancel(12, 2, 1)
        self.assertEqual(self.cmds(), ["preheat", "cancel"])
        self.assertEqual(self.notes, [])
        self.assertIsNone(self.stay())                  # withdrawn: finalized
        self.tick(ts(12, 2, 3))
        self.assertEqual(len(self.modes.cmds), 2)

    def test_cancelled_stay_reverts_started_preheat(self):
        self._preheated()
        self.modes.active["groups"][0]["status"] = "done"
        self._cancel(12, 2, 1)
        self.assertEqual(self.modes.cmds[-1], ("vacation", {
            "request_id": "stays:withdraw:u1:%d" % ts(12, 3, 16)}))

    def test_cancelled_stay_cancels_started_preheat_while_occupied(self):
        self._preheated()
        self.modes.active["groups"][0]["status"] = "running"
        self.add("u0", "Earlier", ts(12, 1, 16), ts(12, 2, 11))
        self._cancel(12, 2, 1)
        self.assertEqual(self.cmds()[-1], "cancel")

    def test_withdraw_failure_keeps_the_stay_and_retries(self):
        self._preheated()
        self.modes.fail = "HTTP 500"
        self._cancel(12, 2, 1)
        self.assertIsNotNone(self.stay())
        self.assertEqual([n[0] for n in self.notes], ["preheat_orphan"])
        self.modes.fail = None
        self.tick(ts(12, 2, 2))
        self.assertIsNone(self.stay())
        self.assertEqual(self.cmds(), ["preheat", "cancel"])

    def test_cancelled_stay_leaves_foreign_operation(self):
        self._preheated()
        self.modes.active = {"id": "manual", "kind": "preheat", "status": "scheduled",
                             "arrival": ts(12, 3, 16)}
        self._cancel(12, 2, 1)
        self.assertEqual(self.cmds(), ["preheat"])

    def test_adopted_preheat_is_not_cancelled(self):
        self.modes.active = {"id": "manual", "kind": "preheat", "status": "scheduled",
                             "arrival": ts(12, 3, 16)}
        self.add(arrival=ts(12, 3, 16), checkout=ts(12, 5, 11))
        self.tick(ts(12, 2))
        self._cancel(12, 2, 1)
        self.assertEqual(self.modes.cmds, [])
        self.assertIsNone(self.stay())

    def test_manual_change_is_not_overridden(self):
        self._preheated()
        self.modes.active["status"] = "cancelled"       # owner cancelled it
        self.edit(arrival=ts(12, 3, 19))
        self.tick(ts(12, 2, 1))
        self.assertEqual(self.cmds(), ["preheat"])
        self.assertEqual(self.stay()["modes"]["preheat"]["result"], "overridden")
        self.tick(ts(12, 2, 2))
        self.assertEqual(len(self.modes.cmds), 1)


if __name__ == "__main__":
    unittest.main()
