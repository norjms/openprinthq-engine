"""One word for what a queue item waits for (services/waiting.py)."""

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.waiting import waiting_on


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        (None, None),
        ("Busy: X1C-01, X1C-02", "busy"),
        ("Offline: P1S", "offline"),
        ("Offline, no Auto On smart plug: P1S", "offline"),
        ("Out of service: P1S | Busy: X1C", "service"),
        ("Hardware: X1C (needs a hardened nozzle for PLA-CF filament (has brass))", "hardware"),
        ("No X1C has a 0.6mm nozzle: X1C-01", "hardware"),
        ("File sliced for a 0.2mm nozzle, but the printer has 0.4mm installed.", "hardware"),
        ("Waiting for filament: X1C (needs PETG) | Busy: P1S", "filament"),
        ("No matching material/color. Waiting on PLA (#FF0000)", "filament"),
        ("Filament doesn't match: H2D: slot 1", "filament"),
        ("H2S: Busy: H2S-01; H2C: Hardware: H2C-01 (needs a 0.6mm nozzle)", "hardware"),
        ("Waiting on Enclosure Door", "other"),
    ],
)
def test_the_word_for_a_reason(reason, kind):
    assert waiting_on(PrintQueueItem(status="pending", waiting_reason=reason, filament_short=False)) == kind


def test_filament_the_matcher_found_missing_wins_and_an_ended_job_waits_for_nothing():
    assert waiting_on(PrintQueueItem(status="pending", filament_unmatched="{}", filament_short=False)) == "filament"
    assert waiting_on(PrintQueueItem(status="pending", filament_short=True)) == "filament"
    assert waiting_on(PrintQueueItem(status="failed", waiting_reason="Busy: X", filament_short=False)) is None
