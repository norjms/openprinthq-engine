"""Which files may print on a printer somebody picked (utils/file_fits.py)."""

from types import SimpleNamespace

import pytest

from backend.app.utils import file_fits


def _printer(connection="bambu", model=None, name="P"):
    return SimpleNamespace(connection_type=connection, model=model, name=name)


@pytest.mark.parametrize(
    ("sliced_for", "connection", "model"),
    [
        (None, "bambu", "H2D"),  # nothing to compare
        ("H2D", "bambu", "H2D"),
        ("H3C", "bambu", "N10"),  # the printer's code for the same machine
        ("X1C", "bambu", "P1S"),  # one family
        ("X9", "bambu", None),
        ("X9", "bambu", "N99"),  # both too new for our lists
        ("Snapmaker U1", "klipper", "Snapmaker U1"),
        ("Snapmaker U1", "klipper", None),
        ("Voron 2.4 350", "klipper", "voron_2.4_350"),
        ("Creality Ender-3 V3 KE", "klipper", "creality_ender3_v3_ke"),
        ("Voron 0.1", "klipper", "voron_v0"),  # one make, a name we don't know
        ("My own machine", "klipper", "voron_2.4_350"),
        ("Prusa MK4S HF", "prusalink", "MK4S"),
        ("MK4S", "prusalink", None),
        ("Prusa XL 5T", "prusalink", None),
        ("H2D", "obico", "12345"),  # Obico keeps its own printer id there
    ],
)
def test_goes_through(sliced_for, connection, model):
    assert file_fits.why_file_does_not_fit(sliced_for, _printer(connection, model)) is None


@pytest.mark.parametrize(
    ("sliced_for", "connection", "model"),
    [
        ("H2D", "bambu", "H2C"),
        ("H2D", "bambu", "N10"),
        ("H2D", "klipper", "Snapmaker U1"),
        ("H2D", "klipper", None),
        ("H2D", "prusalink", None),  # the MK4S that has no model stored
        ("Snapmaker U1", "bambu", "H2D"),
        ("Snapmaker U1", "bambu", None),
        ("Snapmaker U1", "prusalink", None),
        ("Snapmaker U1", "klipper", "voron_2.4_350"),
        ("Creality K1 Max", "klipper", "creality_k1"),
        ("Voron 2.4 350", "klipper", "voron_2.4_300"),
        ("Prusa XL", "prusalink", "MK4S"),
        ("Creality Ender-3 V3", "octoprint", "Prusa MK3S"),
    ],
)
def test_is_turned_away(sliced_for, connection, model):
    assert file_fits.why_file_does_not_fit(sliced_for, _printer(connection, model))


def test_the_reason_names_both():
    assert (
        file_fits.why_file_does_not_fit("H2D", _printer("klipper", "Snapmaker U1", "Shelf"))
        == "The file was sliced for H2D, and Shelf is a Snapmaker U1"
    )
    assert (
        file_fits.why_file_does_not_fit("H2D", _printer("prusalink", None, "MK4S"))
        == "The file was sliced for H2D, which MK4S is not"
    )
    assert file_fits.why_file_does_not_fit("H2D", _printer("bambu", "N10", "Left")).endswith("Left is an H3C")


@pytest.mark.parametrize(
    ("content", "model"),
    [
        (b"; HEADER\nG28\n" + b"G1 X1\n" * 100_000 + b"; printer_model = Snapmaker U1\n", "Snapmaker U1"),
        (b"; printer_model = Bambu Lab H2D\nG28\n", "H2D"),
        (b"GCDE\x01\x00printer_model=MK4S\nnozzle_diameter=0.4\n\x00\x01", "MK4S"),
        (b"G28\nG1 X1\n", None),
    ],
)
def test_plain_gcode_says_its_machine(tmp_path, content, model):
    f = tmp_path / "part.gcode"
    f.write_bytes(content)
    assert file_fits.model_in_gcode(f) == model
    lib = SimpleNamespace(file_metadata=None, file_path=str(f))
    assert file_fits.sliced_for(None, lib) == model


def test_what_is_stored_comes_first(tmp_path):
    lib = SimpleNamespace(file_metadata={"sliced_for_model": "H2D"}, file_path=str(tmp_path / "gone.gcode"))
    assert file_fits.sliced_for(None, lib) == "H2D"
    assert file_fits.model_in_gcode(tmp_path / "gone.gcode") is None
