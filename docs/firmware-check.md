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
| Duet, and other printers with RepRapFirmware | Duet3D's releases on GitHub, the newest finished one with a file for the board. A Duet 2 stays on 3.6 |
| Elegoo over SDCP | the address Elegoo's resin printers ask themselves. It has the Saturn 4 Ultra, the Saturn 4 Ultra 16K and the Mars 5 Ultra, and not the Centauri Carbon (December 2026) |
| FlashForge Adventurer 5M, 5M Pro, AD5X, Creator 5, Creator 5 Pro | the release history in FlashForge's wiki |
| Others | none |

A list is asked every six hours at most, and ten minutes after a miss. It hears the printer's model at most, never its
serial number, address or version.

## The brands without an answer

| Brand | Does the printer tell its version? | Is there a list? |
|---|---|---|
| Elegoo Centauri Carbon 2 | the engine doesn't read one yet | not in Elegoo's list |
| Anycubic Kobra | yes | none published. The printer looks for updates itself |
| Older FlashForge (Adventurer 3 and 4, Creator 3, Guider) | yes | no |
| Boards with an MKS WiFi module | the engine doesn't read one | the maker of the printer builds the firmware |
| QIDI (Q1 Pro, Plus4, Q2 and before) | no: Moonraker tells Klipper's version, not QIDI's | [QIDI's GitHub](https://github.com/QIDITECH), per model |
| Creality K1, K2, Hi | no: the same | only old versions on [Creality's GitHub](https://github.com/CrealityOfficial) |
| Sovol, FLSUN | no: the same | no releases on GitHub |

A Klipper printer of these brands that has Moonraker's update manager is compared by that. The Klipper brands could be
compared with their maker's version once a printer tells it.
