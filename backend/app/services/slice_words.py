"""What a slicer says when it gives up, put in words a person can act on."""

import io
import re
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    import trimesh

# The first that fits wins. The slicer's own sentence follows on the next line.
_WORDS = (
    (
        r"not compatible with the plate type|does not support filament",
        "The filament can't be printed on the build plate you chose. Choose another build plate or another filament.",
    ),
    (
        r"print-by-object|object conflicts",
        "The project prints its parts one after another, and two of them stand too close together for this printer. "
        "Open it in OrcaSlicer, move them apart or print them all at once, and upload it again.",
    ),
    (
        r"g-code conflicts",
        "Two parts, or a part and the prime tower, are in each other's way. Open the project in OrcaSlicer, move them "
        "apart, and upload it again.",
    ),
    (
        r"over the boundary|print volume|nothing to slice|unprintable area|does not fit",
        "The model doesn't fit on this printer's bed. Scale it down, split it, or choose a bigger printer.",
    ),
    (
        r"empty first layer",
        "A part doesn't touch the bed, so there is nothing to start on. Turn the model in OrcaSlicer, or slice it there "
        "with supports.",
    ),
    (
        r"unreachable",
        "The slicer doesn't answer. Wait a minute and slice again; if it stays, restart the hub's machine.",
    ),
    (
        r"^failed slicing the model",
        "OrcaSlicer could not slice this file for this printer and gives no reason. Open it in OrcaSlicer on a computer: "
        "it shows what is wrong there.",
    ),
)
_NOISE = re.compile(
    r"\s*Please (?:verify the slicing of all plates (?:in|on)|make sure the 3mf file can be successfully sliced in the "
    r"latest) Orca Slicer(?: before uploading)?\.?",
    re.IGNORECASE,
)


def slice_failure_in_words(said: str) -> str:
    """The reason in plain words with the slicer's own sentence below it, or ``said`` when it needs no help."""
    for pattern, words in _WORDS:
        if re.search(pattern, said, re.IGNORECASE):
            return f"{words}\nThe slicer said: {_NOISE.sub('', said).strip()}"
    return said


def obj_as_stl(content: bytes) -> bytes:
    """An OBJ file's triangles as an STL file. ValueError when there are none in it."""
    import trimesh

    try:
        mesh = cast(
            "trimesh.Trimesh", trimesh.load(io.BytesIO(content), file_type="obj", force="mesh", skip_materials=True)
        )
        faces = len(mesh.faces)
    except Exception as exc:  # noqa: BLE001  whatever the reader trips over, the file can't be used
        raise ValueError("This OBJ file can't be read. Export the model as STL or 3MF and upload that.") from exc
    if not faces:
        raise ValueError("This OBJ file holds no surfaces to slice. Export the model as STL or 3MF and upload that.")
    return cast(bytes, mesh.export(file_type="stl"))
