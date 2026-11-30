# bdh-app-stays

Black Diamond Hub app for the lodge's **stays**. It puts the homepage in
**guest mode** while guests are staying (or **owner mode** during an owner
visit), keeps the list of stays on its **Stays** page, shares a "Booked"
**availability calendar**, and provides the **lodge card** at the top of the
homepage.

## Stays page (3.0+)

Owners (hub admins) add, edit and cancel stays on the Stays tile (owner mode
only; everyone else gets 403). A stay is a guest name, arrival and checkout
(lodge time; new stays start at the `arrival_time` / `checkout_time`
settings, 16:00 / 11:00), an owner-visit flag and private notes. Stays can't
overlap; back-to-back is fine. Each stay has a permanent UUID, so the hub and
other apps see the same stay after its name or dates are edited. Cancelling a
stay deletes it. Door PINs and preheat come in later betas.

## Where the current stay comes from

`stay_source` picks what the `stay` hook reports:

- `ha_sensor` (default): the sensor published by the Stays AppDaemon app
  (`appdaemon-bdl-stays`). `sensor.bdl_stay_current` is `none` between stays
  and the guest's name during one, with `guest`, `arrival`, `checkout` and
  `owner` attributes. If Home Assistant can't be reached, or the sensor is
  `unknown`/`unavailable` (e.g. AppDaemon hasn't republished it after an HA
  restart), the hook raises and the hub keeps the last known stay until its
  checkout.
- `app`: the stay on the Stays page whose arrival <= now < checkout, with its
  UUID as the stay `id`.

The hub only gets the name, times, owner flag and id; door PINs are never
passed on, because the homepage is a kiosk. Switch to `app` once bdl_stays
is turned off.

## Availability calendar

The app shares `availability` ("Lodge availability", `text/calendar`) with
apps it's shared with under Settings > Apps > Sharing (e.g. the calendar).
Each stay, owner visits included, is one all-day **Booked** event from the
arrival date through the checkout date, marked free (`TRANSP:TRANSPARENT`)
so it doesn't block the day. Nothing else is shared: no names, notes or
times, and each UID is a salted hash rather than the stay's id. Stays that
have ended are dropped; only `horizon_days` (90) ahead are included. The
feed is republished right after an edit, and checked at most every 15
minutes on stay lookups (stays ending, the horizon moving on); it is only
published when its content changes.

## Lodge card

The `card` hook reads all HA states in one request and shows:

| Lodge state | Title | Detail |
|---|---|---|
| Guest stay | Welcome, *guest* | Checkout *when* |
| Owner visit | Welcome back | Leaving *when* |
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

## Settings

| Setting | Default | |
|---|---|---|
| `BDH_STAYS_ENTITY` | `sensor.bdl_stay_current` | HA entity to read |
| `BDH_STAYS_NEXT_ENTITY` | `sensor.bdl_stay_next` | next stay |
| `BDH_STAYS_MODES_ENTITY` | `sensor.bdl_modes_status` | source of alerts |
| `BDH_STAYS_OCCUPANCY_ENTITY` | `input_select.bdl_occupancy` | home / preheat / away |
| `BDH_STAYS_HOT_TUB_ENTITY` | `sensor.hot_tub_current_temperature` | |
| `BDH_STAYS_INSIDE_ENTITY` | `sensor.main_floor_temperature` | thermostat shown as Inside |
| `BDH_STAYS_CARD_URL` | `vacation_mode` | URL name the card opens |
| `assistant_on_each_stay` | on | turn the voice assistant on for each new stay (2.1+) |
| `stay_source` | `ha_sensor` | `ha_sensor` or `app` (3.0+) |
| `arrival_time` / `checkout_time` | `16:00` / `11:00` | filled in for new stays |
| `horizon_days` | 90 | days ahead in the availability calendar |

Settings are set on the hub's Settings page. Home Assistant is read through
the hub's broker; the app has no network access of its own.

## Container (hub API 2)

Since 2.0.0 the app runs in its own container (`api_version=2`,
`network=none`, `lifecycle=always` because the hub asks for the stay on
every homepage request, 96 MB). Since 3.0 its stays live in the container's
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
