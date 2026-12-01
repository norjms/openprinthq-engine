"""Matching a printer to the Bambu account's device list by serial."""

from backend.app.services.bambu_cloud_access_code import _find_access_code


def test_matches_serial_case_and_space_insensitively():
    devices = [{"dev_id": " abc123 ", "dev_access_code": " 1234abcd "}]
    assert _find_access_code(devices, "ABC123") == "1234abcd"


def test_no_match_or_empty_code_gives_none():
    devices = [{"dev_id": "OTHER", "dev_access_code": "x"}, {"dev_id": "ABC123", "dev_access_code": ""}, "junk"]
    assert _find_access_code(devices, "ABC123") is None
    assert _find_access_code(None, "ABC123") is None
