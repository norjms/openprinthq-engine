"""The status says when a printer's control commands are signed through OBN.

A Bambu printer with Developer Mode off refuses unsigned control commands, but
the engine signs them (BambuMQTTClient._send_control), so moves, temperatures
and prints still work. ``signed_control`` lets a UI drop the "turn on Developer
Mode" warning for such a printer and keep it where signing is not possible.
"""

from unittest.mock import MagicMock, patch

from backend.app.services import bambu_signed_control, printer_manager as pm_module
from backend.app.services.bambu_mqtt import BambuMQTTClient, PrinterState
from backend.app.services.printer_manager import control_is_signed, printer_state_to_dict


def _client(developer_mode, ip="192.168.1.20", access_code="12345678") -> BambuMQTTClient:
    client = BambuMQTTClient.__new__(BambuMQTTClient)
    client.state = PrinterState()
    client.state.developer_mode = developer_mode
    client.ip_address = ip
    client.access_code = access_code
    return client


class TestClientControlIsSigned:
    def test_developer_mode_off_with_signer_is_signed(self):
        with patch.object(bambu_signed_control, "available", return_value=True):
            assert _client(False).control_is_signed() is True

    def test_without_signer_is_not_signed(self):
        with patch.object(bambu_signed_control, "available", return_value=False):
            assert _client(False).control_is_signed() is False

    def test_developer_mode_on_or_unknown_is_not_signed(self):
        with patch.object(bambu_signed_control, "available", return_value=True):
            assert _client(True).control_is_signed() is False
            assert _client(None).control_is_signed() is False

    def test_missing_address_or_code_is_not_signed(self):
        with patch.object(bambu_signed_control, "available", return_value=True):
            assert _client(False, ip="").control_is_signed() is False
            assert _client(False, access_code=None).control_is_signed() is False


class TestControlIsSignedForAPrinter:
    def test_uses_the_printers_client(self):
        client = _client(False)
        with (
            patch.object(bambu_signed_control, "available", return_value=True),
            patch.object(pm_module.printer_manager, "get_client", return_value=client),
        ):
            assert control_is_signed(10, client.state) is True

    def test_non_bambu_client_is_not_signed(self):
        state = PrinterState()
        state.developer_mode = False
        with patch.object(pm_module.printer_manager, "get_client", return_value=MagicMock()):
            assert control_is_signed(5, state) is False

    def test_no_printer_or_state(self):
        assert control_is_signed(None, PrinterState()) is False
        assert control_is_signed(1, None) is False


class TestTheWebSocketCarriesIt:
    def test_signed_printer(self):
        client = _client(False)
        client.state.connected = True
        with (
            patch.object(bambu_signed_control, "available", return_value=True),
            patch.object(pm_module.printer_manager, "get_client", return_value=client),
        ):
            pushed = printer_state_to_dict(client.state, 10)
        assert pushed["developer_mode"] is False
        assert pushed["signed_control"] is True

    def test_developer_mode_on(self):
        state = PrinterState()
        state.connected = True
        state.developer_mode = True
        assert printer_state_to_dict(state, 1)["signed_control"] is False
