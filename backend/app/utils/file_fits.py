"""Whether a sliced file may print on a printer somebody picked for it (OPHQ).

``is_gcode_compatible`` compares two model names and is what "any printer of
this model" goes by. A job for one named printer needs more care in both
directions. The printer may have no model stored, or one a person typed, and
the file carries the slicer's own name for the machine ("Prusa MK4S HF", "Voron
2.4 350"). So a file is only turned away when it is known to be another
machine's: a Bambu Lab file for another make or the other way round, two makes
that differ, or two known machines of one make. Anything else passes.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from backend.app.utils.printer_models import PRINTER_MODEL_ID_MAP, PRINTER_MODEL_MAP, is_gcode_compatible

# How each make's machines are named, for names without the make in them.
_MAKES = {
    "creality": re.compile(r"CREALITY|\bENDER|\bCR-?\d|\bK[12]\b", re.IGNORECASE),
    "snapmaker": re.compile(r"SNAPMAKER", re.IGNORECASE),
    "voron": re.compile(r"VORON", re.IGNORECASE),
    "qidi": re.compile(r"QIDI", re.IGNORECASE),
    "sovol": re.compile(r"SOVOL|\bSV0\d", re.IGNORECASE),
    "ratrig": re.compile(r"RAT ?RIG", re.IGNORECASE),
    "vzbot": re.compile(r"VZBOT", re.IGNORECASE),
    "flashforge": re.compile(r"FLASH ?FORGE|\bADVENTURER", re.IGNORECASE),
    "elegoo": re.compile(r"ELEGOO|\bNEPTUNE|\bCENTAURI", re.IGNORECASE),
    "flsun": re.compile(r"FL ?SUN", re.IGNORECASE),
    "anycubic": re.compile(r"ANYCUBIC|\bKOBRA", re.IGNORECASE),
    # Last: MINI and XL alone are Prusas, "Kobra 3 XL" isn't.
    "prusa": re.compile(r"PRUSA|\b(MK[234](\.[59])?S?\+?|MINI|XL|CORE ?ONE)(\b|$)", re.IGNORECASE),
}
# Words that don't tell one machine from another: the make, and what a slicer
# adds for a high-flow nozzle, input shaping or a multi-material unit.
_FILLER = frozenset(
    [
        "ORIGINAL",
        "PRUSA",
        "RESEARCH",
        "CREALITY",
        "SNAPMAKER",
        "VORON",
        "QIDI",
        "SOVOL",
        "ELEGOO",
        "ANYCUBIC",
        "FLSUN",
        "HF",
        "IS",
        "MMU",
        "MMU2",
        "MMU2S",
        "MMU3",
    ]
)
_OTHER_MACHINES = "MK2S MK2.5 MK2.5S MK3 MK3S MK3.5 MK3.5S MK3.9 MK3.9S MK4 MK4S MINI XL COREONE CORE-ONE-L U1 J1 J1S A150 A250 A350 ARTISAN"

_BAMBU = frozenset(
    name.upper().replace(" ", "").replace("-", "")
    for name in (*PRINTER_MODEL_ID_MAP.values(), *PRINTER_MODEL_MAP.values())
)


def is_bambu_model(model: str | None) -> bool:
    """Whether a model name or internal code is one of Bambu Lab's."""
    if not model:
        return False
    raw = model.strip()
    short = PRINTER_MODEL_ID_MAP.get(raw, raw)
    return raw.lower().startswith("bambu") or short.upper().replace(" ", "").replace("-", "") in _BAMBU


def _machine(model: str) -> str:
    """The machine a name stands for: "Creality Ender-3 V3 KE" and "creality_ender3_v3_ke" are ENDER3V3KE."""
    words = [w for w in re.split(r"[^A-Z0-9.]+", model.upper()) if w]
    return "".join([w for w in words if w not in _FILLER] or words)


def _make(model: str) -> str | None:
    spaced = model.replace("_", " ")
    return next((make for make, names in _MAKES.items() if names.search(spaced)), None)


@lru_cache(maxsize=1)
def _known_machines() -> frozenset[str]:
    from backend.app.services.klipper.profiles import KLIPPER_PROFILES

    return frozenset(_machine(key) for key in (*KLIPPER_PROFILES, *_OTHER_MACHINES.split()))


def same_machine(a: str | None, b: str | None) -> bool:
    """Two names for one machine, whoever wrote them."""
    if not a or not b:
        return False
    if is_bambu_model(a) or is_bambu_model(b):
        return is_gcode_compatible(a, b)
    return _machine(a) == _machine(b)


def why_file_does_not_fit(sliced_for: str | None, printer) -> str | None:
    """Why a file sliced for one machine must not print on this printer, or None.

    A file that doesn't say what it was sliced for passes: there is nothing to
    compare it with.
    """
    from backend.app.services import printer_capabilities as caps

    if not sliced_for:
        return None
    kind = caps.transport_of(printer)
    if kind == caps.TRANSPORT_OBICO:  # its model is the printer's id at Obico, and what stands behind it isn't known
        return None
    model = getattr(printer, "model", None) or None
    name = getattr(printer, "name", None) or "this printer"
    if model and (is_gcode_compatible(sliced_for, model) or same_machine(sliced_for, model)):
        return None
    bambu_file, bambu_printer = is_bambu_model(sliced_for), kind == caps.TRANSPORT_BAMBU
    if bambu_printer:
        # A name too new for our list says nothing, unless the file is plainly another make's.
        fits = _make(sliced_for) is None and not (bambu_file and is_bambu_model(model))
    elif bambu_file:
        fits = False
    else:
        make = _make(sliced_for)
        others = _make(model) if model else ("prusa" if printer.connection_type == caps.CONNECTION_PRUSALINK else None)
        if make and others and make != others:
            fits = False
        else:
            fits = not (model and {_machine(sliced_for), _machine(model)} <= _known_machines())
    if fits:
        return None
    if not model:
        return f"The file was sliced for {sliced_for}, which {name} is not"
    shown = PRINTER_MODEL_ID_MAP.get(model) or model
    return f"The file was sliced for {sliced_for}, and {name} is {_a(shown)} {shown}"


def _a(word: str) -> str:
    # "an MK4S", "an H2D", "an A1", but "a U1" and "a P1S".
    return "an" if word[:1].upper() in "AEIO" or re.match(r"[FHLMNRSX](\d|[A-Z]\d|L$)", word.upper()) else "a"


GCODE_ENDINGS = (".gcode", ".bgcode", ".gco", ".g")
_SAYS_MODEL = re.compile(rb"printer_model\s*=\s*([^\r\n\x00]{1,80})")
_ENDS = 256 * 1024


def model_in_gcode(path: str | Path) -> str | None:
    """The machine a G-code file (plain or Prusa's binary) says it was sliced for.

    Slicers write their settings at the start or the end of the file, so only
    those are read.
    """
    try:
        p = Path(path)
        stat = p.stat()
    except OSError:
        return None
    return _model_in_gcode(str(p), stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=512)
def _model_in_gcode(path: str, _changed: int, size: int) -> str | None:
    from backend.app.utils.printer_models import normalize_printer_model

    try:
        with open(path, "rb") as f:
            found = _SAYS_MODEL.search(f.read(_ENDS))
            if not found and size > _ENDS:
                f.seek(max(_ENDS, size - _ENDS))
                found = _SAYS_MODEL.search(f.read(_ENDS))
    except OSError:
        return None
    return normalize_printer_model(found.group(1).decode("utf-8", "replace").strip().strip('"')) if found else None


def sliced_for(archive, library_file) -> str | None:
    """The machine a job's file was sliced for: what is stored, else what plain G-code says itself."""
    if archive is not None:
        if isinstance(archive.sliced_for_model, str) and archive.sliced_for_model:
            return archive.sliced_for_model
        source = archive
    elif library_file is not None:
        stored = (library_file.file_metadata or {}).get("sliced_for_model")
        if stored:
            return stored
        source = library_file
    else:
        return None
    name = str(getattr(source, "file_path", "") or "")
    if not name.lower().endswith(GCODE_ENDINGS):
        return None
    from backend.app.core.config import settings

    path = Path(name)
    return model_in_gcode(path if path.is_absolute() else settings.base_dir / name)
