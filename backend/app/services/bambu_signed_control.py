"""Send a signed Bambu control command through Open Bamboo Networking (OBN).

Recent Bambu firmware cryptographically verifies every control command
(``gcode_line``, ``project_file``, ``ams_change_filament``) while a printer is
cloud-paired and NOT in Developer Mode, and drops an unverified one with HMS
``0500050000010007`` ("MQTT command verification failed"). Our engine publishes
``gcode_line`` directly over its own MQTT client, so those commands are unsigned
and the firmware rejects every move, temperature change and print on a
Developer-Mode-off printer.

OBN -- the same plugin that mints camera URLs in ``camera_cloud``, and the one
OrcaSlicer loads to sign its own sends -- can sign and deliver a raw MQTT
command with the slicer credentials it already keeps in the OBN data dir. This
module routes one control command through ``plugin_runner --action send_raw``,
reusing the slicer cert and data dir that ``camera_cloud`` maintains, so the
printer accepts it without Developer Mode.

OBN opens its own LAN MQTT/TLS session and verifies the printer against Bambu's
device CA bundle, ``printer.cer`` -- the file OrcaSlicer and Bambu Studio ship
in ``resources/cert``. The plugin looks for it next to the slicer cert, so it
is seeded into the data dir from ``backend/app/data/bambu/printer.cer`` before
every send. Without it the session never connects, nothing is published, and
the runner still exits 0, which is why the outcome is read from the runner's
events and the printer's own reply rather than from its exit status.

Each send spawns a short-lived subprocess that opens its own LAN MQTT/TLS
session, installs the per-printer app cert if needed, publishes, and exits. That
takes ten seconds or more, and ``send_gcode`` is a sync call made from async
routes, so the work runs on a per-printer worker thread rather than the event
loop. Sends to one printer are serialised and kept in order; the caller gets an
immediate True (fire-and-forget, matching the direct-publish path's no-ack
behaviour) and, if it passed ``on_result``, a :class:`SignedResult` once the
printer has answered.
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
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Mirror camera_cloud's locations so the signer reuses the same credentials.
OBN_HOME = Path(os.environ.get("OPHQ_OBN_HOME", "/opt/obn"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data")) / "obn-camera"

_RUNNER = OBN_HOME / "bin" / "plugin_runner"
_PLUGIN = OBN_HOME / "lib" / "libbambu_networking.so"
_SLICER_CERT = DATA_DIR / "slicer_cert.pem"

# Bambu's printer CA bundle, as OrcaSlicer ships it in resources/cert. OBN finds
# it as "printer.cer" beside the slicer cert and refuses the LAN session without
# it ("LanSession: TLS verify enabled but printer.cer missing").
PRINTER_CA_SOURCE = Path(__file__).resolve().parents[1] / "data" / "bambu" / "printer.cer"
_PRINTER_CA = DATA_DIR / "printer.cer"

# The plugin's settings for a headless run: cloud allowed, the client name the
# signed command is accepted under, quiet logs. Written before every send.
_OBN_CONF = """\
# Written by the OpenPrintHQ engine before each signed control send; edits are replaced.
block_cloud = 0
client_name = BambuStudio
app_cert_install_studio_tag = 1
log_level = warn
log_stderr = 1
bambusource_log_level = warn
bambusource_log_stderr = 1
"""

# Long enough for connect, the two-phase app cert install and the settle.
_SEND_TIMEOUT_S = 45
_RAW_SETTLE_S = 5
# How long a caller waiting for the printer's answer to a signed command
# should allow: a whole send (connect, app cert install, publish).
SIGNED_REPLY_TIMEOUT_S = _SEND_TIMEOUT_S + 5
_QUEUE_MAX = 32

_workers: dict[str, _Worker] = {}
_workers_lock = threading.Lock()


@dataclass(frozen=True)
class SignedResult:
    """What became of one signed send.

    ``accepted`` is True when the printer answered our sequence_id without an
    error, False when it answered with one or the send never reached it, and
    None when it was published but no answer came back in the settle window.
    """

    command: str
    sequence_id: str | None
    accepted: bool | None
    stage: str
    err_code: int | None = None
    reason: str | None = None
    at: float = 0.0


ResultCallback = Callable[[SignedResult], None]


def available() -> bool:
    """True when the OBN signer, slicer credentials and printer CA are present."""
    return _RUNNER.exists() and _PLUGIN.exists() and _SLICER_CERT.exists() and PRINTER_CA_SOURCE.exists()


def ensure_printer_ca() -> bool:
    """Seed printer.cer into the OBN data dir if it is missing or out of date."""
    try:
        want = PRINTER_CA_SOURCE.read_bytes()
    except OSError:
        return False
    try:
        if _PRINTER_CA.read_bytes() == want:
            return True
    except OSError:
        pass
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DATA_DIR / ".printer.cer.tmp"
    tmp.write_bytes(want)
    os.chmod(tmp, 0o644)
    os.replace(tmp, _PRINTER_CA)
    return True


class _Worker:
    """One daemon thread per printer serial, draining a bounded queue in order."""

    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.q: queue.Queue[tuple[str, str, str, int, ResultCallback | None]] = queue.Queue(maxsize=_QUEUE_MAX)
        self.thread = threading.Thread(target=self._run, name=f"obn-sign-{serial}", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while True:
            ip, access_code, payload, qos, on_result = self.q.get()
            try:
                result = _send_one(self.serial, ip, access_code, payload, qos)
                if on_result is not None:
                    on_result(result)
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


def busy(serial: str) -> bool:
    """Whether a command for this printer is waiting to be signed or on its way."""
    worker = _workers.get(serial)
    return worker is not None and worker.q.unfinished_tasks > 0


def send_signed(
    serial: str,
    ip: str | None,
    access_code: str | None,
    command: dict[str, Any],
    qos: int = 1,
    on_result: ResultCallback | None = None,
) -> bool:
    """Queue one control command to be signed and sent through OBN.

    Returns True when the command was accepted onto the printer's send queue, or
    False when signing is unavailable or inputs are missing, so the caller can
    fall back to an unsigned publish. ``on_result`` is called on the worker
    thread with a :class:`SignedResult` once the send has finished.
    """
    if not available() or not ip or not access_code:
        return False
    try:
        _worker_for(serial).q.put_nowait((ip, access_code, json.dumps(command), qos, on_result))
    except queue.Full:
        logger.warning("[%s] signed control queue full; dropping command", serial)
        return False
    return True


def _send_one(serial: str, ip: str, access_code: str, payload: str, qos: int) -> SignedResult:
    body = json.loads(payload).get("print") or {}
    command = str(body.get("command") or "?")
    seq = body.get("sequence_id")
    seq = None if seq is None else str(seq)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)
    (DATA_DIR / "obn.conf").write_text(_OBN_CONF)
    ensure_printer_ca()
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
    except subprocess.TimeoutExpired:
        logger.warning("[%s] signed %s timed out after %ss", serial, command, _SEND_TIMEOUT_S)
        return SignedResult(command, seq, None, "timeout", at=time.monotonic())
    finally:
        shutil.rmtree(work, ignore_errors=True)

    result = parse_runner_output(proc.stdout, command, seq)
    if result.accepted:
        logger.info(
            "[%s] signed %s seq=%s accepted by the printer%s",
            serial,
            command,
            seq,
            f" (answer: {result.reason})" if result.reason and result.reason.upper() != "SUCCESS" else "",
        )
    elif result.accepted is None:
        logger.warning(
            "[%s] signed %s seq=%s published, no answer from the printer (exit %s; %s)",
            serial,
            command,
            seq,
            proc.returncode,
            _summarise(proc.stdout),
        )
    else:
        logger.warning(
            "[%s] signed %s seq=%s not accepted: stage=%s err_code=%s reason=%s (exit %s; %s)",
            serial,
            command,
            seq,
            result.stage,
            result.err_code,
            result.reason,
            proc.returncode,
            _summarise(proc.stdout),
        )
    return result


def _events(stdout: str):
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event: Any = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def parse_runner_output(stdout: str, command: str, seq: str | None) -> SignedResult:
    """Read what happened to one send_raw run from plugin_runner's event stream.

    plugin_runner exits 0 even when the LAN session never came up, so the exit
    status says nothing; its events and the printer's reply to our sequence_id
    do. Only kinds, rc values and the reply's result fields are looked at --
    never payloads, codes or URLs.
    """
    now = time.monotonic()
    connected = False
    send_rc: int | None = None
    reply: dict[str, Any] | None = None
    for event in _events(stdout):
        kind = event.get("_kind")
        if (kind == "session_ready" and event.get("got")) or (kind == "local_connect" and event.get("status") == 0):
            connected = True
        elif kind == "send_raw_rc":
            rc = event.get("rc")
            if isinstance(rc, int) and (send_rc is None or send_rc != 0):
                send_rc = rc
        elif kind in ("local_message", "message") and reply is None:
            msg = event.get("msg")
            if not isinstance(msg, str):
                continue
            try:
                parsed = json.loads(msg)
            except ValueError:
                continue
            body = parsed.get("print") if isinstance(parsed, dict) else None
            if (
                isinstance(body, dict)
                and body.get("command") == command
                and seq is not None
                and str(body.get("sequence_id")) == seq
                and "result" in body
            ):
                reply = body

    if reply is not None:
        err = reply.get("err_code")
        err_code = err if isinstance(err, int) else None
        reason = str(reply.get("reason")) if reply.get("reason") is not None else None
        # "accepted" means the printer verified and took the command. A query's
        # ordinary answer -- result "fail", reason "Cann't find" for an empty
        # K-profile table -- is still a verified command; a refusal carries an
        # err_code or a verify-failure reason.
        refused = bool(err_code) or "verify" in (reason or "").lower()
        return SignedResult(command, seq, not refused, "reply", err_code=err_code, reason=reason, at=now)
    if not connected:
        return SignedResult(command, seq, False, "connect", at=now)
    if send_rc is None or send_rc != 0:
        return SignedResult(command, seq, False, "publish", err_code=send_rc, at=now)
    return SignedResult(command, seq, None, "no_reply", at=now)


def _summarise(stdout: str) -> str:
    """The last few runner event kinds, for logs -- never payloads, codes or URLs."""
    kinds = [str(e.get("_kind")) for e in _events(stdout) if e.get("_kind")]
    return ",".join(kinds[-6:]) if kinds else "no events"
