# bdh-app-stays

Black Diamond Hub app for the lodge's **stays**. It tells the hub who is
staying, so the homepage welcomes the guests (or that it's an **admin stay**:
the hub can sign its wall screens in as admin while it lasts), keeps the list of stays on its **Stays** page, shares a "Booked"
**availability calendar**, and provides the **lodge card** at the top of the
homepage.

## Stays page (3.0+)

Admins add, edit and cancel stays on the Stays tile (admin only; everyone
else gets 403). A stay is a guest name, arrival and checkout
(lodge time; new stays start at the `arrival_time` / `checkout_time`
settings, 16:00 / 11:00), an **Admin stay** flag and notes that only admins see (on the Stays page, or by asking the assistant). Stays can't
overlap; back-to-back is fine. Each stay has a permanent UUID, so the hub and
other apps see the same stay after its name or dates are edited. Cancelling a
stay hides it at once everywhere (page, hook, availability calendar). While
door PINs or heat are on, the row is kept (marked cancelled) until the engine
has removed its visitor and withdrawn its preheat (usually the next tick),
then deleted; otherwise it is deleted at once.

## Door PINs and heat (3.0.0b2+)

Both are **off by default** (`pin_provider` and `modes_provider` = `none`):
installing or upgrading never touches the doors or the heat until an admin
switches them on. With both off the engine does nothing. They replace the
door-PIN and preheat/vacation halves of the `appdaemon-bdl-stays` app; turn
those off there before turning them on here.

A background engine runs every 60 s (and right after a stay is saved or
cancelled). Its state lives in the app's database, so it picks up where it
left off after a restart, and every step is idempotent.

**Door PINs** (`pin_provider` = `unifi_access`), via the UniFi Access
developer API:

- Each guest stay gets a PIN once, kept on the stay: `pin_length` digits,
  never trivial (1234, 1111, 1212…), never in `pin_blocklist`, never another
  stay's PIN. Admin stays get no PIN.
- The Stays page shows each upcoming stay's PIN masked, with **Show**,
  **Set PIN** (your own PIN, 4–8 digits, same rules; empty goes back to a
  generated PIN) and **Regenerate**. A manual PIN wins over the generated one.
- An Access visitor (name = guest, remarks `stays:<stay id>`) is created
  `create_days_before` (14) days before arrival, valid from arrival −
  `early_access_hours` (2) to checkout + `late_access_hours` (1) on the
  `door_names` doors. It's updated when the stay changes, recreated if it is
  deleted in Access, re-adopted by its remarks after a lost write, and deleted
  an hour after access ends or when the stay is cancelled.
- PINs are never logged, alerted, passed to the hub, or shared; errors from
  Access have digit runs masked.

**Heat** (`modes_provider` = `bdl_modes`), via the bdl_modes AppDaemon API
(`modes_url`, e.g. `http://192.168.10.217:5050/api/appdaemon/bdl_modes` at
the lodge, and `modes_api_key`), same rules as bdl_stays: preheat the next
arrival within 48 h (stable request ids, `update_arrival` when it moves),
vacation an hour after checkout unless the next stay arrives on the checkout
day or the day after, lodge time (skipped if more than 12 h late; decided again
if that next stay is cancelled or moved), no new preheat while the lodge is
already Home (checked every tick until arrival), and a cancelled stay's preheat is withdrawn (cancel,
or vacation if the ramp already started and nobody is in). The app only
touches bdl_modes operations it started, and a manual change at the lodge wins.

**Failures** (Access create/update, Access delete, PIN conflict, preheat,
vacation, withdrawing a preheat) raise one admins-only hub alert per stay and
kind until it recovers, and show as the stay's last error on the Stays page.
The same failure is also sent to the admin's phone (`notify.phone`), if a
topic is set on the hub's Settings › Phone notifications page.

If a provider is switched on but missing its token or URL it is treated as
off (with one warning in the log); stays cancelled meanwhile are deleted
without undoing their visitor or preheat.

## Where the current stay comes from

`stay_source` picks what the `stay` hook reports:

- `ha_sensor` (default): the sensor published by the Stays AppDaemon app
  (`appdaemon-bdl-stays`). `sensor.bdl_stay_current` is `none` between stays
  and the guest's name during one, with `guest`, `arrival`, `checkout` and
  `owner` attributes. If Home Assistant can't be reached, or the sensor is
  `unknown`/`unavailable` (e.g. AppDaemon hasn't republished it after an HA
  restart), the hook raises and the hub keeps the last known stay until its
  checkout. If the sensor doesn't exist at all (bdl_stays turned off) there
  is no stay.
- `app`: the stay on the Stays page whose arrival <= now < checkout, with its
  UUID as the stay `id`.

Only `app` gives stays **stable ids** (`homepage.STABLE_IDS`): the same id for
the same stay after edits, restarts and engine syncs, and a new one for the
next stay. The hub needs them only for admin stays: Settings → Wall screens
signs the wall screens in as admin for an admin stay (and out again at its
checkout) only while `stay_source` is saved as `app`. Signing the screens out
when a guest stay starts works with either source.

An admin stay (the sensor's `owner` attribute, or the Admin stay box on the
Stays page) is reported to the hub as an admin stay (`Stay.admin`). The hub only
gets the name, times, admin flag and id; door PINs are never
passed on, because the homepage is a kiosk. Switch to `app` once bdl_stays
is turned off.

## Availability calendar

The app shares `availability` ("Lodge availability", `text/calendar`) with
apps it's shared with under Settings > Apps > Sharing (e.g. the calendar).
Each stay, admin stays included, is one all-day **Booked** event from the
arrival date through the checkout date, marked free (`TRANSP:TRANSPARENT`)
so it doesn't block the day. Nothing else is shared: no names, notes or
times, and each UID is a salted hash rather than the stay's id. Stays that
have ended are dropped; only `horizon_days` (90) ahead are included. The
feed is republished right after an edit, and checked at most every 15
minutes on stay lookups (stays ending, the horizon moving on); it is only
published when its content changes.

## Lodge card

The `card` hook takes the current and next stay from the same place as the
`stay` hook (`stay_source`): this app's stays, shown in the hub's time zone,
or the bdl_stays sensors (`BDH_STAYS_ENTITY`, `BDH_STAYS_NEXT_ENTITY`).
Occupancy, readings and alerts come from HA, in one request. With this app as
the source an HA outage (HA or the broker unavailable or timing out) leaves
those out and still shows the stay; a refused or malformed HA answer still
fails the card. It shows:

| Lodge state | Title | Detail |
|---|---|---|
| Guest stay | Welcome, *guest* | Checkout *when* |
| Admin stay | Welcome back | Leaving *when* |
| `input_select.bdl_occupancy` = `preheat` | Preheating for *guest* / your visit | Ready *arrival* |
| `away` | Vacation mode | Next: *guest*, *arrival* (or No upcoming stays) |
| otherwise | Lodge empty | same as above |

Readings: **Inside** (average of the rooms matching the room pattern) and
**Hot tub**, in °C. Alerts are the `issues` on `sensor.bdl_modes_status`
(failed steps of the last mode change that are still wrong); they clear once
fixed. Tapping the card opens the vacation mode page.

## Voice assistant on for each stay

Guests can switch the wall screens' voice assistant off (the hub's voice
assistant switch, 2.1+); it stays off until someone turns it back on. With
`assistant_on_each_stay` (default on) the app turns it back on the first time
it sees a new stay, so the next guests find it working. It calls the hub's
`assistant.set` once per stay (permission `assistant.control`, recorded as
`app:stays`, reason "new stay") and remembers only the opaque stay key, never
a name. The very first run just records the stay in progress; a stay ending
changes nothing. If the call fails it is tried again when the app restarts.
It never delays or breaks the stay lookup (it runs in the background).

## Stays by voice or chat (3.0.0b4+)

The hub's assistant can `list_stays`, `add_stay` and `cancel_stay`. The tools
are admin-only: a voice session gets them only on a screen an admin is
signed in on (or an admin chat/MCP session), never guests.
Adding and cancelling ask first. They follow the Stays page's rules (no
overlaps, usual arrival/checkout times when none is given) and never say a
door PIN. The hub's assistant allowlist (Settings › Location › Assistant) must
include Stays.

## Settings

| Setting | Default | |
|---|---|---|
| `BDH_STAYS_ENTITY` | `sensor.bdl_stay_current` | HA entity to read (`stay_source` = `ha_sensor`) |
| `BDH_STAYS_NEXT_ENTITY` | `sensor.bdl_stay_next` | next stay (`stay_source` = `ha_sensor`) |
| `BDH_STAYS_MODES_ENTITY` | `sensor.bdl_modes_status` | source of alerts |
| `BDH_STAYS_OCCUPANCY_ENTITY` | `input_select.bdl_occupancy` | home / preheat / away |
| `BDH_STAYS_HOT_TUB_ENTITY` | `sensor.hot_tub_current_temperature` | |
| `BDH_STAYS_INSIDE_ENTITY` | `sensor.main_floor_temperature` | thermostat shown as Inside |
| `BDH_STAYS_CARD_URL` | `vacation_mode` | URL name the card opens |
| `assistant_on_each_stay` | on | turn the voice assistant on for each new stay (2.1+) |
| `stay_source` | `ha_sensor` | `ha_sensor` or `app` (3.0+) |
| `arrival_time` / `checkout_time` | `16:00` / `11:00` | filled in for new stays |
| `horizon_days` | 90 | days ahead in the availability calendar |
| `pin_provider` | `none` | `none` or `unifi_access` (3.0.0b2+) |
| `access_host` | `https://192.168.10.1:12445` | UniFi Access developer API |
| `access_token` | (secret) | Access API token (view:space, edit:visitor) |
| `door_names` | `Front Door, Ski Room` | doors a guest PIN opens |
| `pin_length` | 4 | digits in a generated PIN |
| `pin_blocklist` | (secret) | comma-separated PINs never handed out |
| `early_access_hours` / `late_access_hours` | 2 / 1 | PIN works from arrival − early to checkout + late |
| `create_days_before` | 14 | days before arrival the Access visitor is created |
| `modes_provider` | `none` | `none` or `bdl_modes` (3.0.0b2+) |
| `modes_url` | (empty) | bdl_modes endpoint, e.g. `http://192.168.10.217:5050/api/appdaemon/bdl_modes` |
| `modes_api_key` | (secret) | bdl_modes API key |

Settings are set on the hub's Settings page. Home Assistant is read through
the hub's broker. UniFi Access and bdl_modes are called directly on the LAN.

## Container (hub API 2)

Since 2.0.0 the app runs in its own container (`api_version=2`,
`lifecycle=always` because the hub asks for the stay on every homepage
request and the engine runs in the background, 96 MB). Since 3.0.0b2 it has
`network=lan`, to reach the UniFi Access console and bdl_modes. Since 3.0 its stays live in the container's
SQLite database. It may only read the entities matching its
`ha.read` permissions (`sensor.bdl_stay_*` plus the default entities above);
an entity set outside them reads as missing. The card link (`card_url`) is a
hub URL name the container can't resolve, so in a container the card has no
link.

## Install

Install from the hub's app store (catalog id `stays`). Running it in the
hub's own process still works: add the hashed line from the latest release to
the site's `apps.txt`.

## Development

CI runs the tests inside the current BlackDiamondHub `main` using
`bdh-sdk`'s reusable `app-ci.yml`. Bump `version` in `pyproject.toml` and
merge to `main` to publish a release.
