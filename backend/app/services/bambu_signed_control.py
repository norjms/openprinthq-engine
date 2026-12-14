"""Send a signed Bambu control command through Open Bamboo Networking (OBN).

Recent Bambu firmware cryptographically verifies every control command
(``gcode_line``, ``project_file``, ``ams_change_filament``) while a printer is
cloud-paired and NOT in Developer Mode, and drops an unverified one with HMS
``0500050000010007`` ("MQTT command verification failed"). Our engine publishes
``gcode_line`` directly over its own MQTT client, so those commands are unsigned
and the firmware rejects every move, temperature change and print on a
Developer-Mode-off printer.

OBN -- the same plugin that mints camera URLs in ``camera_cloud`` -- can sign and
deliver a raw MQTT command with the slicer credentials it already keeps in the
OBN data dir. This module routes one control command through
``plugin_runner --action send_raw``, reusing the slicer cert and data dir that
``camera_cloud`` maintains, so the printer accepts it without Developer Mode.

Each send spawns a short-lived subprocess that opens its own LAN MQTT/TLS
session, installs the per-printer app cert if needed, publishes, and exits. That
takes a few seconds, and ``send_gcode`` is a sync call made from async routes, so
the work runs on a per-printer worker thread rather than the event loop. Sends to
one printer are serialised and kept in order; the caller gets an immediate True
(fire-and-forget, matching the direct-publish path's no-ack behaviour).
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Mirror camera_cloud's locations so the signer reuses the same credentials.
OBN_HOME = Path(os.environ.get("OPHQ_OBN_HOME", "/opt/obn"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data")) / "obn-camera"

_RUNNER = OBN_HOME / "bin" / "plugin_runner"
_PLUGIN = OBN_HOME / "lib" / "libbambu_networking.so"
_SLICER_CERT = DATA_DIR / "slicer_cert.pem"

# The plugin's settings for a headless run: cloud allowed, the client name the
# signed command is accepted under, quiet logs. Written before every send.
_OBN_CONF = """\
# Written by the OpenPrintHQ engine before each signed control send; edits are replaced.
block_cloud = 0
client_name = BambuStudio
log_level = warn
log_stderr = 1
bambusource_log_level = warn
bambusource_log_stderr = 1
"""

_SEND_TIMEOUT_S = 25
_RAW_SETTLE_S = 5
_QUEUE_MAX = 32

_workers: dict[str, _Worker] = {}
_workers_lock = threading.Lock()


def available() -> bool:
    """True when the OBN signer and slicer credentials are present in the image."""
    return _RUNNER.exists() and _PLUGIN.exists() and _SLICER_CERT.exists()


class _Worker:
    """One daemon thread per printer serial, draining a bounded queue in order."""

    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.q: queue.Queue[tuple[str, str, str, int]] = queue.Queue(maxsize=_QUEUE_MAX)
        self.thread = threading.Thread(target=self._run, name=f"obn-sign-{serial}", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while True:
            ip, access_code, payload, qos = self.q.get()
            try:
                _send_one(self.serial, ip, access_code, payload, qos)
            except Exception:  # never let one bad send kill the worker
                logger.exception("[%s] signed control send failed", self.serial)
            finally:
                self.q.task_done()


def _worker_for(serial: str) -> _Worker:
    with _workers_lock:
        worker = _workers.get(serial)
        if worker is None:
            worker = _Worker(serial)
            _workers[serial] = worker
        return worker


def send_signed(serial: str, ip: str | None, access_code: str | None, command: dict[str, Any], qos: int = 1) -> bool:
    """Queue one control command to be signed and sent through OBN.

    Returns True when the command was accepted onto the printer's send queue, or
    False when signing is unavailable or inputs are missing, so the caller can
    fall back to an unsigned publish.
    """
    if not available() or not ip or not access_code:
        return False
    try:
        _worker_for(serial).q.put_nowait((ip, access_code, json.dumps(command), qos))
    except queue.Full:
        logger.warning("[%s] signed control queue full; dropping command", serial)
        return False
    return True


def _send_one(serial: str, ip: str, access_code: str, payload: str, qos: int) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)
    (DATA_DIR / "obn.conf").write_text(_OBN_CONF)
    work = Path(tempfile.mkdtemp(prefix="raw-", dir=DATA_DIR))
    raw_file = work / "raw.json"
    try:
        fd = os.open(raw_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
        proc = subprocess.run(
            [
                str(_RUNNER),
                "--action",
                "send_raw",
                "--plugin-path",
                str(_PLUGIN),
                "--dev-id",
                serial,
                "--dev-ip",
                ip,
                "--access-code",
                access_code,
                "--raw-json",
                str(raw_file),
                "--raw-qos",
                str(qos),
                "--raw-settle",
                str(_RAW_SETTLE_S),
                "--cert-file",
                str(_SLICER_CERT),
                "--data-dir",
                str(DATA_DIR),
            ],
            capture_output=True,
            text=True,
            timeout=_SEND_TIMEOUT_S,
            check=False,
        )
        if proc.returncode != 0:
            logger.warning(
                "[%s] signed control send exit %s (%s)",
                serial,
                proc.returncode,
                _summarise(proc.stdout),
            )
        else:
            logger.debug("[%s] signed control send ok (%s)", serial, _summarise(proc.stdout))
    except subprocess.TimeoutExpired:
        logger.warning("[%s] signed control send timed out after %ss", serial, _SEND_TIMEOUT_S)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _summarise(stdout: str) -> str:
    """The last few runner event kinds, for logs -- never payloads, codes or URLs."""
    kinds: list[str] = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event: Any = json.loads(line)
        except ValueError:
            continue
        kind = event.get("_kind")
        if kind:
            kinds.append(str(kind))
    return ",".join(kinds[-6:]) if kinds else "no events"
