# Alarm feed

One list of the problems every printer is reporting right now, whatever the
transport, with history. Code: `services/alarm_feed.py`, routes
`api/routes/alarms.py`, table `printer_alarms`.

The failure timeline (`/failure-events`, `docs/farm-queue.md`) answers a
different question: "did a print go wrong?" (spaghetti, a stall, a Klipper
print that ended in error), with the optional hold on the printer. The alarm
feed answers "what is each printer complaining about?" and has no hold.

## What raises an alarm

| Source | Alarm | Code | Severity |
|---|---|---|---|
| `bambu` | Any HMS code of severity fatal (1), serious (2) or common (3); info (4) is left out, and so is `0500_400E` (the printer's own cancel). The severity of an `hms[]` entry is its message level, the high half of `code` (as Bambu Studio reads it; `attr` bits 8-15 are the part id). Codes Bambu publishes with no text are internal and left out, as Bambu Studio does (`HMS_INTERNAL_CODES`). Text from the bundled HMS catalog, by the 16-character long code first, since different HMS codes share a short code: `HMS_LONG_DESCRIPTIONS`, then `data/hms_texts.json` (every code Bambu Studio publishes text for, in every printer family; rebuild it with `scripts/update_hms_texts.py`), then the short code. | HMS short code, for example `0700_8010` | fatal, serious, warning |
| `bambu` | The farm's own note: a print failed and none of the printer's codes says why. Names the internal code the printer shows, if any, without calling it the reason: a printer can show one for weeks, through prints that go well | `unexplained` | serious |
| any | The farm's own note: the queue sent a print and the printer has not started it (90 seconds after it took the file, then when the job goes back to the queue, then when the queue gives up) | `print_not_started` | serious |
| `klipper` | Klippy shutdown, start-up error or disconnect, with Klipper's reason (`webhooks.state_message`) | `klippy_shutdown`, `klippy_error`, `klippy_disconnected` | fatal |
| `klipper` | A print that ended in error, with Klipper's message (a cancel has no message and raises nothing). Without a message, the last `!!` line on Klipper's console during that print; for a pause, only a coded one (Creality `key835`, Snapmaker) | `print_error` | serious |
| `klipper` | A Snapmaker U1's exceptions (`exception_manager`), coded as on its screen | `0003-0523-0000-0003` | level 3 fatal, 2 serious, 1 warning |
| `prusalink` | ATTENTION: filament runout, MMU or a detected crash; the printer waits for someone | `attention` | warning |
| `prusalink` | ERROR | `printer_error` | serious |
| `duet` | A heater in fault, a message box while paused, an emergency stop | `heater_fault_1`, `message_box`, `printer_halted` | fatal, warning, fatal |
| `elegoo`, `elegoo_cc2`, `anycubic` | The numbers the printer sends | `FILE-3`, `109`, `10107` | serious |
| `octoprint`, `duet`, `flashforge`, `mks`, `snapmaker` | The printer's error state, with its own message when it sends one | `printer_error` | serious |

The messages are the printer's own words, and a number has none. OpenPrintHQ's hub shows all of them in plain words
with what to do, from its own tables (`docs/printer-errors.md` in norjms/openprinthq). PrusaLink gives a reason only on
a Raspberry Pi (MK3); the MK4, MK4S, XL, MINI and CORE One send the state alone.

A Bambu printer whose last print failed is not in an alarm state by itself; its
HMS codes are what count. Obico printers report no live state, so they raise
nothing here.

## Lifecycle

- `observe()` runs on every printer status change. A new alarm inserts a row
  (`first_seen`); one still reported refreshes `last_seen` at most once a
  minute.
- An alarm the printer stops reporting is cleared (`cleared_at`) after 30
  seconds, so a code that flaps on and off (Bambu chamber temperature
  warnings do) stays one row.
- Nothing is cleared while the printer is disconnected.
- Open rows are reloaded after a restart, so an alarm that was active before
  keeps its row.
- Acknowledging marks an alarm seen; it stays active until the printer stops
  reporting it.
- A code that comes back within 5 minutes of clearing reopens its alarm,
  which keeps who acknowledged or dismissed it. Some codes come and go for
  hours (an H2D reports a dirty nozzle camera lens for about 2.5 minutes,
  drops it for about one, and reports it again); after a longer gap it is a
  new alarm.
- Dismissing takes it out of the active list (and the summary) now, and marks
  it acknowledged. The row stays open while the printer reports the code, and
  stays dismissed through short gaps.
- An alarm dismissed during a print stays dismissed until that print ends,
  whatever the gaps: an H2C's AMS drying on the printer's power reports that
  while it prints, stops while the print is paused, and reports it again when
  the print goes on. If a dismissed fault pauses the print again, it is a new
  alarm.
- Suppressing a code on a printer (`alarm_suppressions`) stops the feed
  recording it there and stops Bambu HMS notifications for it, and dismisses
  its open alarm. Removing the suppression brings it back, unseen, the next
  time the printer reports it.
- Bambu alarms keep the full HMS code (`full_code`). A row whose text changes
  (a catalog update) is rewritten while the printer still reports it.
- Cleared rows are deleted after 90 days.

A Klipper print that ended in error stays an alarm while Klipper's print state
is `error`, which lasts until the next print starts or Klipper is restarted.
Acknowledge it to mark it handled.

The farm's own notes (`unexplained`, `print_not_started`) stay until the printer
starts a print, through a restart of the engine too. A new note shows again
although the last one was dismissed.

## Alerts that clear by themselves

Some alerts stop a print although nothing is wrong with it: an H2C with a
broken toolhead camera pauses every print about two minutes in, and a build
plate from another maker has no marker to find. Such an alert can be picked for
one printer (`services/auto_clear.py`, table `alarm_auto_clears`). When it
pauses a print, the engine tells the printer to go on.

- **When it acts:** the pause began in the first 20 minutes of the print, the
  picked alert came with it, and nothing else can be the reason. It looks 5
  seconds after the pause and then every 30 seconds.
- **When it doesn't:** somebody pressed Pause or Stop; another alert came with
  the pause; a fatal alert, or one about heat, a door, motion, the nozzle or
  filament, is reported at all; the printer names another cause for the pause;
  the farm holds the printer after a failed print. An alert the printer was
  already printing through (its AMS drying on the printer's power, the nozzle
  camera) doesn't count. A pause it left alone stays with the person.
- **What it sends:** a Bambu printer gets the step its own window offers,
  "Ignore this and resume" (`ignore`); for the toolhead camera a plain
  `resume` first, which is known to work on an H2C. Other printers get resume.
- **Three tries in a print.** Then the alert stays up and its notification,
  held back until then, goes out.
- **What can be picked** is `OFFERED` in the code: alerts about cameras and
  about the kind of build plate that the printer's own window lets you ignore.
  `KEPT_OUT` lists what is never offered and why.

### Alerts that stop nothing

An H2C with a broken nozzle camera says so about 80 seconds into every print
(`0C00010000020014`, "Nozzle Camera is malfunctioning") and prints on, with the
alert up until the print ends. `STANDING` in `services/auto_clear.py` lists such
alerts, by their full code: the short code `0C00_0014` is also a missing cutting
base. They are picked in the same place.

- A picked one is filed as dismissed ("Cleared by itself") the moment the
  printer reports it, so it never is in the active list, the summary or a
  notification. The printer is sent nothing: it reports the alert again seconds
  after a clear.
- It stays off the list for as long as the printer reports it, in every print,
  and through a restart of the engine.
- It shows after all, and its notification goes out, when the printer is paused,
  the alert came with that pause (up to 60 seconds before it), nobody pressed
  Pause or Stop, and 10 seconds later the printer still gives no other reason.
  When the print goes on it leaves the list again.
- Another alert with the same short code takes its row and shows.
- It plays no part in whether a pause is sent on: `decide()` never sees it as a
  picked alert.

Every pause it acted on or left alone is a row in `alarm_auto_clear_events`
(kept 90 days): the alert, the print, the tries, how it ended (`went_on`,
`gave_up`, `left_alone`, `ended`) and why it was left alone. An alert that
stops nothing gets one row in a print, `cleared`.

## Notifications

Bambu HMS errors already notify from the HMS handler in `main.py`, so the feed
does not notify for them. For the other transports it sends the provider's
"printer error" event (`on_printer_error`, type "Printer alarm") for new fatal
and serious alarms and for PrusaLink ATTENTION. Not for the
farm's own notes: a failed print, and a job the queue gives up on, send theirs.

## Web page

**Alarms** in the sidebar (`/alarms`, `frontend/src/pages/AlarmsPage.tsx`) lists the
feed, worst first, and refreshes every 30 seconds. Include cleared alarms to see
history; pick a printer to filter and to acknowledge everything on it.
Acknowledging needs `printers:control`; seeing the page needs `printers:read`.

## API

| Method | Path | What |
|---|---|---|
| GET | `/api/v1/alarms` | `state=active` (default), `cleared` or `all`; `printer_id`; `severity` (repeat for several); `unacknowledged=true`; `limit`, `offset`. Active alarms come worst first, then newest. |
| GET | `/api/v1/alarms/summary` | `active`, `unacknowledged`, `by_severity`, and the `printers` with any active alarm, for a badge |
| GET | `/api/v1/alarms/{id}` | One alarm |
| POST | `/api/v1/alarms/{id}/ack` | Acknowledge one, body `{"by": "name"}` optional |
| POST | `/api/v1/printers/{id}/alarms/ack` | Acknowledge every unacknowledged alarm on a printer |
| POST | `/api/v1/alarms/{id}/dismiss` | Dismiss one, body `{"by": "name"}` optional |
| POST | `/api/v1/alarms/{id}/suppress` | Stop alerting about this alarm's code on its printer, and dismiss it; returns the suppression |
| GET | `/api/v1/alarm-suppressions` | The suppressed codes, newest first; `printer_id` to filter |
| DELETE | `/api/v1/alarm-suppressions/{id}` | Alert about that code again |
| GET | `/api/v1/printers/{id}/auto-clear` | The alerts this printer can clear by itself, which are on, what is never offered, and what was done lately |
| PUT | `/api/v1/printers/{id}/auto-clear` | Turn one on or off: `{"source": "bambu", "code": "0500_8092", "on": true, "by": "name"}`; `code` is the alarm's `auto_clear_code` |

`GET /alarms` with `state=active` leaves dismissed alarms out unless
`include_dismissed=true`. Reading needs `printers:read`; acknowledging,
dismissing and suppressing need `printers:control`.
Each alarm: `id`, `printer_id`, `printer_name`, `source`, `code`, `severity`,
`message`, `first_seen`, `last_seen`, `cleared_at`, `active`,
`acknowledged_at`, `acknowledged_by`, `full_code`, `hms_code` (as Bambu writes
it, `HMS_0C00-0100-0002-0017`), `dismissed_at`, `dismissed_by`,
`clears_itself` (whether it is picked to clear by itself; null when it can't
be), `auto_clear_code` (what `PUT .../auto-clear` calls it). Each
suppression: `id`, `printer_id`, `printer_name`, `source`, `code`, `message`,
`created_at`, `created_by`.
