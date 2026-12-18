import unittest
from datetime import datetime, time, timedelta, timezone
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from bdh_sdk import INFO, ON, WARN, Reading, Stay
from stays import assistant, availability, card, homepage, store

REAL_FOLLOW = assistant.follow


def setUpModule():
    # Stay lookups elsewhere in these tests mustn't touch the assistant switch
    # or publish the availability calendar from a background thread.
    for p in (patch.object(assistant, "follow"),
              patch.object(availability, "publish_async"),
              patch.object(availability, "maybe_publish_async")):
        p.start()
        unittest.addModuleCleanup(p.stop)


LODGE = timezone(timedelta(hours=-7))


def _state(state, **attrs):
    return {"entity_id": "sensor.bdl_stay_current", "state": state, "attributes": attrs}


@patch("stays.homepage.get_entity_state")
class CurrentStayTests(SimpleTestCase):
    def test_stay_in_progress(self, get):
        get.return_value = _state(
            "The Smiths", guest="The Smiths", pin="1234",
            arrival="2026-11-07T16:00:00-07:00", checkout="2026-11-09T11:00:00-07:00",
        )
        stay = homepage.current_stay()
        self.assertEqual(stay, Stay(
            "The Smiths",
            datetime(2026, 11, 7, 16, tzinfo=LODGE),
            datetime(2026, 11, 9, 11, tzinfo=LODGE),
        ))
        get.assert_called_once_with("sensor.bdl_stay_current")

    def test_no_stay(self, get):
        get.return_value = _state("none", guest=None, arrival=None, checkout=None)
        self.assertIsNone(homepage.current_stay())

    def test_unreadable_sensor_raises_so_hub_keeps_last_stay(self, get):
        from bdh_sdk.ha import HAError

        for value in (None, MagicMock(), _state("unavailable"), _state("unknown")):
            get.return_value = value
            with self.subTest(value), self.assertRaises(RuntimeError), \
                    patch("stays.homepage.get_all_states", side_effect=HAError("down")):
                homepage.current_stay()

    def test_missing_sensor_is_no_stay(self, get):
        # No bdl_stays on this hub: Home Assistant answers, without the sensor.
        get.return_value = None
        for states in ([], [{"entity_id": "sensor.other", "state": "1"}]):
            with self.subTest(states), \
                    patch("stays.homepage.get_all_states", return_value=states):
                self.assertIsNone(homepage.current_stay())
        with patch("stays.homepage.get_all_states",
                   return_value=[_state("unavailable")]), self.assertRaises(RuntimeError):
            homepage.current_stay()

    def test_bad_or_naive_dates_are_dropped(self, get):
        get.return_value = _state("Jo", arrival="soon", checkout="2026-11-09T11:00:00")
        self.assertEqual(homepage.current_stay(), Stay("Jo"))

    @override_settings(BDH_STAYS_ENTITY="sensor.other_stay")
    def test_entity_is_configurable(self, get):
        get.return_value = _state("none")
        homepage.current_stay()
        get.assert_called_once_with("sensor.other_stay")

    def test_owner_visit(self, get):
        get.return_value = _state("Owner visit", guest="Owner visit", owner=True)
        self.assertEqual(homepage.current_stay(), Stay("Owner visit", admin=True))


def _states(**overrides):
    base = {
        "sensor.bdl_stay_current": ("none", {}),
        "sensor.bdl_stay_next": ("none", {}),
        "sensor.bdl_modes_status": ("done", {"kind": "vacation", "issues": []}),
        "input_select.bdl_occupancy": ("away", {}),
        "sensor.hot_tub_current_temperature": ("38.6", {"unit_of_measurement": "°C"}),
        "sensor.main_floor_temperature": ("57.2", {"unit_of_measurement": "°F"}),
        "sensor.kitchen_bdl_temperature": ("18", {"unit_of_measurement": "°C"}),
        "sensor.outside_temperature": ("-5", {"unit_of_measurement": "°C"}),
    }
    base.update(overrides)
    return [{"entity_id": e, "state": s, "attributes": a} for e, (s, a) in base.items()]


def _stay_source(value):
    """Pins stay_source for the hook and the card in tests parametrised by
    source (a value saved on the hub's Settings page wins over
    override_settings)."""
    def setting(app_id, key, default=None, **_kw):
        return value if key == "stay_source" else default
    return patch("stays.homepage.app_setting", side_effect=setting)


@patch("stays.card.get_all_states")
class LodgeCardTests(SimpleTestCase):
    # The hub runs in UTC; times are shown in the stay's own offset.
    def _soon(self, **delta):
        return (datetime.now(LODGE) + timedelta(**delta)).isoformat()

    def _tomorrow_4pm(self):
        return datetime.combine(datetime.now(LODGE).date() + timedelta(days=1), time(16),
                                tzinfo=LODGE).isoformat()

    def test_vacation_mode_with_next_arrival_and_readings(self, get):
        get.return_value = _states(**{"sensor.bdl_stay_next": (
            "The Smiths", {"guest": "The Smiths", "arrival": "2027-01-04T16:00:00-07:00"})})
        c = card.lodge_card()
        self.assertEqual(c.title, "Vacation mode")
        self.assertEqual(c.detail, "Next: The Smiths, Mon Jan 4, 4 PM")
        # The main floor thermostat (57.2 F), not the in-floor sensors.
        self.assertEqual(c.readings, (Reading("Inside", 14.0, "C"),
                                      Reading("Hot tub", 38.6, "C")))
        self.assertEqual((c.alerts, c.level, c.url_name), ((), INFO, "vacation_mode"))

    def test_unreadable_thermostat_leaves_out_inside(self, get):
        get.return_value = _states(**{"sensor.main_floor_temperature": ("unavailable", {})})
        self.assertEqual(card.lodge_card().readings, (Reading("Hot tub", 38.6, "C"),))

    def test_lodge_empty_without_stays(self, get):
        get.return_value = _states(**{"input_select.bdl_occupancy": ("home", {})})
        c = card.lodge_card()
        self.assertEqual((c.title, c.detail), ("Lodge empty", "No upcoming stays"))

    def test_preheating(self, get):
        get.return_value = _states(**{
            "input_select.bdl_occupancy": ("preheat", {}),
            "sensor.bdl_stay_next": ("Owner visit", {
                "guest": "Owner visit", "owner": True, "arrival": self._tomorrow_4pm()}),
        })
        c = card.lodge_card()
        self.assertEqual((c.title, c.level), ("Preheating for your visit", ON))
        self.assertEqual(c.detail, "Ready tomorrow, 4 PM")

    def test_guest_and_owner_stays(self, get):
        checkout = self._soon(minutes=1)
        get.return_value = _states(**{"sensor.bdl_stay_current": (
            "The Smiths", {"guest": "The Smiths", "checkout": checkout})})
        c = card.lodge_card()
        self.assertEqual(c.title, "Welcome, The Smiths")
        self.assertTrue(c.detail.startswith("Checkout "), c.detail)

        get.return_value = _states(**{"sensor.bdl_stay_current": (
            "Owner visit", {"guest": "Owner visit", "owner": True, "checkout": checkout})})
        c = card.lodge_card()
        self.assertEqual(c.title, "Welcome back")
        self.assertTrue(c.detail.startswith("Leaving "), c.detail)

    def test_admin_stay_next_is_your_visit(self, get):
        get.return_value = _states(**{
            "input_select.bdl_occupancy": ("home", {}),
            "sensor.bdl_stay_next": ("Stefan", {
                "guest": "Stefan", "owner": True, "arrival": self._tomorrow_4pm()}),
        })
        c = card.lodge_card()
        self.assertEqual((c.title, c.detail), ("Lodge empty", "Next: your visit, tomorrow, 4 PM"))

    def test_home_card_never_says_admin_stay_or_owner(self, get):
        # The card is on the kiosk home screen: the internal words for an
        # admin stay must not reach it in any state.
        import itertools
        stays = [("none", {}),
                 ("Smiths", {"guest": "Smiths", "arrival": self._tomorrow_4pm(),
                             "checkout": self._soon(days=2)}),
                 ("Stefan", {"guest": "Stefan", "owner": True, "arrival": self._tomorrow_4pm(),
                             "checkout": self._soon(days=2)})]
        for cur, nxt, occ in itertools.product(stays, stays, ("home", "away", "preheat")):
            get.return_value = _states(**{"sensor.bdl_stay_current": cur,
                                          "sensor.bdl_stay_next": nxt,
                                          "input_select.bdl_occupancy": (occ, {})})
            c = card.lodge_card()
            text = " ".join([c.title, c.detail, *c.alerts]).lower()
            with self.subTest(cur=cur[0], next=nxt[0], occupancy=occ):
                self.assertNotIn("admin stay", text)
                self.assertNotIn("owner", text)

    def test_unresolved_mode_issues_are_alerts(self, get):
        get.return_value = _states(**{"sensor.bdl_modes_status": (
            "failed", {"issues": ["Living room fireplace off"]})})
        c = card.lodge_card()
        self.assertEqual(c.alerts, ("Living room fireplace off: didn't complete",))
        self.assertEqual(c.level, WARN)


class HubGuestModeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    @patch("stays.homepage.get_entity_state")
    def test_hub_is_in_guest_mode_during_a_stay(self, get):
        checkout = (datetime.now(LODGE) + timedelta(days=1)).isoformat()
        get.return_value = _state("The Smiths", guest="The Smiths", checkout=checkout)
        status = self.client.get("/hub/api/status/").json()
        self.assertEqual(status["mode"], "guest")
        self.assertTrue(status["stay"])

        cache.clear()
        get.return_value = _state("none")
        status = self.client.get("/hub/api/status/").json()
        # Between stays the screens are still guests; the stay is what changes.
        self.assertEqual((status["mode"], status["stay"]), ("guest", ""))

    @patch("stays.homepage.get_entity_state")
    def test_admin_stay_leaves_the_screens_in_guest_mode(self, get):
        # An admin stay never signs a browser in by itself: only the hub's
        # wall-screen rule does that, for enrolled screens (StayIdContractTests).
        checkout = (datetime.now(LODGE) + timedelta(days=1)).isoformat()
        get.return_value = _state("Admin stay", guest="Admin stay", owner=True, checkout=checkout)
        status = self.client.get("/hub/api/status/").json()
        self.assertEqual(status["mode"], "guest")
        self.assertTrue(status["stay"])


class ManifestTests(SimpleTestCase):
    def test_hub_api_2_manifest(self):
        from stays.plugin import spec
        m = spec.manifest()
        self.assertEqual(m["api_version"], 2)
        self.assertEqual((m["network"], m["lifecycle"], m["memory_mb"]), ("lan", "always", 96))
        self.assertIn("alerts", spec.permissions)
        self.assertEqual((spec.stay, spec.card),
                         ("stays.homepage.current_stay", "stays.card.lodge_card"))

    def test_permissions_cover_the_default_entities(self):
        from fnmatch import fnmatchcase

        from stays.plugin import spec
        globs = [p.split(":", 1)[1] for p in spec.permissions if p.startswith("ha.read:")]
        for entity_id in [homepage.DEFAULT_ENTITY, *(
                v for k, v in card.DEFAULTS.items() if k.endswith("_entity"))]:
            with self.subTest(entity_id):
                self.assertTrue(any(fnmatchcase(entity_id, g) for g in globs))


class BrokerTests(SimpleTestCase):
    """In its container the app reads Home Assistant through the hub's broker."""

    def setUp(self):
        from bdh_sdk import settings
        from bdh_sdk.testing import FakeBroker

        saved = settings._store
        self.broker = FakeBroker(install=True, app_id="stays")
        self.broker.start()
        self.addCleanup(settings.set_store, saved)
        self.addCleanup(self.broker.stop)

    def test_stay_from_broker(self):
        self.broker.on("ha.get_entity_state", lambda p: _state(
            "The Smiths", guest="The Smiths", checkout="2026-11-09T11:00:00-07:00"))
        stay = homepage.current_stay()
        self.assertEqual(stay.guest, "The Smiths")
        self.assertEqual(stay.checkout, datetime(2026, 11, 9, 11, tzinfo=LODGE))
        self.assertEqual(self.broker.ops("ha.get_entity_state")[0]["entity_id"],
                         "sensor.bdl_stay_current")

    def test_entity_setting_from_hub(self):
        self.broker.settings[("stays", "entity")] = "sensor.bdl_stay_other"
        self.broker.on("ha.get_entity_state", lambda p: _state("none"))
        self.assertIsNone(homepage.current_stay())
        self.assertEqual(self.broker.ops("ha.get_entity_state")[0]["entity_id"],
                         "sensor.bdl_stay_other")

    def test_broker_refusal_keeps_last_stay(self):
        self.broker.grants = ["settings.*"]
        with self.assertRaises(Exception):
            homepage.current_stay()

    def test_missing_sensor_through_broker_is_no_stay(self):
        self.broker.on("ha.get_entity_state", lambda p: None)
        self.broker.on("ha.get_all_states", lambda p: [])
        self.assertIsNone(homepage.current_stay())

    def test_card_from_broker(self):
        self.broker.on("ha.get_all_states", lambda p: _states(**{
            "input_select.bdl_occupancy": ("home", {})}))
        c = card.lodge_card()
        self.assertEqual((c.title, c.detail), ("Lodge empty", "No upcoming stays"))


class AssistantOnEachStayTests(SimpleTestCase):
    """A new stay turns the hub's voice assistant switch back on (once)."""

    def setUp(self):
        from bdh_sdk import settings
        from bdh_sdk.testing import FakeBroker

        from stays import assistant
        from stays.plugin import spec

        saved = settings._store
        self.broker = FakeBroker.for_plugin(spec, install=True)
        self.broker.start()
        self.addCleanup(settings.set_store, saved)
        self.addCleanup(self.broker.stop)
        self.broker.assistant = {"enabled": False, "changed_at": None, "source": "screen",
                                 "reason": ""}
        self.assistant = assistant
        patcher = patch.object(assistant, "_seen", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sets(self):
        return self.broker.ops("assistant.set")

    def test_first_run_only_remembers_the_stay(self):
        self.assertFalse(self.assistant.handle("abc"))
        self.assertEqual(self.sets(), [])
        self.assertFalse(self.broker.assistant["enabled"])

    def test_new_stay_turns_it_on_once(self):
        self.assistant.handle("")  # between stays
        self.assertTrue(self.assistant.handle("abc"))
        self.assertFalse(self.assistant.handle("abc"))
        self.assertEqual(self.sets(), [{"enabled": True, "reason": "new stay"}])
        self.assertTrue(self.broker.assistant["enabled"])
        self.assertEqual(self.broker.assistant["source"], "app:stays")

    def test_stay_ending_leaves_it_alone(self):
        self.assistant.handle("abc")
        self.assertFalse(self.assistant.handle(""))
        self.assertEqual(self.sets(), [])

    def test_setting_off(self):
        self.broker.settings[("stays", "assistant_on_each_stay")] = False
        self.assistant.handle("")
        self.assertFalse(self.assistant.handle("abc"))
        self.assertEqual(self.sets(), [])

    def test_without_permission_it_tries_again_next_start(self):
        from bdh_sdk import rpc

        self.broker.permissions = [p for p in self.broker.permissions if p != "assistant.control"]
        self.assistant.handle("")
        with self.assertRaises(rpc.BrokerError):
            self.assistant.handle("abc")
        self.assertFalse(self.broker.assistant["enabled"])
        self.broker.permissions.append("assistant.control")
        self.assertTrue(self.assistant.handle("abc"))

    def test_no_guest_name_is_stored(self):
        self.assistant.handle(self.assistant.stay_key(Stay("The Smiths")))
        stored = [p for p in self.broker.ops("state.set")]
        self.assertNotIn("Smiths", repr(stored))

    def test_stay_lookup_follows_the_stay_and_never_breaks(self):
        from time import sleep

        self.broker.on("ha.get_entity_state", lambda p: _state(
            "The Smiths", guest="The Smiths", arrival="2026-11-07T16:00:00-07:00"))
        with patch.object(self.assistant, "follow", REAL_FOLLOW), \
                patch.object(self.assistant, "handle", side_effect=RuntimeError("boom")) as handle, \
                self.assertLogs("stays.assistant", "ERROR") as logs:
            self.assertEqual(homepage.current_stay().guest, "The Smiths")
            for _ in range(250):
                if logs.output:
                    break
                sleep(0.02)
            homepage.current_stay()  # same stay: no second check
        handle.assert_called_once_with(
            self.assistant.stay_key(Stay("The Smiths", datetime(2026, 11, 7, 16, tzinfo=LODGE))))


# ---- Stays 3.0: the app's own stays -----------------------------------------

from types import SimpleNamespace  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from stays.models import Booking  # noqa: E402

VANCOUVER = ZoneInfo("America/Vancouver")
REAL_MAYBE_PUBLISH = availability.maybe_publish_async


def _at(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=VANCOUVER)


class StoreTests(TestCase):
    def test_saves_a_stay_with_a_permanent_id(self):
        b = store.save("  The   Smiths ", _at(2026, 12, 18, 16), _at(2026, 12, 20, 11))
        self.assertEqual(b.guest, "The Smiths")
        stay_id = b.id
        b = store.save("The Smith family", _at(2026, 12, 19, 16), _at(2026, 12, 21, 11), booking=b)
        self.assertEqual(Booking.objects.get().id, stay_id)

    def test_rejects_bad_stays(self):
        cases = {
            "blank guest": ("  ", _at(2026, 12, 18, 16), _at(2026, 12, 20, 11)),
            "checkout before arrival": ("Jo", _at(2026, 12, 20, 11), _at(2026, 12, 18, 16)),
            "zero length": ("Jo", _at(2026, 12, 20, 11), _at(2026, 12, 20, 11)),
            "too long": ("Jo", _at(2026, 1, 1, 16), _at(2026, 6, 1, 11)),
            "long name": ("J" * 101, _at(2026, 12, 18, 16), _at(2026, 12, 20, 11)),
        }
        for name, args in cases.items():
            with self.subTest(name), self.assertRaises(store.Invalid):
                store.save(*args)
        self.assertFalse(Booking.objects.exists())

    def test_naive_times_are_a_bug_not_a_user_error(self):
        with self.assertRaises(ValueError):
            store.save("Jo", datetime(2026, 12, 18, 16), datetime(2026, 12, 20, 11))

    def test_stays_cannot_overlap_but_can_be_back_to_back(self):
        store.save("Smiths", _at(2026, 12, 18, 16), _at(2026, 12, 20, 11))
        for arrival, checkout in [
            (_at(2026, 12, 19, 16), _at(2026, 12, 22, 11)),  # starts inside
            (_at(2026, 12, 16, 16), _at(2026, 12, 18, 17)),  # ends inside
            (_at(2026, 12, 17, 16), _at(2026, 12, 23, 11)),  # covers it
            (_at(2026, 12, 18, 18), _at(2026, 12, 19, 11)),  # inside it
        ]:
            with self.subTest(arrival=arrival), self.assertRaisesRegex(store.Invalid, "Smiths"):
                store.save("Joneses", arrival, checkout)
        store.save("Joneses", _at(2026, 12, 20, 11), _at(2026, 12, 22, 11))  # same instant: fine
        store.save("Owners", _at(2026, 12, 15, 16), _at(2026, 12, 18, 16), owner=True)
        self.assertEqual(Booking.objects.count(), 3)

    def test_editing_a_stay_doesnt_clash_with_itself(self):
        b = store.save("Smiths", _at(2026, 12, 18, 16), _at(2026, 12, 20, 11))
        store.save("Smiths", _at(2026, 12, 18, 12), _at(2026, 12, 21, 11), booking=b)
        self.assertEqual(Booking.objects.get().checkout, _at(2026, 12, 21, 11))

    def test_current(self):
        b = store.save("Smiths", _at(2026, 12, 18, 16), _at(2026, 12, 20, 11))
        self.assertIsNone(store.current(_at(2026, 12, 18, 15, 59)))
        self.assertEqual(store.current(_at(2026, 12, 18, 16)), b)
        self.assertIsNone(store.current(_at(2026, 12, 20, 11)))

    @patch("stays.store.tzinfo", return_value=VANCOUVER)
    def test_lodge_time_follows_dst(self, _tz):
        from datetime import date, time as dtime
        self.assertEqual(store.lodge_time(date(2026, 7, 1), dtime(16)).utcoffset(), timedelta(0))
        self.assertEqual(store.lodge_time(date(2026, 7, 1), dtime(16)),
                         datetime(2026, 7, 1, 16, tzinfo=VANCOUVER))


@override_settings(BDH_STAYS_STAY_SOURCE="app")
@patch("stays.homepage.get_entity_state")
class AppSourceTests(TestCase):
    def test_current_stay_comes_from_the_app(self, get):
        now = datetime.now(timezone.utc)
        b = store.save("Smiths", now - timedelta(hours=2), now + timedelta(days=2), owner=True)
        stay = homepage.current_stay()
        self.assertEqual((stay.guest, stay.admin, stay.id), ("Smiths", True, str(b.id)))
        self.assertEqual(stay.checkout, b.checkout)
        get.assert_not_called()

    def test_no_stay(self, get):
        now = datetime.now(timezone.utc)
        store.save("Later", now + timedelta(days=1), now + timedelta(days=3))
        self.assertIsNone(homepage.current_stay())

    def test_key_survives_edits(self, get):
        now = datetime.now(timezone.utc)
        b = store.save("Smiths", now - timedelta(hours=2), now + timedelta(days=2))
        before = assistant.stay_key(homepage.current_stay())
        store.save("The Smith family", now - timedelta(hours=1), now + timedelta(days=3), booking=b)
        self.assertEqual(assistant.stay_key(homepage.current_stay()), before)

    def test_every_lookup_checks_the_availability_calendar(self, get):
        homepage.current_stay()
        availability.maybe_publish_async.assert_called()

    @override_settings(BDH_STAYS_STAY_SOURCE="ha_sensor")
    def test_default_source_still_reads_home_assistant(self, get):
        now = datetime.now(timezone.utc)
        store.save("Smiths", now - timedelta(hours=2), now + timedelta(days=2))
        get.return_value = _state("none")
        self.assertIsNone(homepage.current_stay())
        get.assert_called_once()

    @override_settings(BDH_STAYS_STAY_SOURCE="bogus")
    def test_unknown_source_falls_back_to_home_assistant(self, get):
        self.assertEqual(homepage.source(), homepage.SOURCE_HA)


def _b(arrival, checkout, stay_id="11111111-1111-1111-1111-111111111111"):
    return SimpleNamespace(id=stay_id, arrival=arrival, checkout=checkout)


class AvailabilityFeedTests(SimpleTestCase):
    NOW = _at(2026, 12, 10, 9)

    def build(self, bookings, horizon=90):
        return availability.build(bookings, now=self.NOW, tz=VANCOUVER, salt="s",
                                  horizon=horizon).decode()

    def test_one_free_all_day_booked_event_per_stay(self):
        ics = self.build([_b(_at(2026, 12, 18, 16), _at(2026, 12, 20, 11))])
        self.assertEqual(ics.count("BEGIN:VEVENT"), 1)
        for line in ("DTSTART;VALUE=DATE:20261218", "DTEND;VALUE=DATE:20261221",
                     "SUMMARY:Booked", "TRANSP:TRANSPARENT"):
            self.assertIn(line + "\r\n", ics)
        self.assertTrue(ics.endswith("END:VCALENDAR\r\n"))

    def test_shares_nothing_about_the_guests(self):
        stay_id = "abcdef01-2345-6789-abcd-ef0123456789"
        b = _b(_at(2026, 12, 18, 16), _at(2026, 12, 20, 11), stay_id)
        b.guest, b.notes = "Henderson family", "door code 4821"
        ics = self.build([b])
        for secret in ("Henderson", "4821", stay_id, stay_id.replace("-", "")):
            self.assertNotIn(secret, ics)
        self.assertNotIn("DESCRIPTION", ics)
        self.assertNotRegex(ics, r"DT(START|END)[^\r]*T\d{6}")  # no times either

    def test_uid_is_stable_and_salted(self):
        b = _b(_at(2026, 12, 18, 16), _at(2026, 12, 20, 11))
        self.assertEqual(availability.uid(b.id, "s"), availability.uid(b.id, "s"))
        self.assertNotEqual(availability.uid(b.id, "s"), availability.uid(b.id, "t"))

    def test_window(self):
        ics = self.build([
            _b(_at(2026, 12, 1, 16), _at(2026, 12, 9, 11), "a"),    # ended yesterday: dropped
            _b(_at(2026, 12, 8, 16), _at(2026, 12, 10, 11), "b"),   # checks out today: kept
            _b(_at(2027, 1, 9, 16), _at(2027, 1, 12, 11), "c"),     # day 30: kept
            _b(_at(2027, 1, 10, 16), _at(2027, 1, 12, 11), "d"),    # day 31: beyond horizon
        ], horizon=30)
        self.assertEqual(ics.count("BEGIN:VEVENT"), 2)
        self.assertIn(availability.uid("b", "s"), ics)
        self.assertIn(availability.uid("c", "s"), ics)

    def test_owner_visits_and_back_to_back_stays_each_get_an_event(self):
        ics = self.build([_b(_at(2026, 12, 18, 16), _at(2026, 12, 20, 11), "a"),
                          _b(_at(2026, 12, 20, 16), _at(2026, 12, 22, 11), "b")])
        self.assertEqual(ics.count("SUMMARY:Booked"), 2)

    def test_digest_ignores_dtstamp(self):
        b = [_b(_at(2026, 12, 18, 16), _at(2026, 12, 20, 11))]
        one = availability.build(b, now=self.NOW, tz=VANCOUVER, salt="s", horizon=90)
        two = availability.build(b, now=self.NOW + timedelta(minutes=5), tz=VANCOUVER, salt="s",
                                 horizon=90)
        self.assertNotEqual(one, two)
        self.assertEqual(availability.digest(one), availability.digest(two))

    @override_settings(BDH_STAYS_HORIZON_DAYS="lots")
    def test_bad_horizon_setting_uses_the_default(self):
        self.assertEqual(availability.horizon_days(), availability.DEFAULT_HORIZON)


@patch("stays.availability.shares.publish")
class AvailabilityPublishTests(TestCase):
    def test_publishes_only_on_change(self, publish):
        now = datetime.now(timezone.utc)
        self.assertTrue(availability.publish())
        self.assertFalse(availability.publish())
        b = store.save("Smiths", now + timedelta(days=3), now + timedelta(days=5))
        self.assertTrue(availability.publish())
        self.assertEqual(publish.call_args[0][0], "availability")
        self.assertIn(b"SUMMARY:Booked", publish.call_args[0][1])
        self.assertFalse(availability.publish())
        self.assertTrue(availability.publish(force=True))
        self.assertEqual(publish.call_count, 3)

    def test_failed_publish_is_retried(self, publish):
        publish.side_effect = RuntimeError("broker down")
        with self.assertRaises(RuntimeError):
            availability.publish()
        publish.side_effect = None
        self.assertTrue(availability.publish())

    def test_lookups_check_at_most_every_interval(self, publish):
        with patch.object(availability, "publish_async") as run, \
                patch.object(availability, "_last_check", None):
            REAL_MAYBE_PUBLISH()
            run.assert_called_once()
            availability._last_check = __import__("time").monotonic()
            REAL_MAYBE_PUBLISH()
            run.assert_called_once()


def _owner():
    from django.contrib.auth.models import User
    return User.objects.create_user("owner", password="pw", is_staff=True)


@patch("stays.store.tzinfo", return_value=VANCOUVER)
@patch("stays.views.tzinfo", return_value=VANCOUVER)
class StaysPageTests(TestCase):
    def setUp(self):
        from django.urls import reverse
        self.url = reverse("stays")
        availability.publish_async.reset_mock()

    def _post(self, **data):
        form = {"action": "save", "guest": "Smiths", "arrival_date": "2026-12-18",
                "arrival_time": "16:00", "checkout_date": "2026-12-20", "checkout_time": "11:00"}
        form.update(data)
        return self.client.post(self.url, {k: v for k, v in form.items() if v is not None})

    def test_only_admins(self, *_):
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self._post().status_code, 403)
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_user("guest", password="pw"))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertFalse(Booking.objects.exists())

    def test_add_edit_cancel(self, *_):
        self.client.force_login(_owner())
        page = self.client.get(self.url)
        self.assertContains(page, "Add a stay")
        self.assertContains(page, 'value="16:00"')
        r = self._post(owner="on", notes="Two dogs")
        self.assertEqual(r.status_code, 302)
        b = Booking.objects.get()
        self.assertEqual((b.arrival, b.checkout, b.owner, b.notes),
                         (_at(2026, 12, 18, 16), _at(2026, 12, 20, 11), True, "Two dogs"))
        self.assertContains(self.client.get(self.url), "Smiths")

        r = self._post(id=str(b.id), guest="The Smith family", checkout_date="2026-12-21")
        self.assertEqual(r.status_code, 302)
        b2 = Booking.objects.get()
        self.assertEqual((b2.id, b2.guest, b2.owner), (b.id, "The Smith family", False))

        r = self.client.post(self.url, {"action": "delete", "id": str(b.id)})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Booking.objects.exists())
        self.assertEqual(availability.publish_async.call_count, 3)

    def test_errors_are_shown_and_nothing_saved(self, *_):
        self.client.force_login(_owner())
        self._post()
        for data, msg in [({"guest": "Joneses", "arrival_date": "2026-12-19"}, "Overlaps Smiths"),
                          ({"arrival_date": "soon"}, "Pick the arrival date"),
                          ({"checkout_time": ""}, "Pick the checkout time"),
                          ({"guest": "Joneses", "arrival_date": "2027-01-10",
                            "checkout_date": "2027-01-10", "checkout_time": "11:00"},
                           "Checkout must be after arrival"),
                          ({"guest": "Joneses", "arrival_date": "2027-01-10",
                            "checkout_date": "2027-01-09"}, "Checkout must be after arrival")]:
            with self.subTest(msg):
                r = self._post(**data)
                self.assertContains(r, msg, status_code=400)
        self.assertEqual(Booking.objects.count(), 1)
        self.assertEqual(availability.publish_async.call_count, 1)

    def test_unknown_stay_is_404(self, *_):
        self.client.force_login(_owner())
        self.assertEqual(self._post(id="nope").status_code, 404)
        self.assertEqual(self._post(id="11111111-1111-1111-1111-111111111111").status_code, 404)

    def test_names_are_escaped(self, *_):
        self.client.force_login(_owner())
        self._post(guest="<script>x</script>")
        self.assertNotContains(self.client.get(self.url), "<script>x</script>")


class SpecTests(SimpleTestCase):
    def test_tile_share_and_settings(self):
        from stays.plugin import spec
        self.assertEqual([t.url_name for t in spec.tiles], ["stays"])
        self.assertEqual(spec.manifest()["shares"][0]["name"], availability.SHARE)
        keys = {s.key for s in spec.settings}
        self.assertTrue({"stay_source", "horizon_days", "arrival_time", "checkout_time"} <= keys)
        by_key = {s.key: s for s in spec.settings}
        # Installing must not touch doors or heat until the owners switch them on.
        self.assertEqual((by_key["pin_provider"].default, by_key["modes_provider"].default),
                         ("none", "none"))
        for key in ("access_token", "pin_blocklist", "modes_api_key"):
            self.assertEqual(by_key[key].type, "secret", key)


@patch("stays.availability.publish_async")
@patch("stays.store.tzinfo", return_value=VANCOUVER)
@patch("stays.assistant_tools.tzinfo", return_value=VANCOUVER)
class AssistantToolsTests(TestCase):
    NOW = _at(2026, 12, 1, 9)

    def run_tool(self, tool_id, **args):
        from stays import assistant_tools
        with patch("stays.assistant_tools._now", return_value=self.NOW):
            return assistant_tools.run_tool(tool_id, args)

    def test_admin_only_and_changes_ask_first(self, *_):
        from bdh_sdk import GUEST
        from stays import assistant_tools
        from stays.plugin import spec
        self.assertEqual(spec.run_tool, "stays.assistant_tools.run_tool")
        for t in assistant_tools.tools():
            with self.subTest(t.id):
                self.assertNotIn(GUEST, t.modes)
                self.assertEqual(t.confirm, not t.readonly)

    def test_list_never_says_the_pin(self, *_):
        import json
        b = store.save("Smiths", _at(2026, 12, 18, 16), _at(2026, 12, 20, 11))
        Booking.objects.filter(id=b.id).update(pin="482913")
        store.save("Old", _at(2026, 11, 20, 16), _at(2026, 11, 22, 11))
        out = self.run_tool("list_stays")
        self.assertEqual(out["today"], "2026-12-01")
        self.assertEqual([s["guest"] for s in out["stays"]], ["Smiths"])
        self.assertEqual(out["stays"][0]["id"], str(b.id))
        self.assertNotIn("482913", json.dumps(out))

    def test_add_uses_usual_times_and_page_rules(self, *_):
        from bdh_sdk.tools import ToolError
        out = self.run_tool("add_stay", guest="Smiths", arrival_date="2026-12-18",
                            checkout_date="2026-12-20")
        b = Booking.objects.get()
        self.assertEqual((b.arrival, b.checkout), (_at(2026, 12, 18, 16), _at(2026, 12, 20, 11)))
        self.assertIn("2 nights", out)
        for args in [
            {"guest": "Joneses", "arrival_date": "2026-12-19", "checkout_date": "2026-12-21"},  # overlap
            {"guest": "Jo", "arrival_date": "Dec 22", "checkout_date": "2026-12-24"},
            {"guest": "Jo", "arrival_date": "2026-12-22", "checkout_date": "2026-12-24",
             "arrival_time": "4pm"},
            {"guest": "Jo", "arrival_date": "2026-11-02", "checkout_date": "2026-11-04"},  # past
        ]:
            with self.subTest(args), self.assertRaises(ToolError):
                self.run_tool("add_stay", **args)
        self.assertEqual(Booking.objects.count(), 1)

    def test_cancel(self, *_):
        from bdh_sdk.tools import ToolError
        b = store.save("Smiths", _at(2026, 12, 18, 16), _at(2026, 12, 20, 11))
        old = store.save("Old", _at(2026, 11, 20, 16), _at(2026, 11, 22, 11))
        for bad in ("nope", str(old.id), "00000000-0000-0000-0000-000000000000"):
            with self.subTest(bad), self.assertRaises(ToolError):
                self.run_tool("cancel_stay", stay_id=bad)
        self.assertIn("Smiths", self.run_tool("cancel_stay", stay_id=str(b.id)))
        self.assertFalse(Booking.objects.filter(id=b.id).exists())

    def test_the_model_never_sees_owner(self, *_):
        # Schemas and results go to the model and into the voice history
        # page, so the internal field name must not leak into either.
        import json
        from stays import assistant_tools
        store.save("Stefan", _at(2026, 12, 18, 16), _at(2026, 12, 20, 11), owner=True)
        store.save("Smiths", _at(2026, 12, 21, 16), _at(2026, 12, 23, 11), notes="Two dogs")
        for t in assistant_tools.tools():
            with self.subTest(t.id):
                self.assertNotIn("owner", json.dumps(t.params).lower())
        out = self.run_tool("list_stays")
        self.assertNotIn("owner", json.dumps(out).lower())
        self.assertEqual([s["admin_stay"] for s in out["stays"]], [True, False])
        self.assertIn("Two dogs", json.dumps(out))   # notes do reach the assistant...
        add = next(t for t in assistant_tools.tools() if t.id == "add_stay")
        self.assertIn("list_stays", add.params["properties"]["notes"]["description"])  # ...and say so

    def test_add_admin_stay(self, *_):
        self.run_tool("add_stay", guest="Stefan", arrival_date="2026-12-18",
                      checkout_date="2026-12-20", admin_stay=True)
        self.run_tool("add_stay", guest="Smiths", arrival_date="2026-12-21",
                      checkout_date="2026-12-23")
        self.assertEqual(dict(Booking.objects.values_list("guest", "owner")),
                         {"Stefan": True, "Smiths": False})

# ------------------------------------------------------- door PINs and heat
from stays import engine, worker  # noqa: E402
from stays.test_engine import FakeAccess, FakeModes  # noqa: E402


def _settings(**values):
    return patch("stays.worker.app_setting",
                 side_effect=lambda app, key, default=None: values.get(key, default))


PINS_ON = {"pin_provider": "unifi_access"}


class EngineDbTests(TestCase):
    """The engine on real bookings (the Django side of engine.py)."""

    def setUp(self):
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.b = store.save("Hendersons", self.now + timedelta(days=3),
                            self.now + timedelta(days=5))
        self.access = FakeAccess()
        alerts = patch("stays.worker.alerts")
        self.alerts = alerts.start()
        self.addCleanup(alerts.stop)
        phone = patch("stays.worker.phone")
        self.phone = phone.start()
        self.addCleanup(phone.stop)

    def test_phone_failure_does_not_stop_the_engine(self):
        self.phone.phone.side_effect = RuntimeError("broker down")
        self.access.fail["create"] = AccessError("POST /visitors: HTTP 500", code="HTTP_500")
        self.tick()
        self.assertEqual(self.alerts.push.call_count, 1)
        self.assertEqual(Booking.objects.get().alerted, ["access"])

    def tick(self, at=None, modes=None):
        at = (at or self.now).timestamp()
        return worker.make_engine(self.access, modes, clock=lambda: at).tick()

    def test_idle_without_providers(self):
        cancelled = store.save("Gone", self.now + timedelta(days=9), self.now + timedelta(days=10))
        Booking.all_objects.filter(id=cancelled.id).update(cancelled=self.now)
        with _settings(), patch("stays.access.UnifiAccessClient") as access, \
                patch("stays.bdl_modes.BdlModesClient") as modes:
            self.assertFalse(worker.tick())
        access.assert_not_called()
        modes.assert_not_called()
        self.assertFalse(Booking.all_objects.filter(id=cancelled.id).exists())
        b = Booking.objects.get()
        self.assertEqual((b.pin, b.access_status, b.modes), ("", "", {}))

    def test_visitor_and_pin_are_kept_on_the_booking(self):
        self.assertTrue(self.tick())
        b = Booking.objects.get()
        self.assertRegex(b.pin, r"^\d{4}$")
        self.assertEqual((b.pin_source, b.access_status, b.access_visitor_id),
                         ("auto", "active", "v1"))
        self.assertEqual(self.access.visitors["v1"]["pin"], b.pin)
        self.tick()                                     # restart-safe: nothing new
        self.assertEqual(self.access.calls, ["find", "create", "pin"])
        self.assertEqual(Booking.objects.get().pin, b.pin)

    def test_editing_a_stay_keeps_engine_fields(self):
        self.tick()
        b = Booking.objects.get()
        store.save("The Hendersons", b.arrival, b.checkout + timedelta(days=1), booking=b)
        self.tick()
        b2 = Booking.objects.get()
        self.assertEqual((b2.pin, b2.access_visitor_id), (b.pin, "v1"))
        self.assertEqual(self.access.visitors["v1"]["first"], "The Hendersons")

    def test_cancel_removes_the_visitor_before_the_stay_goes(self):
        self.tick()
        with _settings(**PINS_ON):
            store.cancel(self.b)
        self.assertFalse(Booking.objects.exists())      # hidden at once
        self.assertEqual(Booking.all_objects.count(), 1)
        self.assertIsNone(store.current(self.now + timedelta(days=4)))
        self.assertNotIn(b"VEVENT", availability.feed(self.now))
        self.tick()
        self.assertEqual(self.access.visitors, {})
        self.assertEqual(Booking.all_objects.count(), 0)

    def test_cancel_with_providers_off_deletes_at_once(self):
        with _settings():
            store.cancel(self.b)
        self.assertEqual(Booking.all_objects.count(), 0)

    def test_cancel_without_a_visitor_goes_on_the_next_tick(self):
        with _settings(**PINS_ON):
            store.cancel(self.b)                        # a tick may be creating one
        self.assertFalse(Booking.objects.exists())
        self.tick()
        self.assertEqual(self.access.calls, [])
        self.assertEqual(Booking.all_objects.count(), 0)

    def test_cancelled_stay_is_not_the_current_stay(self):
        b = store.save("Here now", self.now - timedelta(hours=2), self.now + timedelta(hours=2))
        Booking.all_objects.filter(id=b.id).update(cancelled=self.now)
        with _settings(stay_source="app"), patch("stays.homepage.app_setting",
                                                 return_value="app"):
            self.assertIsNone(homepage.current_stay())

    def test_withdraws_preheat_of_a_cancelled_stay(self):
        modes = FakeModes()
        b = store.save("Soon", self.now + timedelta(hours=10), self.now + timedelta(hours=30))
        Booking.objects.filter(id=self.b.id).delete()
        self.access = None
        self.tick(modes=modes)
        self.assertEqual([c for c, _ in modes.cmds], ["preheat"])
        self.assertTrue(Booking.objects.get(id=b.id).modes["preheat"]["owned"])
        with _settings(modes_provider="bdl_modes"):
            store.cancel(b)
        self.assertEqual(Booking.all_objects.count(), 1)
        self.tick(modes=modes)
        self.assertEqual([c for c, _ in modes.cmds], ["preheat", "cancel"])
        self.assertEqual(Booking.all_objects.count(), 0)

    def test_failures_alert_admins_once_until_recovered(self):
        self.access.fail["create"] = AccessError("POST /visitors: HTTP 500", code="HTTP_500")
        self.tick()
        self.tick()
        self.assertEqual(self.alerts.push.call_count, 1)
        self.assertEqual(self.phone.phone.call_count, 1)
        self.assertEqual(self.phone.phone.call_args.kwargs["key"], f"access:{self.b.id}")
        alert = self.alerts.Alert.call_args.kwargs
        self.assertTrue(alert["admins_only"])
        self.assertEqual((alert["key"], alert["embed_url"]), (f"access:{self.b.id}", "/stays/"))
        b = Booking.objects.get()
        self.assertEqual((b.access_status, b.alerted), ("error", ["access"]))
        self.assertIn("HTTP 500", b.last_error)
        self.access.fail.clear()
        self.tick()
        self.alerts.dismiss.assert_called_once_with("stays", f"access:{self.b.id}")
        self.assertEqual(Booking.objects.get().last_error, "")

    def test_clients_come_from_the_settings(self):
        with _settings(), patch("stays.worker.secrets.get", return_value="x"):
            self.assertIsNone(worker.access_client())
            self.assertIsNone(worker.modes_client())
        with _settings(**PINS_ON, modes_provider="bdl_modes", modes_url="http://m/api"), \
                patch("stays.worker.secrets.get", return_value="key"):
            self.assertEqual(worker.access_client().door_names, ["Front Door", "Ski Room"])
            self.assertEqual(worker.modes_client().url, "http://m/api")
        with _settings(**PINS_ON), patch("stays.worker.secrets.get", return_value=""):
            self.assertIsNone(worker.access_client())   # no token: off

    def test_engine_thread_only_in_the_server(self):
        self.assertFalse(worker.should_start(["manage.py", "test"]))
        self.assertTrue(worker.should_start(["/x/bdh_sdk/runtime/__main__.py"]))
        with patch.dict("os.environ", {"BDH_STAYS_ENGINE": "off"}):
            self.assertFalse(worker.should_start(["/x/bdh_sdk/runtime/__main__.py"]))


class EngineLockTests(TransactionTestCase):
    """Ticks never hold the lock across Access/bdl_modes calls."""

    setUp = EngineDbTests.setUp
    tick = EngineDbTests.tick

    def test_page_pin_action_does_not_wait_on_a_slow_tick(self):
        import threading

        entered, release = threading.Event(), threading.Event()
        access = self.access

        def slow_find(keyword, marker):
            entered.set()
            release.wait(10)                            # Access console hanging
            return None

        access.find_visitor = slow_find
        at = self.now.timestamp()
        results = []

        def run_tick():
            from django.db import connection
            try:
                results.append(worker.make_engine(access, None, clock=lambda: at).tick())
            finally:
                connection.close()

        t = threading.Thread(target=run_tick)
        t.start()
        try:
            self.assertTrue(entered.wait(5))
            done = threading.Event()

            def page():
                from django.db import connection
                try:
                    worker.make_engine().set_pin(str(self.b.id), "97531")
                    done.set()
                finally:
                    connection.close()

            p = threading.Thread(target=page)
            p.start()
            p.join(3)
            self.assertTrue(done.is_set(), "set_pin waited on the tick")
        finally:
            release.set()
            t.join(10)
        self.assertEqual(results, [True])
        b = Booking.objects.get()
        # The tick generated a PIN before the page set one: the page's wins.
        self.assertEqual((b.pin, b.pin_source, b.access_visitor_id), ("97531", "manual", "v1"))
        self.tick()
        self.assertEqual(self.access.visitors["v1"]["pin"], "97531")


from stays.access import AccessError  # noqa: E402


@patch("stays.store.tzinfo", return_value=VANCOUVER)
@patch("stays.views.tzinfo", return_value=VANCOUVER)
class StaysPagePinTests(TestCase):
    def setUp(self):
        from django.urls import reverse
        self.url = reverse("stays")
        now = datetime.now(timezone.utc)
        self.b = store.save("Smiths", now + timedelta(days=3), now + timedelta(days=5))
        Booking.objects.filter(id=self.b.id).update(pin="4826", access_status="active")
        self.settings = _settings(**PINS_ON)
        self.settings.start()
        self.addCleanup(self.settings.stop)

    def _pin(self, action, **data):
        return self.client.post(self.url, {"action": action, "id": str(self.b.id), **data})

    def test_only_admins(self, *_):
        self.assertEqual(self._pin("regenerate_pin").status_code, 403)
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_user("guest", password="pw"))
        self.assertEqual(self._pin("set_pin", pin="9753").status_code, 403)
        self.assertEqual(Booking.objects.get().pin, "4826")

    def test_pin_is_masked_with_a_reveal(self, *_):
        self.client.force_login(_owner())
        page = self.client.get(self.url).content.decode()
        self.assertIn("•••• Show", page)
        self.assertIn('<span class="code">4826</span>', page)
        self.assertIn("Set in UniFi Access", page)

    def test_set_regenerate_and_clear(self, *_):
        self.client.force_login(_owner())
        with patch("stays.worker.poke") as poke:
            self.assertEqual(self._pin("set_pin", pin="9753").status_code, 302)
            poke.assert_called()
        b = Booking.objects.get()
        self.assertEqual((b.pin, b.pin_source), ("9753", "manual"))
        self.assertEqual(self._pin("regenerate_pin").status_code, 302)
        b = Booking.objects.get()
        self.assertEqual(b.pin_source, "auto")
        self.assertNotIn(b.pin, ("9753", "4826"))
        self._pin("set_pin", pin="9753")
        self._pin("set_pin", pin="")
        b = Booking.objects.get()
        self.assertEqual(b.pin_source, "auto")
        self.assertRegex(b.pin, r"^\d{4}$")

    def test_invalid_pins_are_shown_not_saved(self, *_):
        self.client.force_login(_owner())
        for pin, msg in (("1234", "too easy"), ("12", "4–8 digits")):
            with self.subTest(pin):
                self.assertContains(self._pin("set_pin", pin=pin), msg, status_code=400)
        with patch("stays.worker.secrets.get", return_value="2580"):
            self.assertContains(self._pin("set_pin", pin="2580"), "reserved", status_code=400)
        self.assertEqual(Booking.objects.get().pin, "4826")

    def test_owner_visits_and_pins_off_have_no_pin_controls(self, *_):
        self.client.force_login(_owner())
        Booking.objects.update(owner=True)
        self.assertNotContains(self.client.get(self.url), "Door PIN")
        self.assertContains(self._pin("regenerate_pin"), "Admin stays", status_code=400)
        Booking.objects.update(owner=False)
        self.settings.stop()
        with _settings():
            self.assertNotContains(self.client.get(self.url), "Door PIN")
            self.assertContains(self._pin("regenerate_pin"), "Door PINs are off",
                                status_code=400)
        self.settings.start()

    def test_pin_never_in_the_hook_or_the_share(self, *_):
        # Invariance: with the clock, the stay id and the share's salt fixed,
        # the hook and the share are byte-for-byte the same whatever the PIN,
        # so no field (UID and DTSTAMP included) can depend on it. Then, the
        # output being fixed, a plain search for each PIN is deterministic.
        import uuid
        now = datetime(2026, 12, 17, 23, 5, 7, tzinfo=timezone.utc)
        Booking.all_objects.all().delete()
        b = Booking.objects.create(
            id=uuid.UUID("0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"), guest="Smiths",
            arrival=now - timedelta(hours=1), checkout=now + timedelta(days=2),
            access_status="active")

        def render(pin):
            Booking.objects.filter(id=b.id).update(pin=pin)
            with patch("stays.homepage.app_setting", return_value="app"), \
                    patch("stays.store._now", return_value=now), \
                    patch("stays.availability._salt", return_value="fixed-salt"), \
                    patch("stays.availability.tzinfo", return_value=VANCOUVER):
                stay = homepage.current_stay()
                return repr(stay), availability.feed(now=now).decode()

        first, second = render("4826"), render("9753")
        self.assertEqual(first, second)
        hook, share = first
        self.assertIn("Smiths", hook)
        self.assertIn("SUMMARY:Booked", share)
        for pin in ("4826", "9753"):
            with self.subTest(pin=pin):
                self.assertNotIn(pin, hook)
                self.assertNotIn(pin, share)

# --------------------------------------------------------------- stay ids
# The hub follows admin stays (signs enrolled wall screens in as admin, and
# out at checkout) only with stable stay ids, and only while the saved
# stay_source is the one it knows has them (hub wallscreens.core).

def _valid_id(value):
    from hub.status import valid_stay_id
    return valid_stay_id(value)


def _in_progress_app(admin):
    now = datetime.now(timezone.utc)
    store.save("Smiths", now - timedelta(hours=2), now + timedelta(days=2), owner=admin)
    return None


def _in_progress_ha(admin):
    now = datetime.now(LODGE)
    return _state("Smiths", guest="Smiths", owner=admin,
                  arrival=(now - timedelta(hours=2)).isoformat(),
                  checkout=(now + timedelta(days=2)).isoformat())


# One stay in progress per source. A new source must add one here and
# declare itself in homepage.STABLE_IDS.
SOURCE_FIXTURES = {homepage.SOURCE_APP: _in_progress_app, homepage.SOURCE_HA: _in_progress_ha}


def _hub_source(value):
    from hub_settings.models import AppSetting
    AppSetting.objects.update_or_create(app_id="stays", key="stay_source",
                                        defaults={"value": value})


class StayIdDeclarationTests(SimpleTestCase):
    def test_every_source_declares_whether_its_ids_are_stable(self):
        from stays.plugin import spec

        choices = {value for value, _label in
                   next(s for s in spec.settings if s.key == "stay_source").choices}
        self.assertEqual(choices, set(homepage.STABLE_IDS))
        self.assertEqual(set(SOURCE_FIXTURES), set(homepage.STABLE_IDS))
        for source, stable in homepage.STABLE_IDS.items():
            with self.subTest(source):
                self.assertIs(type(stable), bool)

    def test_hub_follows_exactly_the_sources_with_stable_ids(self):
        from wallscreens import core

        with_ids = {s for s, stable in homepage.STABLE_IDS.items() if stable}
        self.assertEqual(with_ids, {core.STAYS_SOURCE_WITH_IDS})
        self.assertEqual(core.STAYS_SOURCE_KEY, "stay_source")
        self.assertEqual(core.STAYS_APP, "stays")


@patch("stays.homepage.get_entity_state")
class StayIdContractTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _stay(self, source, admin, get):
        get.return_value = SOURCE_FIXTURES[source](admin)
        with override_settings(BDH_STAYS_STAY_SOURCE=source):
            return homepage.current_stay()

    def test_each_source_gives_ids_as_declared(self, get):
        from hub.status import _stay_value

        for source, stable in homepage.STABLE_IDS.items():
            for admin in (False, True):
                with self.subTest(source=source, admin=admin):
                    Booking.all_objects.all().delete()
                    stay = self._stay(source, admin, get)
                    self.assertIsNotNone(stay)
                    self.assertIs(stay.admin, admin)
                    self.assertEqual(_valid_id(stay.id), stable)
                    # What the hub keeps from the hook.
                    self.assertEqual("id" in _stay_value(stay), stable)

    def test_id_survives_edits_restart_and_engine_sync(self, get):
        first = self._stay(homepage.SOURCE_APP, True, get)
        b = Booking.objects.get()
        self.assertEqual(first.id, str(b.id))
        store.save("The Smith family", b.arrival - timedelta(hours=1),
                   b.checkout + timedelta(days=1), owner=True, booking=b)
        worker.make_engine(FakeAccess(), FakeModes()).tick()     # a re-sync
        cache.clear()                                            # a restart: nothing in memory
        with override_settings(BDH_STAYS_STAY_SOURCE=homepage.SOURCE_APP):
            again = homepage.current_stay()
        self.assertEqual(again.id, first.id)
        self.assertEqual(again.guest, "The Smith family")

    def test_next_stay_gets_a_new_id(self, get):
        now = datetime.now(timezone.utc)
        a = store.save("Smiths", now - timedelta(days=1), now + timedelta(hours=1), owner=True)
        b = store.save("Joneses", now + timedelta(hours=1), now + timedelta(days=2), owner=True)
        with override_settings(BDH_STAYS_STAY_SOURCE=homepage.SOURCE_APP):
            self.assertEqual(homepage.current_stay().id, str(a.id))
            with patch("stays.store._now", return_value=now + timedelta(hours=2)):
                self.assertEqual(homepage.current_stay().id, str(b.id))
        self.assertNotEqual(a.id, b.id)


@patch("stays.homepage.get_entity_state")
class HubWallScreenStayTests(TransactionTestCase):
    """The hub's own reading of Stays (wallscreens.core.stay_now), end to end.
    Committed rows: the hub runs the stay hook on a pool thread."""

    def setUp(self):
        from hub_settings import store as hub_settings

        cache.clear()
        hub_settings.clear()
        self.addCleanup(cache.clear)
        # The stay_source saved here sits in the hub's in-process settings
        # cache; the database flush after the test doesn't clear it (no
        # signals), so without this it leaks into every later test.
        self.addCleanup(hub_settings.clear)

    def test_admin_stay_from_this_app_is_followed_with_its_id(self, get):
        from wallscreens import core

        _hub_source(homepage.SOURCE_APP)
        self.assertTrue(core.stays_installed())
        self.assertTrue(core.stay_ids_ok())
        now = datetime.now(timezone.utc)
        b = store.save("Stefan", now - timedelta(hours=2), now + timedelta(days=2), owner=True)
        kind, stay = core.stay_now()
        self.assertEqual(kind, core.ADMIN)
        self.assertEqual((stay["key"], stay["checkout"]), (str(b.id), b.checkout))
        get.assert_not_called()

    def test_guest_stay_from_this_app_signs_out_by_its_id(self, get):
        from wallscreens import core

        _hub_source(homepage.SOURCE_APP)
        now = datetime.now(timezone.utc)
        b = store.save("Smiths", now - timedelta(hours=2), now + timedelta(days=2))
        kind, stay = core.stay_now()
        self.assertEqual((kind, stay["key"]), (core.GUEST, str(b.id)))

    def test_admin_stay_from_home_assistant_is_never_followed(self, get):
        from wallscreens import core

        _hub_source(homepage.SOURCE_HA)
        self.assertFalse(core.stay_ids_ok())
        get.return_value = _in_progress_ha(True)
        kind, stay = core.stay_now()
        self.assertEqual((kind, stay["key"]), (core.NOID, ""))


class NoOwnerWordingTests(TestCase):
    """UI copy says "admin stay", never "owner" (the field name stays)."""

    WORD = "owner"

    def _visible(self, html):
        import re
        html = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
        attrs = " ".join(re.findall(r'(?:aria-label|title|placeholder|data-bdh-confirm[\w-]*)="([^"]*)"',
                                    html))
        return re.sub(r"<[^>]+>", " ", html) + " " + attrs

    def test_settings_copy(self):
        from stays.plugin import spec
        for s in spec.settings:
            text = " ".join([s.label, s.help or "", *(l for _v, l in (s.choices or ()))])
            with self.subTest(s.key):
                self.assertNotIn(self.WORD, text.lower())

    def test_messages(self):
        from stays import views
        for text in views.ACCESS_STATUS.values():
            self.assertNotIn(self.WORD, text.lower())
        for t in __import__("stays.assistant_tools", fromlist=["tools"]).tools():
            with self.subTest(t.id):
                self.assertNotIn(self.WORD, (t.title + " " + t.description).lower())

    @patch("stays.store.tzinfo", return_value=VANCOUVER)
    @patch("stays.views.tzinfo", return_value=VANCOUVER)
    def test_stays_page(self, *_):
        from django.urls import reverse
        now = datetime.now(timezone.utc)
        store.save("Stefan", now - timedelta(hours=2), now + timedelta(days=1), owner=True)
        store.save("Stefan", now - timedelta(days=5), now - timedelta(days=3), owner=True)
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_user("stefan", password="pw", is_staff=True))
        with patch("stays.homepage.app_setting", return_value="ha_sensor"):
            html = self.client.get(reverse("stays")).content.decode()
        self.assertIn("Admin stay", html)
        self.assertNotIn(self.WORD, self._visible(html).lower())

# ------------------------------------------- the card follows stay_source
# The lodge card and the ``stay`` hook must read the same stays: with
# stay_source "app" the card once still read the retired bdl_stays sensors and
# said "Lodge empty" during a booked stay. Every scenario runs for every source.

# A fixed clock for these tests (a Thursday afternoon at the lodge), so
# "today"/"tomorrow" can't flip at midnight mid-run.
CARD_NOW = datetime(2026, 12, 17, 16, 30, tzinfo=LODGE)


def _lodge_4pm(days):
    return datetime.combine(CARD_NOW.date() + timedelta(days=days), time(16), tzinfo=LODGE)


def _now_lodge(**delta):
    return CARD_NOW + timedelta(**delta)


# Each scenario: (current, next) as (guest, admin, arrival, checkout) or None,
# plus cancelled stays that must be ignored. The card's expected title/detail
# is the same for every source.
CARD_SCENARIOS = {
    "guest stay in progress": dict(
        current=("Kenzie and Charlie", False, _now_lodge(hours=-2), _lodge_4pm(5)),
        next=("Slivinski Family", False, _lodge_4pm(6), _lodge_4pm(8)),
        title="Welcome, Kenzie and Charlie", detail_start="Checkout "),
    "admin stay in progress": dict(
        current=("Kenzie and Charlie", True, _now_lodge(hours=-2), _lodge_4pm(5)),
        next=("Slivinski Family", False, _lodge_4pm(6), _lodge_4pm(8)),
        title="Welcome back", detail_start="Leaving "),
    "only a future guest stay": dict(
        current=None, next=("Slivinski Family", False, _lodge_4pm(1), _lodge_4pm(3)),
        title="Lodge empty", detail="Next: Slivinski Family, tomorrow, 4 PM"),
    "only a future admin stay": dict(
        current=None, next=("Stefan", True, _lodge_4pm(1), _lodge_4pm(3)),
        title="Lodge empty", detail="Next: your visit, tomorrow, 4 PM"),
    "no stays": dict(current=None, next=None, title="Lodge empty", detail="No upcoming stays"),
}


def _sensor(stay):
    if stay is None:
        return ("none", {})
    guest, admin, arrival, checkout = stay
    return (guest, {"guest": guest, "owner": admin, "arrival": arrival.isoformat(),
                    "checkout": checkout.isoformat()})


def _card_fixture_app(case):
    for stay in (case["current"], case["next"]):
        if stay:
            guest, admin, arrival, checkout = stay
            store.save(guest, arrival, checkout, owner=admin)
    # The retired bdl_stays sensors are gone at Sun Peaks; if they were still
    # there they must not count.
    return {"sensor.bdl_stay_current": ("Ghost", {"guest": "Ghost"}),
            "sensor.bdl_stay_next": ("Ghost", {"guest": "Ghost",
                                               "arrival": _lodge_4pm(1).isoformat()})}


def _card_fixture_ha(case):
    return {"sensor.bdl_stay_current": _sensor(case["current"]),
            "sensor.bdl_stay_next": _sensor(case["next"])}


CARD_SOURCE_FIXTURES = {homepage.SOURCE_APP: _card_fixture_app,
                        homepage.SOURCE_HA: _card_fixture_ha}


@patch("stays.card.tzinfo", return_value=LODGE)
@patch("stays.homepage.get_entity_state")
@patch("stays.card.get_all_states")
class LodgeCardSourceTests(TestCase):
    def setUp(self):
        for target in ("stays.card._now", "stays.store._now"):
            p = patch(target, return_value=CARD_NOW.astimezone(timezone.utc))
            p.start()
            self.addCleanup(p.stop)

    def _run(self, source, case, get_all, get_one, occupancy="home"):
        Booking.all_objects.all().delete()
        sensors = CARD_SOURCE_FIXTURES[source](case)
        states = _states(**sensors, **{"input_select.bdl_occupancy": (occupancy, {})})
        get_all.return_value = states
        get_one.side_effect = lambda e: next((s for s in states if s["entity_id"] == e), None)
        with _stay_source(source):
            return card.lodge_card(), homepage.current_stay()

    def test_every_source_has_a_fixture(self, *_):
        self.assertEqual(set(CARD_SOURCE_FIXTURES), set(homepage.STABLE_IDS))

    def test_card_and_stay_hook_agree_for_every_source(self, get_all, get_one, _tz):
        for source in CARD_SOURCE_FIXTURES:
            for name, case in CARD_SCENARIOS.items():
                with self.subTest(source=source, scenario=name):
                    c, stay = self._run(source, case, get_all, get_one)
                    self.assertEqual(c.title, case["title"])
                    if "detail" in case:
                        self.assertEqual(c.detail, case["detail"])
                    else:
                        self.assertTrue(c.detail.startswith(case["detail_start"]), c.detail)
                    # The hook and the card agree on whether, and who, is staying.
                    if case["current"]:
                        guest, admin = case["current"][:2]
                        self.assertIsNotNone(stay)
                        self.assertEqual((stay.guest, stay.admin), (guest, admin))
                    else:
                        self.assertIsNone(stay)

    def test_checkout_shown_in_lodge_time_for_every_source(self, get_all, get_one, _tz):
        # 11 AM at the lodge is 6 PM UTC: a UTC time on the card is a bug.
        checkout = datetime.combine(CARD_NOW.date() + timedelta(days=3), time(11), tzinfo=LODGE)
        case = dict(current=("Smiths", False, _now_lodge(hours=-2), checkout), next=None)
        for source in CARD_SOURCE_FIXTURES:
            with self.subTest(source=source):
                c, _stay = self._run(source, case, get_all, get_one)
                self.assertEqual(c.detail, "Checkout Sun Dec 20, 11 AM")

    def test_preheat_names_the_next_stay_for_every_source(self, get_all, get_one, _tz):
        case = CARD_SCENARIOS["only a future guest stay"]
        for source in CARD_SOURCE_FIXTURES:
            with self.subTest(source=source):
                c, _stay = self._run(source, case, get_all, get_one, occupancy="preheat")
                self.assertEqual((c.title, c.detail, c.level),
                                 ("Preheating for Slivinski Family", "Ready tomorrow, 4 PM", ON))

    def test_cancelled_stays_are_ignored(self, get_all, get_one, _tz):
        now = CARD_NOW
        for when in ((now - timedelta(hours=2), now + timedelta(days=2)),   # in progress
                     (now + timedelta(days=3), now + timedelta(days=5))):   # next
            b = store.save("Cancelled", *when)
            Booking.all_objects.filter(id=b.id).update(cancelled=now)
        get_all.return_value = _states(**{"input_select.bdl_occupancy": ("home", {})})
        with _stay_source(homepage.SOURCE_APP):
            c = card.lodge_card()
            self.assertIsNone(homepage.current_stay())
        self.assertEqual((c.title, c.detail), ("Lodge empty", "No upcoming stays"))
        self.assertIsNone(store.upcoming())

    def test_ha_outage_keeps_the_stay_with_the_app_source(self, get_all, get_one, _tz):
        # Home Assistant down: the bookings are still shown (in lodge time);
        # readings, alerts and preheat/vacation, which need HA, are left out.
        # The errors are the ones the SDK raises: HAError in the hub, and from
        # the broker HAError (its "ha_error") or BrokerError unavailable/timeout.
        from bdh_sdk.ha import HAError
        from bdh_sdk.rpc import BrokerError

        outages = (HAError("states fetch failed: token=secret"),
                   BrokerError("connection refused", "unavailable", maybe_sent=False),
                   BrokerError("ha.get_all_states: timed out", "timeout", maybe_sent=True))
        for name, case in CARD_SCENARIOS.items():
            for error in outages:
                label = f"{type(error).__name__}:{getattr(error, 'code', '')}"
                with self.subTest(scenario=name, error=label):
                    self._run(homepage.SOURCE_APP, case, get_all, get_one)
                    get_all.side_effect = error
                    with _stay_source(homepage.SOURCE_APP), \
                            self.assertLogs("stays.card", "WARNING") as logs:
                        c = card.lodge_card()
                    get_all.side_effect = None
                    self.assertEqual(c.title, case["title"])
                    if "detail" in case:
                        self.assertEqual(c.detail, case["detail"])
                    else:
                        self.assertTrue(c.detail.startswith(case["detail_start"]), c.detail)
                    self.assertEqual((c.readings, c.alerts, c.level), ((), (), INFO))
                    # The error's text (which may hold a URL or token) isn't logged.
                    self.assertNotIn(str(error), "\n".join(logs.output))

    def test_only_an_outage_is_caught_with_the_app_source(self, get_all, get_one, _tz):
        # A refusal, another broker error or a malformed answer is a bug or a
        # setup problem, not HA being down: the card still fails.
        from bdh_sdk.rpc import BrokerError, PermissionDenied

        case = CARD_SCENARIOS["guest stay in progress"]
        failures = {
            "forbidden": (PermissionDenied("not granted", "forbidden", 403), PermissionDenied),
            "forbidden, outage code": (PermissionDenied("no", "unavailable", 403), PermissionDenied),
            "bad broker answer": (BrokerError("unreadable", "bad_response", 200), BrokerError),
            "not installed": (BrokerError("no rpc", "not_installed"), BrokerError),
            "bug": (ValueError("bug"), ValueError),
        }
        malformed = {
            "state without an id": ([{"state": "on"}], KeyError),
            "not a list of states": ([None], TypeError),
            "not a list": (42, TypeError),
        }
        self._run(homepage.SOURCE_APP, case, get_all, get_one)
        for name, (error, kind) in failures.items():
            with self.subTest(name), _stay_source(homepage.SOURCE_APP):
                get_all.side_effect = error
                with self.assertRaises(kind):
                    card.lodge_card()
        get_all.side_effect = None
        for name, (answer, kind) in malformed.items():
            with self.subTest(name), _stay_source(homepage.SOURCE_APP):
                get_all.return_value = answer
                with self.assertRaises(kind):
                    card.lodge_card()

    def test_ha_outage_still_fails_with_the_sensor_source(self, get_all, get_one, _tz):
        # The bdl_stays sensors are the stay: no card beats a wrong "Lodge empty".
        from bdh_sdk.ha import HAError
        from bdh_sdk.rpc import BrokerError

        for error in (HAError("down"), BrokerError("refused", "unavailable")):
            with self.subTest(type(error).__name__), _stay_source(homepage.SOURCE_HA):
                get_all.side_effect = error
                with self.assertRaises(type(error)):
                    card.lodge_card()
    def test_next_stay_only_looked_up_when_shown(self, get_all, get_one, _tz):
        case = CARD_SCENARIOS["guest stay in progress"]
        with patch("stays.store.upcoming", wraps=store.upcoming) as upcoming:
            self._run(homepage.SOURCE_APP, case, get_all, get_one)
            upcoming.assert_not_called()
            self._run(homepage.SOURCE_APP, CARD_SCENARIOS["only a future guest stay"],
                      get_all, get_one)
            upcoming.assert_called_once()

    def test_app_source_never_reads_the_stay_sensors(self, get_all, get_one, _tz):
        case = CARD_SCENARIOS["guest stay in progress"]
        with patch("stays.card._stay", wraps=card._stay) as read_sensor:
            c, _stay = self._run(homepage.SOURCE_APP, case, get_all, get_one)
        read_sensor.assert_not_called()
        get_one.assert_not_called()
        self.assertNotIn("Ghost", c.title + c.detail)

    def test_card_never_says_owner_for_any_source(self, get_all, get_one, _tz):
        for source in CARD_SOURCE_FIXTURES:
            for name, case in CARD_SCENARIOS.items():
                for occupancy in ("home", "away", "preheat"):
                    with self.subTest(source=source, scenario=name, occupancy=occupancy):
                        c, _stay = self._run(source, case, get_all, get_one, occupancy)
                        text = " ".join([c.title, c.detail, *c.alerts]).lower()
                        self.assertNotIn("owner", text)
                        self.assertNotIn("admin stay", text)


class UpcomingStoreTests(TestCase):
    def test_upcoming_is_the_next_arrival_after_now(self):
        a = store.save("Smiths", _at(2026, 12, 18, 16), _at(2026, 12, 20, 11))
        b = store.save("Joneses", _at(2026, 12, 20, 11), _at(2026, 12, 22, 11))
        store.save("Later", _at(2026, 12, 23, 16), _at(2026, 12, 25, 11))
        self.assertEqual(store.upcoming(_at(2026, 12, 17)), a)
        self.assertEqual(store.upcoming(_at(2026, 12, 18, 16)), b)   # a is current, not next
        self.assertEqual(store.current(_at(2026, 12, 20, 11)), b)
        self.assertIsNone(store.upcoming(_at(2026, 12, 23, 16)))