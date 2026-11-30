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

The tracker turns these into AMS-shaped trays (``id`` is the toolhead index,
``exists`` the filament sensor) so the Spoolman sync can treat each toolhead as
a slot. Nothing is written to ``raw_data["ams"]``: the toolheads are not an AMS
and the scheduler's remap would read them as one.
"""

from __future__ import annotations

TASK_CONFIG_OBJECT = "print_task_config"
DETECT_OBJECT = "filament_detect"
_SENSOR_PREFIX = "filament_motion_sensor e"
_SENSOR_SUFFIX = "_filament"

_NONE = {"", "NONE", "NULL", "UNKNOWN"}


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


def _sensor_index(name: str) -> int | None:
    if not (name.startswith(_SENSOR_PREFIX) and name.endswith(_SENSOR_SUFFIX)):
        return None
    middle = name[len(_SENSOR_PREFIX) : -len(_SENSOR_SUFFIX)]
    return int(middle) if middle.isdigit() else None


def build_trays(task_config: dict, detect: dict, sensors: dict[int, bool]) -> list[dict]:
    """AMS-shaped trays, one per toolhead, from the merged objects."""
    types = task_config.get("filament_type")
    count = len(types) if isinstance(types, list) else 0
    info = detect.get("info") if isinstance(detect.get("info"), list) else []
    count = max(count, len(info))
    trays: list[dict] = []
    for index in range(count):
        card = _at(info, index) if isinstance(_at(info, index), dict) else {}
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
            ],
            DETECT_OBJECT: ["info"],
        }
        for name in self.sensor_objects:
            objects[name] = ["filament_detected"]
        return objects

    def update(self, objects: dict) -> list[dict] | None:
        """Merge a status frame. The trays when what is loaded changed, else None."""
        if not self.enabled:
            return None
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
