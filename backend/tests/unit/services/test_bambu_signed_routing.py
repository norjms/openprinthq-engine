"""Every ``print`` command goes through the OBN signer when Developer Mode is off."""

import json
from unittest.mock import MagicMock, patch

import pytest

from backend.app.services.bambu_mqtt import BambuMQTTClient


@pytest.fixture
def client():
    c = BambuMQTTClient(ip_address="192.168.1.100", serial_number="TEST123", access_code="12345678")
    c._client = MagicMock()
    c.state.connected = True
    return c


@pytest.fixture
def signer():
    with patch("backend.app.services.bambu_signed_control.send_signed", return_value=True) as send:
        yield send


def _signed_commands(signer):
    return [call.args[3] for call in signer.call_args_list]


def _direct_payloads(client):
    return [json.loads(call.args[1]) for call in client._client.publish.call_args_list]


@pytest.mark.parametrize(
    "action, command",
    [
        (lambda c: c.pause_print(), "pause"),
        (lambda c: c.resume_print(), "resume"),
        (lambda c: c.stop_print(), "stop"),
        (lambda c: c.clear_hms_errors(), "clean_print_error"),
        (lambda c: c.set_print_speed(2), "print_speed"),
        (lambda c: c.select_extruder(0), "select_extruder"),
        (lambda c: c.ams_control("pause"), "ams_control"),
        (lambda c: c._prime_kprofile_request(), "extrusion_cali_get"),
        (lambda c: c.send_gcode("M400"), "gcode_line"),
    ],
)
def test_print_commands_are_signed_when_developer_mode_is_off(client, signer, action, command):
    client.state.developer_mode = False
    action(client)
    signed = [c["print"]["command"] for c in _signed_commands(signer)]
    assert command in signed
    assert not [p for p in _direct_payloads(client) if (p.get("print") or {}).get("command") == command]


def test_a_signed_command_never_carries_a_sequence_id_below_2000(client, signer):
    # The firmware answers a signed frame with sequence_id < 2000 with 84033545.
    client.state.developer_mode = False
    client.pause_print()  # sends sequence_id "0"
    client._prime_kprofile_request()  # uses the client's own counter
    client.send_gcode("M400")
    for sent in _signed_commands(signer):
        assert int(sent["print"]["sequence_id"]) >= 2000, sent


def test_developer_mode_on_publishes_directly(client, signer):
    client.state.developer_mode = True
    client.pause_print()
    signer.assert_not_called()
    assert _direct_payloads(client)[0]["print"]["command"] == "pause"


def test_unknown_developer_mode_publishes_directly(client, signer):
    client.state.developer_mode = None
    client.stop_print()
    signer.assert_not_called()


def test_other_namespaces_stay_direct(client, signer):
    # The signer only signs "print"; light and status requests are answered unsigned.
    client.state.developer_mode = False
    client.set_chamber_light(True)
    client._request_push_all()
    signer.assert_not_called()


def test_signer_unavailable_falls_back_to_direct(client):
    client.state.developer_mode = False
    with patch("backend.app.services.bambu_signed_control.send_signed", return_value=False):
        client.pause_print()
    assert _direct_payloads(client)[0]["print"]["command"] == "pause"


def _connect(client):
    client._client.subscribe.return_value = (0, 1)
    client._on_connect(client._client, None, None, 0)


def _sent(client):
    return [b["command"] for p in _direct_payloads(client) for b in p.values()]


# A printer with command checking answers any unsigned "print" command with HMS 0500050000010007.
def test_connecting_sends_nothing_a_checking_printer_refuses(client, signer):
    _connect(client)
    client._process_message({"print": {"gcode_state": "IDLE", "fun": "20000000"}})
    assert _sent(client) == ["pushall", "get_version"]
    signer.assert_not_called()


def test_a_developer_mode_printer_is_primed_once_it_has_said_so(client, signer):
    _connect(client)
    assert "extrusion_cali_get" not in _sent(client)
    for _ in range(2):
        client._process_message({"print": {"gcode_state": "IDLE", "fun": "0"}})
    assert _sent(client).count("extrusion_cali_get") == 1


def test_a_printer_that_never_says_is_primed_by_what_the_probe_found(client, signer):
    _connect(client)
    client._handle_dev_mode_probe_response({"sequence_id": "3", "result": "success"})
    _connect(client)
    assert _sent(client).count("extrusion_cali_get") == 2
