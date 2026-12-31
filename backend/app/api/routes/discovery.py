"""
Printer discovery API endpoints.

Provides endpoints for discovering Bambu Lab printers on the local network.
Supports both SSDP discovery (for native installs) and subnet scanning (for Docker).
"""

import ipaddress
import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.permissions import Permission
from backend.app.core.tasks import spawn_background_task
from backend.app.models.user import User
from backend.app.services.discovery import (
    discovery_service,
    is_running_in_docker,
    moonraker_scanner,
    subnet_scanner,
)
from backend.app.services.network_scan import other_scanner
from backend.app.services.network_utils import get_network_interfaces

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/discovery", tags=["discovery"])


class DiscoveryStatus(BaseModel):
    """Discovery status response."""

    running: bool


class DiscoveryInfo(BaseModel):
    """Discovery environment info."""

    is_docker: bool
    ssdp_running: bool
    scan_running: bool
    subnets: list[str] = []


class SubnetScanRequest(BaseModel):
    """Request to scan a subnet."""

    subnet: str  # CIDR notation, e.g., "192.168.1.0/24"
    timeout: float = 1.0  # Connection timeout per host


def _network(typed: str) -> str:
    """The network to scan as somebody typed it, or a 400 that says how to write one.

    A scan of something else ended at once and found nothing, as if no printer were there (OPHQ-339).
    """
    typed = typed.strip()
    try:
        network = ipaddress.ip_network(typed, strict=False)
    except ValueError:
        raise HTTPException(
            400,
            {
                "code": "not_a_network",
                "message": f'"{typed[:60]}" is not a network. Write it like 192.168.1.0/24, or one address '
                "like 192.168.1.50.",
            },
        ) from None
    if network.version != 4 or network.prefixlen < 16:
        raise HTTPException(
            400,
            {
                "code": "network_too_large",
                "message": f"{network} is too large to scan. Pick a part of it, like 192.168.1.0/24.",
            },
        )
    return str(network)


class SubnetScanStatus(BaseModel):
    """Subnet scan status response."""

    running: bool
    scanned: int
    total: int


class DiscoveredPrinterResponse(BaseModel):
    """Discovered printer response."""

    serial: str
    name: str
    ip_address: str
    model: str | None = None
    mac: str | None = None
    discovered_at: str | None = None


@router.get("/info", response_model=DiscoveryInfo)
async def get_discovery_info(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Get discovery environment info (Docker detection, etc.)."""
    subnets = [iface["subnet"] for iface in get_network_interfaces()]
    return DiscoveryInfo(
        is_docker=is_running_in_docker(),
        ssdp_running=discovery_service.is_running,
        scan_running=subnet_scanner.is_running,
        subnets=subnets,
    )


@router.get("/status", response_model=DiscoveryStatus)
async def get_discovery_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Get the current SSDP discovery status."""
    return DiscoveryStatus(running=discovery_service.is_running)


@router.post("/start", response_model=DiscoveryStatus)
async def start_discovery(
    duration: float = 10.0,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Start SSDP printer discovery.

    Args:
        duration: Discovery duration in seconds (default 10)
    """
    await discovery_service.start(duration=duration)
    return DiscoveryStatus(running=discovery_service.is_running)


@router.post("/stop", response_model=DiscoveryStatus)
async def stop_discovery(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Stop SSDP printer discovery."""
    await discovery_service.stop()
    return DiscoveryStatus(running=discovery_service.is_running)


@router.get("/printers", response_model=list[DiscoveredPrinterResponse])
async def get_discovered_printers(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Get list of discovered printers (from both SSDP and subnet scan)."""
    # Combine results from both discovery methods
    printers = {}

    # Add SSDP discovered printers
    for p in discovery_service.discovered_printers:
        printers[p.ip_address] = p

    # Add subnet scan discovered printers (may override if same IP)
    for p in subnet_scanner.discovered_printers:
        if p.ip_address not in printers:
            printers[p.ip_address] = p

    return [
        DiscoveredPrinterResponse(
            serial=p.serial,
            name=p.name,
            ip_address=p.ip_address,
            model=p.model,
            mac=getattr(p, "mac", None),
            discovered_at=p.discovered_at,
        )
        for p in printers.values()
    ]


# Subnet scanning endpoints (for Docker environments)


@router.post("/scan", response_model=SubnetScanStatus)
async def start_subnet_scan(
    request: SubnetScanRequest,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Start a subnet scan for Bambu printers.

    Use this when running in Docker where SSDP multicast doesn't work.

    Args:
        request: Subnet to scan in CIDR notation (e.g., "192.168.1.0/24")
    """
    network = _network(request.subnet)
    # Start scan in background
    spawn_background_task(
        subnet_scanner.scan_subnet(network, request.timeout),
        name=f"subnet-scan-{network}",
    )

    # Return immediate status
    scanned, total = subnet_scanner.progress
    return SubnetScanStatus(
        running=subnet_scanner.is_running,
        scanned=scanned,
        total=total,
    )


@router.get("/scan/status", response_model=SubnetScanStatus)
async def get_scan_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Get the current subnet scan status."""
    scanned, total = subnet_scanner.progress
    return SubnetScanStatus(
        running=subnet_scanner.is_running,
        scanned=scanned,
        total=total,
    )


@router.post("/scan/stop", response_model=SubnetScanStatus)
async def stop_subnet_scan(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Stop the current subnet scan."""
    subnet_scanner.stop()
    scanned, total = subnet_scanner.progress
    return SubnetScanStatus(
        running=subnet_scanner.is_running,
        scanned=scanned,
        total=total,
    )


# --- Klipper / Moonraker discovery -----------------------------------------
# Klipper hosts don't answer Bambu SSDP, so we probe the Moonraker HTTP API
# (port 7125) across the subnet. Same request/status shape as the Bambu scan
# so the frontend can reuse the discovery UX.


@router.post("/klipper/scan", response_model=SubnetScanStatus)
async def start_klipper_scan(
    request: SubnetScanRequest,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Start a subnet scan for Klipper/Moonraker printers (port 7125)."""
    network = _network(request.subnet)
    spawn_background_task(
        moonraker_scanner.scan_subnet(network, request.timeout),
        name=f"moonraker-scan-{network}",
    )
    scanned, total = moonraker_scanner.progress
    return SubnetScanStatus(
        running=moonraker_scanner.is_running,
        scanned=scanned,
        total=total,
    )


@router.get("/klipper/scan/status", response_model=SubnetScanStatus)
async def get_klipper_scan_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Get the current Klipper/Moonraker scan status."""
    scanned, total = moonraker_scanner.progress
    return SubnetScanStatus(
        running=moonraker_scanner.is_running,
        scanned=scanned,
        total=total,
    )


@router.post("/klipper/scan/stop", response_model=SubnetScanStatus)
async def stop_klipper_scan(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Stop the current Klipper/Moonraker scan."""
    moonraker_scanner.stop()
    scanned, total = moonraker_scanner.progress
    return SubnetScanStatus(
        running=moonraker_scanner.is_running,
        scanned=scanned,
        total=total,
    )


@router.get("/klipper/printers", response_model=list[DiscoveredPrinterResponse])
async def get_klipper_discovered_printers(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """List Klipper/Moonraker printers found by the most recent scan."""
    return [DiscoveredPrinterResponse(**p.to_dict()) for p in moonraker_scanner.discovered_printers]


# --- Every other kind -------------------------------------------------------
# PrusaLink, OctoPrint, Duet, Snapmaker's own API and FlashForge, by the checks
# Add printer makes on one address.


class OtherDiscoveredPrinterResponse(DiscoveredPrinterResponse):
    connection_type: str
    port: int


def _others_status() -> SubnetScanStatus:
    scanned, total = other_scanner.progress
    return SubnetScanStatus(running=other_scanner.is_running, scanned=scanned, total=total)


@router.post("/others/scan", response_model=SubnetScanStatus)
async def start_others_scan(
    request: SubnetScanRequest,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Start a subnet scan for printers that are neither Bambu Lab's nor Klipper's."""
    network = _network(request.subnet)
    spawn_background_task(other_scanner.scan_subnet(network, request.timeout), name=f"others-scan-{network}")
    return _others_status()


@router.get("/others/scan/status", response_model=SubnetScanStatus)
async def get_others_scan_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """How far the scan for other printers is."""
    return _others_status()


@router.get("/others/printers", response_model=list[OtherDiscoveredPrinterResponse])
async def get_others_discovered_printers(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """The printers the last scan for other kinds found, each with how to connect to it."""
    return [
        OtherDiscoveredPrinterResponse(
            **p.to_dict(),
            connection_type=other_scanner.kinds[p.ip_address][0],
            port=other_scanner.kinds[p.ip_address][1],
        )
        for p in other_scanner.discovered_printers
        if p.ip_address in other_scanner.kinds
    ]
