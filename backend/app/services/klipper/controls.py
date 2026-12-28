"""What a Klipper printer's own config offers to the hub's controls.

Klipper configs name things however their author liked: a chamber light can be
``[output_pin caselight]`` on a Voron, ``[led cavity_led]`` on a Snapmaker U1,
``[neopixel chamber]`` on a self-build, or a ``LIGHTS_ON`` / ``LIGHTS_OFF``
macro pair. The same goes for the chamber temperature sensor. Nothing here
hardcodes one machine's names. On connect the client reads the printer's object
list and ``configfile.settings`` and this module works out, for *that* printer:

- the light: every light-like object or macro pair it has (the candidates),
  and the command form each one takes (SET_LED with the channels that LED
  really has, SET_PIN with the pin's own scale, or the macro pair);
- the chamber sensor candidates;
- the extruders (``extruder``, ``extruder1``, …), so each tool's heater is set
  by name rather than whichever tool happens to be active;
- the levelling command, only when its Klipper module is configured;
- whether bed mesh, input shaper calibration and a Z offset save exist;
- the macro that resumes a print after a power cut, when its config has one.

A light or chamber sensor is only chosen without asking when exactly one
candidate fits. With several, or none, nothing is chosen and the printer's
settings offer the candidates (``klipper_overrides``) so the user picks. A pick
that names an object the printer no longer has is ignored.

Pure functions only: no I/O, so it is unit-tested against recorded configs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Klipper object types that are lights by nature.
LED_TYPES = ("led", "neopixel", "dotstar", "pca9533", "pca9632")

# Name fragments that say "this is a light".
_LIGHT_WORDS = ("light", "lamp", "caselight", "case_light")
# Name fragments that say where it is (only counted together with a light type
# or the word "led", never alone: "chamber" alone is as likely a sensor or fan).
_PLACE_WORDS = ("cavity", "chamber", "enclosure", "case", "frame", "cabinet")
# Name fragments that mean the object is NOT a room light, whatever else the
# name says. The U1's ``output_pin e0_heat_sw`` switches a heater: picking an
# output pin by position rather than by name would turn heaters on and off.
_NOT_LIGHT = (
    "heat",
    "fan",
    "_sw",
    "switch",
    "status",
    "logo",
    "sb_",
    "nozzle",
    "knob",
    "display",
    "toolhead",
    "printhead",
    "hotend",
    "beeper",
    "buzzer",
    "power",
    "relay",
    "psu",
    "pump",
    "valve",
    "motor",
    "probe",
    "filament",
)

# Chamber temperature: names that say "the air inside the enclosure".
_CHAMBER_WORDS = ("chamber", "cavity", "enclosure", "cabinet")
_CHAMBER_TYPES = ("heater_generic", "temperature_fan", "temperature_sensor")

# Override value meaning "this printer has no light / no chamber sensor".
NONE_CHOICE = "none"


@dataclass(frozen=True)
class LightTarget:
    """One way to switch a light: an object, or an ON/OFF macro pair."""

    key: str  # stable id stored in overrides: "led cavity_led", "macro LIGHTS_ON/LIGHTS_OFF"
    label: str  # what the settings dropdown shows
    on_gcode: str
    off_gcode: str
    # Moonraker object to subscribe to for the on/off state, None for macros.
    state_object: str | None = None


@dataclass
class KlipperControls:
    """What this printer offers. ``light`` / ``chamber_object`` are the ones in use."""

    light: LightTarget | None = None
    light_candidates: list[LightTarget] = field(default_factory=list)
    light_source: str = "none"  # "auto" | "chosen" | "none"
    chamber_object: str | None = None
    chamber_candidates: list[str] = field(default_factory=list)
    chamber_source: str = "none"
    extruders: list[str] = field(default_factory=list)
    level_command: str | None = None
    level_label: str | None = None
    bed_mesh: bool = False
    input_shaper: bool = False
    z_offset_apply: str | None = None
    power_loss_resume: str | None = None

    def as_status(self) -> dict[str, Any]:
        """The ``klipper_controls`` block of the printer status response."""
        return {
            "light": self.light.key if self.light else None,
            "light_label": self.light.label if self.light else None,
            "light_source": self.light_source,
            "light_candidates": [{"key": c.key, "label": c.label} for c in self.light_candidates],
            "light_needs_choice": self.light is None and self.light_source != "chosen" and bool(self.light_candidates),
            "chamber": self.chamber_object,
            "chamber_source": self.chamber_source,
            "chamber_candidates": list(self.chamber_candidates),
            "chamber_needs_choice": (
                self.chamber_object is None and self.chamber_source != "chosen" and bool(self.chamber_candidates)
            ),
            "extruders": list(self.extruders),
            "level": {"command": self.level_command, "label": self.level_label} if self.level_command else None,
            "bed_mesh": self.bed_mesh,
            "input_shaper": self.input_shaper,
            "z_offset_apply": self.z_offset_apply,
            "power_loss_resume": self.power_loss_resume,
        }


def _split(obj: str) -> tuple[str, str]:
    """``"led cavity_led"`` → ``("led", "cavity_led")``; ``"fan"`` → ``("fan", "")``."""
    kind, _, name = obj.partition(" ")
    return kind.lower(), name.strip()


def _excluded(name: str) -> bool:
    low = name.lower()
    return any(w in low for w in _NOT_LIGHT)


def _settings_for(settings: dict, obj: str) -> dict:
    v = settings.get(obj.lower())
    return v if isinstance(v, dict) else {}


def _fmt(v: float) -> str:
    return f"{v:g}" if v != int(v) else str(int(v))


def _led_channels(kind: str, cfg: dict) -> list[str]:
    """The colour channels this LED really has, in SET_LED parameter names."""
    if kind == "led":
        chans = [c.upper() for c in ("red", "green", "blue", "white") if cfg.get(f"{c}_pin")]
        return chans or ["RED", "GREEN", "BLUE", "WHITE"]
    if kind == "neopixel":
        order = cfg.get("color_order")
        if isinstance(order, (list, tuple)):
            order = "".join(str(o) for o in order)
        letters = set(str(order or "GRB").upper())
        chans = [n for letter, n in (("R", "RED"), ("G", "GREEN"), ("B", "BLUE"), ("W", "WHITE")) if letter in letters]
        return chans or ["RED", "GREEN", "BLUE"]
    if kind == "dotstar":
        return ["RED", "GREEN", "BLUE"]
    return ["RED", "GREEN", "BLUE", "WHITE"]  # pca9533 / pca9632


def _light_from_object(obj: str, settings: dict) -> LightTarget | None:
    kind, name = _split(obj)
    if not name or _excluded(name):
        return None
    low = name.lower()
    cfg = _settings_for(settings, obj)
    if kind in LED_TYPES:
        chans = _led_channels(kind, cfg)
        on = " ".join(f"{c}=1" for c in chans)
        off = " ".join(f"{c}=0" for c in chans)
        return LightTarget(
            key=obj,
            label=f"{name} ({kind})",
            on_gcode=f"SET_LED LED={name} {on}",
            off_gcode=f"SET_LED LED={name} {off}",
            state_object=obj,
        )
    if kind == "output_pin":
        # An output pin is anything at all (a heater switch on the U1), so only
        # one whose own name says it is a light counts.
        if not (any(w in low for w in _LIGHT_WORDS) or ("led" in low and any(w in low for w in _PLACE_WORDS))):
            return None
        try:
            scale = float(cfg.get("scale", 1.0) or 1.0)
        except (TypeError, ValueError):
            scale = 1.0
        return LightTarget(
            key=obj,
            label=f"{name} (output pin)",
            on_gcode=f"SET_PIN PIN={name} VALUE={_fmt(scale)}",
            off_gcode=f"SET_PIN PIN={name} VALUE=0",
            state_object=obj,
        )
    return None


_MACRO_ON = re.compile(r"^(?P<stem>.*?)(?P<sep>_?)ON$", re.IGNORECASE)


def _light_macros(objects: list[str]) -> list[LightTarget]:
    """``LIGHTS_ON`` / ``LIGHTS_OFF`` style macro pairs whose name says light."""
    macros = {}
    for obj in objects:
        kind, name = _split(obj)
        if kind == "gcode_macro" and name and not name.startswith("_"):
            macros[name.upper()] = name
    found = []
    for upper, name in sorted(macros.items()):
        m = _MACRO_ON.match(upper)
        if not m or not m.group("stem"):
            continue
        stem = m.group("stem")
        if not any(w.upper() in stem for w in _LIGHT_WORDS) or _excluded(stem):
            continue
        off_upper = f"{stem}{m.group('sep')}OFF"
        if off_upper not in macros:
            continue
        off = macros[off_upper]
        found.append(
            LightTarget(
                key=f"macro {name}/{off}",
                label=f"{name} / {off} (macros)",
                on_gcode=name,
                off_gcode=off,
            )
        )
    return found


def light_candidates(objects: list[str], settings: dict) -> list[LightTarget]:
    """Every light this printer has: objects first, then macro pairs."""
    out = [t for t in (_light_from_object(o, settings) for o in objects) if t]
    out.extend(_light_macros(objects))
    return out


def chamber_candidates(objects: list[str]) -> list[str]:
    """Temperature objects whose name says they measure the enclosure air."""
    out = []
    for prefix in _CHAMBER_TYPES:  # heater first: it also has a target
        for o in objects:
            kind, name = _split(o)
            if kind == prefix and any(w in name.lower() for w in _CHAMBER_WORDS):
                out.append(o)
    return out


def _extruders(objects: list[str]) -> list[str]:
    found = [o for o in objects if re.fullmatch(r"extruder\d*", o)]

    def idx(n: str) -> int:
        return int(n[len("extruder") :] or 0)

    return sorted(found, key=idx)


def _z_offset_apply(settings: dict) -> str | None:
    z = settings.get("stepper_z")
    if not isinstance(z, dict):
        return None
    endstop = str(z.get("endstop_pin", "")).lower()
    if endstop.startswith("probe:"):
        return "Z_OFFSET_APPLY_PROBE"
    if "position_endstop" in z:
        return "Z_OFFSET_APPLY_ENDSTOP"
    return None


_AFTER_POWER_LOSS = re.compile(
    r"(?=.*(?:RESUME|RESTORE|RECOVER|CONTINUE))(?=.*(?:INTERRUPT|OUTAGE|PLR|POWER_?(?:LOSS|LOST|FAIL|CUT)))"
    r"(?!.*(?:CLEAR|SAVE|ENABLE|DISABLE|TEST|CHECK|CANCEL|SETUP|CONFIG))[A-Z]"
)


def _power_loss_resume(objects: list[str]) -> str | None:
    """The macro whose name says it resumes a print after a power cut (``RESUME_INTERRUPTED``). None when there are
    several: which one is right is not for a program to guess."""
    found = [n for k, n in map(_split, objects) if k == "gcode_macro" and _AFTER_POWER_LOSS.match(n.upper())]
    return found[0] if len(found) == 1 else None


def _pick(choice: str | None, candidates: list, key_of, auto_from: list | None = None) -> tuple[Any, str]:
    """Apply the user's pick, else auto-pick only when exactly one fits.

    ``auto_from`` narrows what may be picked without asking (defaults to all
    candidates); a pick from settings may name any candidate.
    """
    if choice == NONE_CHOICE:
        return None, "chosen"
    if choice:
        for c in candidates:
            if key_of(c) == choice:
                return c, "chosen"
        # The picked object is gone from the config: fall through to auto.
    pool = candidates if auto_from is None else auto_from
    if len(pool) == 1:
        return pool[0], "auto"
    return None, "none"


def discover(objects: list[str], settings: dict | None, overrides: dict | None = None) -> KlipperControls:
    """Work out this printer's controls from its object list + config."""
    settings = settings or {}
    overrides = overrides or {}
    names = set(objects)
    lights = light_candidates(objects, settings)
    # A macro pair usually just wraps the light object, so when the printer has
    # exactly one light object that one is used; macros are picked without
    # asking only on a printer whose light is reachable through macros alone.
    light_objects = [t for t in lights if t.state_object]
    light, light_source = _pick(
        overrides.get("light"), lights, lambda t: t.key, light_objects if light_objects else lights
    )
    chambers = chamber_candidates(objects)
    chamber, chamber_source = _pick(overrides.get("chamber"), chambers, lambda s: s)

    if "quad_gantry_level" in names:
        level = ("QUAD_GANTRY_LEVEL", "Quad Gantry Level")
    elif "z_tilt" in names or "z_tilt_ng" in names:
        level = ("Z_TILT_ADJUST", "Z Tilt Adjust")
    elif "delta_calibrate" in names or "delta_calibrate" in settings:
        level = ("DELTA_CALIBRATE", "Delta Calibrate")
    else:
        level = (None, None)

    return KlipperControls(
        light=light,
        light_candidates=lights,
        light_source=light_source,
        chamber_object=chamber,
        chamber_candidates=chambers,
        chamber_source=chamber_source,
        extruders=_extruders(objects),
        level_command=level[0],
        level_label=level[1],
        bed_mesh="bed_mesh" in names,
        input_shaper="resonance_tester" in names or "resonance_tester" in settings,
        z_offset_apply=_z_offset_apply(settings),
        power_loss_resume=_power_loss_resume(objects),
    )


def light_is_on(status: dict | None) -> bool | None:
    """On/off from a light object's status (output_pin ``value`` / LED ``color_data``)."""
    if not isinstance(status, dict):
        return None
    if "value" in status:
        try:
            return float(status["value"]) > 0
        except (TypeError, ValueError):
            return None
    data = status.get("color_data")
    if isinstance(data, list):
        for px in data:
            if isinstance(px, (list, tuple)) and any(isinstance(c, (int, float)) and c > 0 for c in px):
                return True
        return False
    return None
