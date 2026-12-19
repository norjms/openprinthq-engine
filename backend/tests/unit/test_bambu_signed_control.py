"""Unit tests for the OBN signed-control outcome parsing and printer CA seeding."""

import json
import types

from backend.app.services import bambu_signed_control as sc
from backend.app.services.print_scheduler import _signed_start_refused, _signed_start_sent_at


def _ev(kind, **kw):
    return json.dumps({"_kind": kind, **kw})


def _reply(command, seq, **body):
    return _ev("local_message", dev_id="X", msg=json.dumps({"print": {"command": command, "sequence_id": seq, **body}}))


def test_accepted_reply():
    out = "\n".join(
        [
            _ev("session_ready", got=True),
            _ev("send_raw_rc", rc=0, iter=0),
            _reply("gcode_line", "2795", result="SUCCESS"),  # someone else's
            _reply("gcode_line", "31337", result="SUCCESS", reason="SUCCESS", err_code=0),
        ]
    )
    r = sc.parse_runner_output(out, "gcode_line", "31337")
    assert r.accepted is True
    assert r.stage == "reply"


def test_verify_failed_reply():
    out = "\n".join(
        [
            _ev("session_ready", got=True),
            _ev("send_raw_rc", rc=0, iter=0),
            _reply("project_file", "20000", result="failed", reason="mqtt message verify failed", err_code=84033551),
        ]
    )
    r = sc.parse_runner_output(out, "project_file", "20000")
    assert r.accepted is False
    assert r.err_code == 84033551
    assert r.reason == "mqtt message verify failed"


def test_a_query_answered_without_a_verify_error_counts_as_accepted():
    # The H3C's answer to a signed extrusion_cali_get with no saved profiles.
    out = "\n".join(
        [
            _ev("session_ready", got=True),
            _ev("send_raw_rc", rc=0, iter=0),
            _reply("extrusion_cali_get", "20003", result="fail", reason="Cann't find"),
        ]
    )
    r = sc.parse_runner_output(out, "extrusion_cali_get", "20003")
    assert r.accepted is True
    assert r.reason == "Cann't find"


def test_low_sequence_id_refusal_is_a_refusal():
    out = "\n".join(
        [
            _ev("session_ready", got=True),
            _ev("send_raw_rc", rc=0, iter=0),
            _reply("extrusion_cali_get", "3", result="fail", reason="mqtt message verify failed", err_code=84033545),
        ]
    )
    r = sc.parse_runner_output(out, "extrusion_cali_get", "3")
    assert r.accepted is False
    assert r.err_code == 84033545


def test_session_never_connected_is_a_failure_even_with_exit_0():
    # What plugin_runner printed when printer.cer was missing.
    out = "\n".join(
        [
            _ev("connect_printer_call", rc=-2),
            _ev("session_ready", got=False),
            _ev("send_raw_rc", rc=-1, iter=0),
            _ev("finished", status=6),
        ]
    )
    r = sc.parse_runner_output(out, "project_file", "20000")
    assert r.accepted is False
    assert r.stage == "connect"


def test_published_without_answer_is_unknown():
    out = "\n".join([_ev("session_ready", got=True), _ev("send_raw_rc", rc=0, iter=0)])
    r = sc.parse_runner_output(out, "project_file", "20000")
    assert r.accepted is None
    assert r.stage == "no_reply"


def test_ensure_printer_ca_seeds_and_refreshes(tmp_path, monkeypatch):
    src = tmp_path / "src.cer"
    src.write_bytes(b"CA-BUNDLE")
    data = tmp_path / "obn"
    monkeypatch.setattr(sc, "PRINTER_CA_SOURCE", src)
    monkeypatch.setattr(sc, "DATA_DIR", data)
    monkeypatch.setattr(sc, "_PRINTER_CA", data / "printer.cer")
    assert sc.ensure_printer_ca()
    assert (data / "printer.cer").read_bytes() == b"CA-BUNDLE"
    (data / "printer.cer").write_bytes(b"old")
    assert sc.ensure_printer_ca()
    assert (data / "printer.cer").read_bytes() == b"CA-BUNDLE"


def test_bundled_printer_ca_is_present():
    text = sc.PRINTER_CA_SOURCE.read_text()
    assert text.count("BEGIN CERTIFICATE") >= 2


def test_signed_start_helpers_read_printer_state():
    st = types.SimpleNamespace(signed_project_file_at=95.0, signed_project_file_refused_at=97.0)
    assert _signed_start_sent_at(st, 100.0) == 95.0
    assert _signed_start_refused(st, 95.0) is True
    assert _signed_start_refused(st, 98.0) is False, "a refusal from an earlier send"
    assert _signed_start_sent_at(types.SimpleNamespace(signed_project_file_at=-500.0), 100.0) is None
    assert _signed_start_sent_at(types.SimpleNamespace(signed_project_file_at=None), 100.0) is None
    assert _signed_start_sent_at(types.SimpleNamespace(), 100.0) is None, "a direct publish"
    assert _signed_start_refused(types.SimpleNamespace(), 0.0) is False
