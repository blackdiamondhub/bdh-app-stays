"""The engine's Django side: stays <-> engine records, providers from the
settings, admin alerts, and the background thread (one tick a minute, and
right after a stay is saved or cancelled)."""
import hashlib
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from bdh_sdk import alerts, secrets
from bdh_sdk import notify as phone
from bdh_sdk.location import tzinfo
from bdh_sdk.settings import app_setting

from . import engine

log = logging.getLogger(__name__)

APP = "stays"
PAGE = "/stays/"
TICK_S = 60
DEADLINE_S = 600    # a tick running longer than this means the thread is wedged
KEEP_DAYS = 2       # past stays the engine still looks at (vacation, visitor cleanup)
ENGINE_FIELDS = {
    # record key: model field
    "pin": "pin", "pin_source": "pin_source", "visitor_id": "access_visitor_id",
    "access_status": "access_status", "synced": "access_synced",
    "synced_pin": "access_synced_pin", "last_error": "last_error", "errors": "errors",
    "notified": "alerted", "modes": "modes",
}
NULLABLE = {"visitor_id", "synced", "synced_pin", "last_error"}

_started = False
_start_lock = threading.Lock()
_wake = threading.Event()
_busy_since = None
_clients = {}


# ------------------------------------------------------------------ settings
def pin_provider():
    return "unifi_access" if app_setting(APP, "pin_provider", "none") == "unifi_access" else "none"


def modes_provider():
    return "bdl_modes" if app_setting(APP, "modes_provider", "none") == "bdl_modes" else "none"


def _int(key, default):
    try:
        return int(app_setting(APP, key, default))
    except (TypeError, ValueError):
        return default


def config():
    return {
        "pin_length": min(max(_int("pin_length", 4), engine.MIN_PIN), engine.MAX_PIN),
        "pin_blocklist": engine.parse_blocklist(secrets.get("pin_blocklist", "", app=APP)),
        "early_access_h": float(_int("early_access_hours", 2)),
        "late_access_h": float(_int("late_access_hours", 1)),
        "create_days_before": _int("create_days_before", 14),
    }


def _digest(*parts):
    return hashlib.sha256("\0".join(str(p) for p in parts).encode()).hexdigest()


def _warn_once(key, message):
    if _clients.get(("warned", key)) != message:
        _clients[("warned", key)] = message
        log.warning("%s", message)


def access_client():
    if pin_provider() == "none":
        return None
    host = str(app_setting(APP, "access_host", "https://192.168.10.1:12445") or "").strip()
    token = secrets.get("access_token", "", app=APP)
    doors = [d.strip() for d in str(app_setting(APP, "door_names", "Front Door, Ski Room")
                                     or "").split(",") if d.strip()]
    if not host or not token:
        _warn_once("access", "stays: door PINs are on but the Access console or token is missing")
        return None
    key = ("access", _digest(host, token, *doors))
    if key not in _clients:
        from .access import UnifiAccessClient

        _clients[key] = UnifiAccessClient(host, token, doors)
    return _clients[key]


def modes_client():
    if modes_provider() == "none":
        return None
    url = str(app_setting(APP, "modes_url", "") or "").strip()
    api_key = secrets.get("modes_api_key", "", app=APP)
    if not url or not api_key:
        _warn_once("modes", "stays: heat is on but the bdl_modes URL or API key is missing")
        return None
    key = ("modes", _digest(url, api_key))
    if key not in _clients:
        from .bdl_modes import BdlModesClient

        _clients[key] = BdlModesClient(url, api_key)
    return _clients[key]


# --------------------------------------------------------------------- store
def _ts(when):
    return when.timestamp()


def to_record(b):
    rec = engine.record(b.id, b.guest, _ts(b.arrival), _ts(b.checkout), owner=b.owner,
                        cancelled=b.cancelled is not None)
    for key, field in ENGINE_FIELDS.items():
        value = getattr(b, field)
        rec[key] = (value or None) if key in NULLABLE else value
    rec["errors"] = dict(rec["errors"] or {})
    rec["notified"] = list(rec["notified"] or [])
    rec["modes"] = dict(rec["modes"] or {})
    return rec


class DbStore:
    """Bookings as engine records. Only the engine's fields are written, so an
    edit on the Stays page at the same moment is never overwritten."""

    def load(self):
        from django.db.models import Q

        from .models import Booking

        since = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
        rows = Booking.all_objects.filter(
            Q(checkout__gte=since) | ~Q(access_visitor_id="") | Q(cancelled__isnull=False))
        return [to_record(b) for b in rows]

    def get(self, stay_id):
        from .models import Booking

        b = Booking.all_objects.filter(id=stay_id).first()
        return to_record(b) if b is not None else None

    def save(self, rec, keys):
        from .models import Booking

        values = {}
        for key in keys:
            value = rec.get(key)
            if key in NULLABLE:
                value = value or ""
            elif key in ("errors", "modes"):
                value = value or {}
            elif key == "notified":
                value = value or []
            values[ENGINE_FIELDS[key]] = value
        Booking.all_objects.filter(id=rec["id"]).update(**values)

    def finalize(self, stay_id):
        from .models import Booking

        Booking.all_objects.filter(id=stay_id, cancelled__isnull=False).delete()


# -------------------------------------------------------------------- alerts
def _key(rec, kind):
    return f"{kind}:{rec['id']}"


def notify(rec, kind, title, message):
    alerts.push(alerts.Alert(app=APP, key=_key(rec, kind), title=title[:120], body=message[:200],
                             embed_url=PAGE, ttl=alerts.MAX_TTL, wake=False, admins_only=True))
    # Pop-ups only reach screens signed in as an admin, so failures also go to
    # the admin's phone (if the hub has a topic set).
    try:
        phone.phone(title[:120], message[:2000], key=_key(rec, kind), priority="high", click=PAGE)
    except Exception:  # noqa: BLE001 - a notification must never stop the engine
        log.warning("stays: phone notification failed", exc_info=True)


def recover(rec, kind):
    alerts.dismiss(APP, _key(rec, kind))


# -------------------------------------------------------------------- engine
def make_engine(access=None, modes=None, clock=time.time):
    return engine.Engine(DbStore(), access=access, modes=modes, tz=tzinfo(), clock=clock,
                         config=config(), notify=notify, recover=recover)


def current_engine():
    return make_engine(access_client(), modes_client())


def providers_on():
    return pin_provider() != "none" or modes_provider() != "none"


def tick():
    eng = current_engine()
    if eng.idle:
        # Nothing can be left to undo: drop any stays cancelled while a
        # provider was still on.
        from .models import Booking

        with engine.LOCK:
            Booking.all_objects.filter(cancelled__isnull=False).delete()
        return False
    return eng.tick()


def needs_cleanup(booking):
    """Whether a stay being cancelled must wait for the engine (kept hidden,
    ``cancelled``) rather than go now. Whenever a provider is on: besides a
    visitor or preheat already made, a tick may be creating one right now
    (it calls Access and bdl_modes without holding the lock)."""
    return providers_on()


# -------------------------------------------------------------------- thread
def _is_runtime(path):
    """``python -m bdh_sdk.runtime`` (the app's container) runs ``bdh_sdk/runtime/__main__.py``."""
    parts = path.replace("\\", "/").split("/")
    return parts[-3:] == ["bdh_sdk", "runtime", "__main__.py"]


def in_container(argv=None):
    argv = sys.argv if argv is None else argv
    return bool(argv) and _is_runtime(argv[0])


def should_start(argv=None):
    """Only in the server process (the app's container, Daphne, or runserver's reloaded child)."""
    if os.environ.get("BDH_STAYS_ENGINE", "").lower() in ("0", "false", "off", "no"):
        return False
    argv = sys.argv if argv is None else argv
    if in_container(argv):
        return True
    prog = os.path.basename(argv[0]) if argv else ""
    if "daphne" in prog:
        return True
    if len(argv) > 1 and prog in ("manage.py", "django-admin", "__main__.py"):
        if argv[1] == "runserver":
            return os.environ.get("RUN_MAIN") == "true" or "--noreload" in argv
    return False


def poke():
    """Run a tick now (after a stay is saved or cancelled)."""
    _wake.set()


def schema_ready():
    """True once the app's tables are migrated (the container migrates after ``ready()``)."""
    from django.db import connection

    try:
        with connection.cursor() as cursor:
            columns = {c.name for c in connection.introspection.get_table_description(
                cursor, "stays_booking")}
    except Exception:  # noqa: BLE001
        return False
    finally:
        connection.close()
    return "cancelled" in columns


def wait_for_schema(sleep=time.sleep, ready=None, timeout=600):
    ready = schema_ready if ready is None else ready
    waited = 0
    while not ready():
        if waited >= timeout:
            log.warning("stays: tables still not migrated after %s s; starting anyway", timeout)
            return False
        sleep(1)
        waited += 1
    return True


def _run():
    from django.db import close_old_connections

    global _busy_since
    wait_for_schema()
    while True:
        _busy_since = time.monotonic()
        try:
            close_old_connections()
            tick()
        except Exception:  # noqa: BLE001
            log.exception("stays: engine tick failed")
        finally:
            _busy_since = None
            close_old_connections()
        _wake.wait(TICK_S)
        _wake.clear()


def overdue(now=None):
    since = _busy_since
    now = time.monotonic() if now is None else now
    return since is not None and now - since > DEADLINE_S


def _liveness(exit=os._exit):
    """Exit the process if a tick hangs, so the supervisor restarts the container."""
    while True:
        time.sleep(15)
        if overdue():
            log.error("stays: engine tick stuck for over %s s; exiting for a restart", DEADLINE_S)
            exit(70)


def start():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_run, daemon=True, name="stays-engine").start()
    # Only in the app's own container: never take the whole hub down in-process.
    if in_container():
        threading.Thread(target=_liveness, daemon=True, name="stays-liveness").start()
