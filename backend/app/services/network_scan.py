"""Look on a network for printers that are neither Bambu Lab's nor Klipper's.

Added by OpenPrintHQ (2026-12-28), AGPL-3.0. The Bambu and Moonraker scanners in ``discovery.py`` each know one
kind. This one finds the other kinds Add printer offers, by the same read-only checks ``printer_probe`` makes on one
address, so a scan can look for every kind at once.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import httpx

from backend.app.services import printer_probe
from backend.app.services.discovery import DiscoveredPrinter, MoonrakerScanner

# What is asked of a host, in order, on the ports that are open. The MKS WiFi module has no check of its own (any
# open 8080 would do), so it is never guessed.
KINDS: tuple[tuple[str, int], ...] = (
    ("prusalink", 80),
    ("octoprint", 80),
    ("octoprint", 5000),
    ("duet", 80),
    ("snapmaker", 8080),
    ("flashforge", 8899),
)


class OtherPrinterScanner(MoonrakerScanner):
    """The Moonraker scanner's batches and progress, with the checks of every other kind."""

    def __init__(self):
        super().__init__()
        self.kinds: dict[str, tuple[str, int]] = {}

    async def scan_subnet(self, subnet: str, timeout: float = 1.0) -> list[DiscoveredPrinter]:
        if not self._running:
            self.kinds = {}
        return await super().scan_subnet(subnet, timeout)

    async def _probe_host(self, ip: str, timeout: float):
        gate = min(timeout, 1.0)
        ports = sorted({p for _, p in KINDS})
        answers = await asyncio.gather(*(self._check_port(ip, p, gate) for p in ports))
        ready = {p for p, ok in zip(ports, answers, strict=True) if ok}
        if not ready:
            return
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout + 1.0), follow_redirects=False) as client:
            for kind, port in KINDS:
                if port not in ready:
                    continue
                if kind != "flashforge" and not await printer_probe._check(client, ip, kind, port):
                    continue
                self.kinds[ip] = (kind, port)
                self._discovered[ip] = DiscoveredPrinter(
                    serial=f"{kind}-{ip.replace('.', '-')}",
                    name=f"{printer_probe.LABELS[kind]} at {ip}",
                    ip_address=ip,
                    model=None,
                    discovered_at=datetime.now(timezone.utc).isoformat(),
                )
                return


other_scanner = OtherPrinterScanner()
