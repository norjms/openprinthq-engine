"""What a waiting queue item waits for, in one word.

``waiting_reason`` is a sentence for people. A client that has to act on it (offer to map the filament, show another
icon) used to look for words in it, and "needs a hardened nozzle for PLA-CF filament" read as a filament problem.
"""

import re

# How the scheduler's reasons begin. A job for several printers can have more than one, separated by " | ".
_FILAMENT = re.compile(r"(Filament doesn't match|Waiting for filament|No matching material|Needs )")
_HARDWARE = re.compile(r"(Hardware:|File sliced for|The file was sliced for|No .* nozzle: )")
_CLAUSES = (
    ("filament", _FILAMENT),
    ("hardware", _HARDWARE),
    ("service", re.compile(r"Out of service:")),
    ("offline", re.compile(r"Offline")),
    ("busy", re.compile(r"Busy:")),
    ("hours", re.compile(r"No new jobs ")),
)


def waiting_on(item) -> str | None:
    """filament | hardware | service | offline | busy | hours | other; None for a job that waits for nothing."""
    if item.status != "pending":
        return None
    if getattr(item, "filament_unmatched", None) or item.filament_short:
        return "filament"
    reason = item.waiting_reason
    if not reason:
        return None
    # "H2S: Busy: ...; H2C: Hardware: ...": a job with a file per model names the model first.
    clauses = [c.strip() for c in re.split(r" \| |; (?=[\w ]+: [A-Z])", reason)]
    clauses += [c.split(": ", 1)[1] for c in clauses if ": " in c]
    for kind, begins in _CLAUSES:
        if any(begins.match(c) for c in clauses):
            return kind
    return "other"
