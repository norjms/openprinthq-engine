"""What a slicer says when it gives up, in words, and OBJ files as STL (OPHQ-346)."""

import pytest

from backend.app.services.slice_words import obj_as_stl, slice_failure_in_words


@pytest.mark.parametrize(
    ("said", "words"),
    [
        (
            "Filaments are not compatible with the plate type. Please verify the slicing of all plates in Orca Slicer "
            "before uploading.",
            "Choose another build plate",
        ),
        ("Some objects are located over the boundary of the heated bed.", "doesn't fit on this printer's bed"),
        ("Slicer sidecar unreachable: All connection attempts failed", "doesn't answer"),
        (
            "Failed slicing the model. Please verify the slicing of all plates on Orca Slicer before uploading.",
            "Open it",
        ),
    ],
)
def test_a_failure_says_what_to_do_and_keeps_the_slicers_words(said, words):
    out = slice_failure_in_words(said)
    first, second = out.split("\n")
    assert words in first
    assert second.startswith("The slicer said: " + said.split(".")[0])
    assert "Please verify" not in out


def test_words_that_need_no_help_stay():
    assert slice_failure_in_words("Choose a printer.") == "Choose a printer."


def test_an_obj_becomes_an_stl():
    obj = b"v 0 0 0\nv 10 0 0\nv 0 10 0\nv 0 0 10\nf 1 3 2\nf 1 2 4\nf 2 3 4\nf 3 1 4\n"
    stl = obj_as_stl(obj)
    assert int.from_bytes(stl[80:84], "little") == 4  # a binary STL with its four triangles


@pytest.mark.parametrize("content", [b"", b"# nothing here\n", b"v 0 0 0\n"])
def test_an_obj_without_surfaces_is_refused_in_words(content):
    with pytest.raises(ValueError, match="OBJ file"):
        obj_as_stl(content)
