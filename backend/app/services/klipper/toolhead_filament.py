"""Per-toolhead filament on Klipper printers that report it (Snapmaker U1).

Added by OpenPrintHQ. The Snapmaker U1 has four toolheads, each with its own
spool, and its Klipper reports what is loaded in each through these objects:

* ``print_task_config``: per-toolhead lists set on the printer's screen or read
  from the spool's RFID card (``filament_type``, ``filament_sub_type``,
  ``filament_vendor``, ``filament_color_rgba`` as RRGGBBAA, ``filament_exist``).
* ``filament_detect``: ``info``, one entry per toolhead with what the RFID card
  says (``MAIN_TYPE``, ``SUB_TYPE``, ``VENDOR``, ``ARGB_COLOR``, ``DIAMETER`` in
  hundredths of a millimetre, ``WEIGHT`` in grams, ``CARD_UID`` as a list of
  bytes, 0 when no card was read).
* ``filament_motion_sensor eN_filament``: ``filament_detected`` per toolhead.

It also notes which toolheads a job used (``extruders_used`` while printing,
and the active ``toolhead.extruder``), so the job's filament is charged to the
right toolhead's spool.

A print can be sent to other toolheads than it was sliced for: ``print_task_config`` holds a table from the file's
tools to the toolheads (``extruder_map_table``), which the printer's own screen and app fill in before a print and
the firmware sets back when the print ends. ``print_setup`` writes it, with the settings that have a switch there.

The tracker turns these into AMS-shaped trays (``id`` is the toolhead index,
``exists`` the filament sensor) so the Spoolman sync can treat each toolhead as
a slot. Nothing is written to ``raw_data["ams"]``: the toolheads are not an AMS
and the scheduler's remap would read them as one.
"""

from __future__ import annotations

import re

TASK_CONFIG_OBJECT = "print_task_config"
DETECT_OBJECT = "filament_detect"
_SENSOR_PREFIX = "filament_motion_sensor e"
_SENSOR_SUFFIX = "_filament"

_NONE = {"", "NONE", "NULL", "UNKNOWN"}

# A queued print's settings, and the words SET_PRINT_PREFERENCES has for them. Each is on or off there.
PRINT_SETTINGS = {"bed_levelling": "BED_LEVEL", "flow_cali": "FLOW_CALIBRATE", "timelapse": "TIME_LAPSE_CAMERA"}


def _text(value) -> str:
    text = str(value or "").strip()
    return "" if text.upper() in _NONE else text


def _at(values, index: int):
    if isinstance(values, list) and 0 <= index < len(values):
        return values[index]
    return None


def card_uid_hex(value) -> str:
    """The RFID card's UID as upper-case hex, or "" when no card was read."""
    if isinstance(value, list):
        try:
            data = bytes(int(b) & 0xFF for b in value)
        except (TypeError, ValueError):
            return ""
        return data.hex().upper() if any(data) else ""
    if isinstance(value, str):
        text = value.strip().upper()
        return "" if not text or set(text) <= {"0"} else text
    return ""


def _rgba_from_argb(value) -> str:
    try:
        argb = int(value)
    except (TypeError, ValueError):
        return ""
    if argb <= 0:
        return ""
    alpha = (argb >> 24) & 0xFF
    return f"{argb & 0xFFFFFF:06X}{alpha:02X}"


def _quoted(value, limit: int = 40) -> str:
    """A G-code parameter's value. Names come from the inventory, so nothing that could end the line or the quotes."""
    return re.sub(r"[^\w .+\-/()&]", "", str(value or "")).strip()[:limit]


def _sensor_index(name: str) -> int | None:
    if not (name.startswith(_SENSOR_PREFIX) and name.endswith(_SENSOR_SUFFIX)):
        return None
    middle = name[len(_SENSOR_PREFIX) : -len(_SENSOR_SUFFIX)]
    return int(middle) if middle.isdigit() else None


def build_trays(task_config: dict, detect: dict, sensors: dict[int, bool]) -> list[dict]:
    """AMS-shaped trays, one per toolhead, from the merged objects."""
    types = task_config.get("filament_type")
    count = len(types) if isinstance(types, list) else 0
    raw_info = detect.get("info")
    info: list = raw_info if isinstance(raw_info, list) else []
    count = max(count, len(info))
    trays: list[dict] = []
    for index in range(count):
        entry = _at(info, index)
        card: dict = entry if isinstance(entry, dict) else {}
        tag = card_uid_hex(card.get("CARD_UID"))
        material = _text(card.get("MAIN_TYPE")) if tag else ""
        material = material or _text(_at(task_config.get("filament_type"), index))
        subtype = (_text(card.get("SUB_TYPE")) if tag else "") or _text(
            _at(task_config.get("filament_sub_type"), index)
        )
        vendor = (_text(card.get("VENDOR")) if tag else "") or _text(_at(task_config.get("filament_vendor"), index))
        color = _text(_at(task_config.get("filament_color_rgba"), index)).upper()
        if not color and tag:
            color = _rgba_from_argb(card.get("ARGB_COLOR"))
        diameter = 1.75
        weight = 0
        if tag:
            try:
                raw = float(card.get("DIAMETER") or 0)
                if raw > 0:
                    diameter = raw / 100 if raw > 10 else raw
            except (TypeError, ValueError):
                pass
            try:
                weight = int(card.get("WEIGHT") or 0)
            except (TypeError, ValueError):
                weight = 0
        if index in sensors:
            present = sensors[index]
        else:
            exist = _at(task_config.get("filament_exist"), index)
            present = bool(exist) if isinstance(exist, bool) else None
        tray = {
            "id": index,
            "tray_type": material if present is not False else "",
            "tray_color": color if present is not False else "",
            "tray_sub_brands": f"{material} {subtype}".strip() if material else "",
            "tray_vendor": vendor,
            "tray_subtype": subtype,
            "tag_uid": tag,
            "tray_uuid": "",
            "tray_info_idx": "",
            "tray_diameter": round(diameter, 2),
            "tray_weight": weight,
            "remain": -1,
        }
        if present is not None:
            tray["exists"] = present
        trays.append(tray)
    return trays


class ToolheadFilamentTracker:
    """Keeps merged copies of the toolhead filament objects (OpenPrintHQ)."""

    def __init__(self):
        self.enabled = False
        self.sensor_objects: list[str] = []
        self.task_config: dict = {}
        self.detect: dict = {}
        self.sensors: dict[int, bool] = {}
        self._fingerprint: tuple | None = None
        self.active_tool: int | None = None
        self._in_job = False
        self._job_used: set[int] = set()  # from extruders_used
        self._job_active: set[int] = set()  # from the active extruder
        self._job_map: list[int] | None = None  # the file's tools to the toolheads, while the job ran

    def detect_objects(self, object_names: list[str]) -> None:
        names = set(object_names or [])
        self.enabled = TASK_CONFIG_OBJECT in names
        self.sensor_objects = sorted(n for n in names if _sensor_index(n) is not None) if self.enabled else []

    def subscribe_objects(self) -> dict:
        if not self.enabled:
            return {}
        objects: dict = {
            TASK_CONFIG_OBJECT: [
                "filament_type",
                "filament_sub_type",
                "filament_vendor",
                "filament_color_rgba",
                "filament_exist",
                "extruders_used",
                "extruder_map_table",
                "auto_replenish_filament",
            ],
            DETECT_OBJECT: ["info"],
        }
        for name in self.sensor_objects:
            objects[name] = ["filament_detected"]
        return objects

    @property
    def maps_tools(self) -> bool:
        """Whether a file's tools can be sent to other toolheads (firmware with the table)."""
        return self.enabled and isinstance(self.task_config.get("extruder_map_table"), list)

    def install_gcode(self, head: int, vendor: str, material: str, subtype: str, color: str) -> str | None:
        """The G-code that tells the printer which filament is in a toolhead, or None when it has no such toolhead."""
        count = len(self.task_config.get("filament_type") or [])
        kind = re.sub(r"[^A-Z0-9+\-]", "", (material or "").strip().upper())
        rgb = re.fullmatch(r"#?([0-9A-Fa-f]{6})([0-9A-Fa-f]{2})?", (color or "").strip())
        if not self.enabled or not 0 <= head < count or not kind or rgb is None:
            return None
        return (
            f"SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER={head}"
            f' VENDOR="{_quoted(vendor) or "Generic"}" FILAMENT_TYPE={kind} FILAMENT_SUBTYPE="{_quoted(subtype)}"'
            f" COLOR_NUMS=1 COLORS={rgb[1].upper()} MULTI_MODE=0 ALPHA={int(rgb[2] or 'FF', 16)} FORCE=1"
        )

    def print_setup(self, mapping: list[int] | None, settings: dict[str, bool]) -> str | None:
        """The G-code that goes ahead of a print: the toolhead for each of the file's tools, and the settings.

        ``mapping`` holds a toolhead for each filament of the file, -1 for one the plate doesn't use. ``settings`` holds
        only what someone chose (``PRINT_SETTINGS``). None when the mapping names a toolhead the printer doesn't have.
        """
        if not self.enabled:
            return ""
        lines: list[str] = []
        if mapping and self.maps_tools:
            count = len(self.task_config.get("filament_type") or []) or 4
            used = [tool for tool in mapping if tool >= 0]
            if any(tool >= count for tool in used):
                return None
            for tool, head in enumerate(mapping):
                lines.append(
                    f"SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER={tool} MAP_EXTRUDER={head if head >= 0 else tool % count}"
                )
            if used:
                lines.append("SET_PRINT_USED_EXTRUDERS EXTRUDERS=" + ",".join(str(t) for t in sorted(set(used))))
        chosen = [f"{word}={int(settings[key])}" for key, word in PRINT_SETTINGS.items() if key in settings]
        if chosen:
            lines.append("SET_PRINT_PREFERENCES " + " ".join(chosen))
        return "\n".join(lines)

    def start_job(self) -> None:
        """A job started: forget the last job's toolheads, starting from the active one."""
        self._in_job = True
        self._job_used = set()
        self._job_active = {self.active_tool} if self.active_tool is not None else set()
        table = self.task_config.get("extruder_map_table")
        self._job_map = list(table) if isinstance(table, list) else None

    def job_map(self) -> list[int] | None:
        """The toolhead of each of the file's tools in the job, as the printer had it when the job started.

        The firmware sets the table back when a print ends, so it is kept from the start.
        """
        return self._job_map

    def job_toolheads(self) -> list[int]:
        """The toolheads the job used, as far as the printer told us; ends the job.

        ``extruders_used`` is the printer's own record and wins when it named
        any; otherwise the toolheads that were active while it printed.
        """
        used = self._job_used or self._job_active
        self._in_job = False
        return sorted(used)

    def _note_job_tools(self, objects: dict) -> None:
        head = objects.get("toolhead")
        if isinstance(head, dict) and isinstance(head.get("extruder"), str):
            name = head["extruder"].strip()
            if name == "extruder":
                self.active_tool = 0
            elif name.startswith("extruder") and name[8:].isdigit():
                self.active_tool = int(name[8:])
        if not self._in_job:
            return
        if self.active_tool is not None:
            self._job_active.add(self.active_tool)
        task = objects.get(TASK_CONFIG_OBJECT)
        used = task.get("extruders_used") if isinstance(task, dict) else None
        if isinstance(used, list):
            self._job_used.update(i for i, flag in enumerate(used) if flag is True)

    def update(self, objects: dict) -> list[dict] | None:
        """Merge a status frame. The trays when what is loaded changed, else None."""
        if not self.enabled:
            return None
        self._note_job_tools(objects)
        touched = False
        task = objects.get(TASK_CONFIG_OBJECT)
        if isinstance(task, dict):
            self.task_config.update(task)
            touched = True
        detect = objects.get(DETECT_OBJECT)
        if isinstance(detect, dict):
            self.detect.update(detect)
            touched = True
        for name in self.sensor_objects:
            sensor = objects.get(name)
            if isinstance(sensor, dict) and "filament_detected" in sensor:
                index = _sensor_index(name)
                if index is not None:
                    self.sensors[index] = bool(sensor["filament_detected"])
                    touched = True
        if not touched:
            return None
        trays = build_trays(self.task_config, self.detect, self.sensors)
        fingerprint = tuple(
            (
                t["id"],
                t["tray_type"],
                t["tray_color"],
                t["tray_sub_brands"],
                t["tag_uid"],
                t["tray_diameter"],
                t.get("exists"),
            )
            for t in trays
        )
        if fingerprint == self._fingerprint:
            return None
        self._fingerprint = fingerprint
        return trays

    def reset(self) -> None:
        """Forget the last result so the next frame fires again (after a reconnect)."""
        self._fingerprint = None
