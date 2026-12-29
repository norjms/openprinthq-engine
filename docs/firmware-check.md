# The firmware check

`GET /firmware/updates` compares each printer's version with the newest one somebody publishes. It installs nothing.

| `status` | Meaning |
|---|---|
| `up_to_date` | compared with the newest version, and the same or newer |
| `update_available` | a newer version is out. Only these count in `updates_available` |
| `newer_develop_build` | a newer build of firmware that is built on every change |
| `failed` | there is a list, but it or the printer couldn't be read. `reason` says which |
| `no_source` | nobody publishes a list the engine can read |
| `off` | "Check printer firmware" is off |

A printer is never called up to date by a check that failed.

| Printer | Compared with |
|---|---|
| Bambu Lab | the release history in Bambu Lab's wiki. The download page adds the files; alone it can be behind, so it can tell of an update and not that there is none |
| Klipper | Moonraker's update manager on the printer |
| Snapmaker U1 with paxx12's firmware | paxx12's releases on GitHub. A develop build is compared with the release `rolling` |
| Snapmaker U1 with Snapmaker's firmware | none: Snapmaker's list wants the printer's own sign-in |
| Prusa MK3.5 and later, MINI, XL, CORE One | Prusa-Firmware-Buddy's releases on GitHub |
| Prusa MK3, MK3S, MK3S+ | Prusa-Firmware's releases, when the printer tells its version |
| OctoPrint | OctoPrint's own updater: OctoPrint and its plugins, not the printer's firmware |
| Others | none |

GitHub is asked every six hours at most, and ten minutes after a miss.
