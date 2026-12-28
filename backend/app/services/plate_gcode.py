"""The G-code of one plate of a sliced 3MF, for the printers that take only plain G-code (OpenPrintHQ).

The desktop app sends every printer's plates as ``.gcode.3mf``, which keeps the pictures and the filaments with the
G-code. Bambu's printers print that file. Klipper, PrusaLink and the others get the G-code inside it.
"""

from __future__ import annotations

import re
import shutil
import tempfile
import zipfile
from pathlib import Path


def is_sliced_3mf(filename: str) -> bool:
    return filename.lower().endswith(".gcode.3mf")


def plain_name(filename: str) -> str:
    """The name the printer shows: the file's own, as G-code."""
    return filename[: -len(".3mf")] if is_sliced_3mf(filename) else filename


def extract(path: Path, plate_id: int | None = None) -> Path:
    """Write the plate's G-code to a temporary file, which the caller deletes. The first plate when none is named.

    ValueError says what is wrong with the file.
    """
    try:
        with zipfile.ZipFile(path) as z:
            plates = {int(m[1]): n for n in z.namelist() if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n))}
            if not plates:
                raise ValueError("The file holds no sliced plate")
            if plate_id is not None and plate_id not in plates and len(plates) > 1:
                raise ValueError(f"The file holds no plate {plate_id}")
            name = plates.get(plate_id or min(plates)) or plates[min(plates)]
            with z.open(name) as src, tempfile.NamedTemporaryFile(suffix=".gcode", delete=False) as out:
                shutil.copyfileobj(src, out, 1 << 20)
                return Path(out.name)
    except zipfile.BadZipFile as e:
        raise ValueError("The file is damaged") from e
