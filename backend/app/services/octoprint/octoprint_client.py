"""OctoPrint REST client — the OctoPrint/PrusaLink equivalent of the Moonraker
and Bambu clients.

OctoPrint has no status push we rely on here; we poll ``/api/printer`` +
``/api/job`` on an interval and map into the shared ``PrinterState``. Control
actions are synchronous wrappers (like the other clients) that fire-and-forget
an HTTP request on the client's event loop. Satisfies ``PrinterClient``.

``PrusaLinkClient`` (below) subclasses this for PrusaLink's ``/api/v1`` shape.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import Future

import httpx

from backend.app.services.bambu_mqtt import PrinterState
from backend.app.services.client_answers import Answers, settle, why_not
from backend.app.services.octoprint.status_map import apply_octoprint_status

logger = logging.getLogger(__name__)

_POLL_INTERVAL_SECONDS = 3.0
_RECONNECT_BACKOFF_SECONDS = (2, 5, 10, 15)
# When a print ends, OctoPrint returns to Operational (IDLE) with no explicit
# success/fail. Treat >= this completion as a successful finish, else cancelled.
_COMPLETE_THRESHOLD = 99.0

# Bambu-style state vocabulary used for transition detection.
_ACTIVE_STATES = frozenset({"RUNNING", "PAUSE"})


class OctoPrintClient(Answers):
    flavor = "octoprint"

    def __init__(
        self,
        ip_address: str,
        port: int = 80,
        api_key: str | None = None,
        serial_number: str | None = None,
        use_https: bool = False,
        on_state_change: Callable[[PrinterState], None] | None = None,
        on_print_start: Callable[[dict], None] | None = None,
        on_print_complete: Callable[[dict], None] | None = None,
        on_print_running_observed: Callable[[dict], None] | None = None,
        on_layer_change: Callable[[int], None] | None = None,
        on_bed_temp_update: Callable[[float], None] | None = None,
    ):
        self.ip_address = ip_address
        self.port = port
        self.api_key = api_key or None
        self.serial_number = serial_number
        self._scheme = "https" if use_https else "http"

        self.state = PrinterState()

        self._on_state_change = on_state_change
        self._on_print_start = on_print_start
        self._on_print_complete = on_print_complete
        self._on_print_running_observed = on_print_running_observed
        self._on_layer_change = on_layer_change
        self._on_bed_temp_update = on_bed_temp_update

        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._stop = False

        #: Called when someone closes a finished print on the printer itself (PrusaLink only).
        self.on_plate_ready: Callable[[], None] | None = None
        self._prev_state: str | None = None
        self._prev_bed_temp: float | None = None

    # -- urls / http --------------------------------------------------------
    @property
    def base_url(self) -> str:
        return f"{self._scheme}://{self.ip_address}:{self.port}"

    def _headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key} if self.api_key else {}

    # -- lifecycle ----------------------------------------------------------
    def connect(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._loop = loop or asyncio.get_event_loop()
        self._stop = False
        self._task = self._loop.create_task(self._run_loop())

    def disconnect(self, timeout: float = 0) -> None:
        self._stop = True
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None
        self.state.connected = False

    def check_staleness(self) -> bool:
        return self.state.connected

    # -- poll loop ----------------------------------------------------------
    async def _run_loop(self) -> None:
        attempt = 0
        while not self._stop:
            try:
                async with httpx.AsyncClient(timeout=10.0, headers=self._headers(), verify=False) as client:
                    await self._poll_once(client)  # initial — raises if unreachable
                    self.state.connected = True
                    attempt = 0
                    self._emit_state_change()
                    while not self._stop:
                        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                        await self._poll_once(client)
                        self._emit_state_change()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 — log + reconnect
                logger.warning("[%s] OctoPrint poll error: %s", self.serial_number, exc)
                if self.state.connected:
                    self.state.connected = False
                    self.state.state = "unknown"
                    self._emit_state_change()
            if self._stop:
                break
            delay = _RECONNECT_BACKOFF_SECONDS[min(attempt, len(_RECONNECT_BACKOFF_SECONDS) - 1)]
            attempt += 1
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                break

    async def _fetch_status(self, client: httpx.AsyncClient) -> tuple[dict, dict]:
        """Return (printer_json, job_json). Overridden by PrusaLink."""
        # /api/printer 409s when the printer is disconnected from OctoPrint but
        # the OctoPrint server itself is up — treat as connected-but-idle.
        pr = await client.get(f"{self.base_url}/api/printer")
        printer_json: dict = {}
        if pr.status_code == 200:
            printer_json = pr.json()
        elif pr.status_code == 409:
            printer_json = {"state": {"flags": {"operational": False}}}
        else:
            pr.raise_for_status()
        job = await client.get(f"{self.base_url}/api/job")
        job_json = job.json() if job.status_code == 200 else {}
        return printer_json, job_json

    async def _poll_once(self, client: httpx.AsyncClient) -> None:
        printer_json, job_json = await self._fetch_status(client)
        mapped = apply_octoprint_status(self.state, printer_json, job_json)
        self._detect_transitions(mapped)
        self._signal_bed()

    # -- transitions / callbacks -------------------------------------------
    def _detect_transitions(self, mapped: str) -> None:
        prev = self._prev_state
        # "unknown" (busy, or no state in the answer) neither ends nor starts a print: taken for one, the print's
        # end was lost and a second start counted.
        if mapped in (prev, "unknown"):
            return
        self._prev_state = mapped
        data = {
            "filename": self.state.gcode_file,
            "subtask_name": self.state.subtask_name,
            "gcode_file": self.state.gcode_file,
        }
        if mapped == "RUNNING" and (prev is None or prev not in _ACTIVE_STATES):
            if self._on_print_start:
                self._on_print_start(dict(data))
            if self._on_print_running_observed:
                self._on_print_running_observed(dict(data))
        elif prev in _ACTIVE_STATES and mapped in ("IDLE", "FAILED"):
            done = dict(data)
            done["status"] = self._finish_status(mapped)
            done["last_progress"] = self.state.progress
            done["print_duration"] = self.state.raw_data.get("print_duration")
            done["planned_filament_mm"] = self.state.raw_data.get("planned_filament_mm")
            done["printer_file"] = self.state.raw_data.get("printer_file")
            if self._on_print_complete:
                self._on_print_complete(done)

    def _finish_status(self, mapped: str) -> str:
        """How a print that just left RUNNING/PAUSE ended: completed, cancelled or failed.

        OctoPrint has no explicit success flag, so a print that returns to
        Operational counts as completed when it got to the end. PrusaLink
        overrides this with the printer's own FINISHED / STOPPED states.
        """
        if mapped == "FAILED":
            return "failed"
        return "completed" if (self.state.progress or 0) >= _COMPLETE_THRESHOLD else "cancelled"

    def _signal_bed(self) -> None:
        bed = self.state.temperatures.get("bed")
        if bed is not None and bed != self._prev_bed_temp:
            self._prev_bed_temp = bed
            if self._on_bed_temp_update:
                self._on_bed_temp_update(float(bed))

    def _emit_state_change(self) -> None:
        if self._on_state_change:
            self._on_state_change(self.state)

    # -- outbound HTTP (fire-and-forget, scheduled on the loop) -------------
    def _post(self, path: str, json: dict | None = None, answer: Future | None = None) -> bool:
        if not self._loop:
            return False

        async def _do() -> None:
            try:
                async with httpx.AsyncClient(timeout=10.0, headers=self._headers(), verify=False) as client:
                    resp = await client.post(f"{self.base_url}{path}", json=json)
                    if resp.status_code >= 400:
                        logger.warning("[%s] OctoPrint POST %s -> %s", self.serial_number, path, resp.status_code)
                    nothing_to_stop = resp.status_code == 409 and (json or {}).get("command") == "cancel"
                    settle(answer, None if nothing_to_stop else why_not(resp.status_code))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] OctoPrint POST %s failed: %s", self.serial_number, path, exc)
                settle(answer, "it did not answer")

        try:
            asyncio.run_coroutine_threadsafe(_do(), self._loop)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] OctoPrint schedule %s failed: %s", self.serial_number, path, exc)
            return False

    # -- PrinterClient control surface --------------------------------------
    def request_status_update(self) -> bool:
        return True  # polling refreshes on its own interval

    def start_print(
        self,
        filename: str,
        plate_id: int = 1,
        ams_mapping: list[int] | None = None,
        bed_levelling: bool = True,
        flow_cali: bool = False,
        vibration_cali: bool = True,
        layer_inspect: bool = False,
        timelapse: bool = False,
        use_ams: bool = True,
    ) -> bool:
        # File must already be uploaded (see octoprint_files.upload_gcode).
        return self._post(f"/api/files/local/{filename}", {"command": "select", "print": True})

    def stop_print(self) -> bool:
        return self._post("/api/job", {"command": "cancel"}, self._asked())

    def pause_print(self) -> bool:
        return self._post("/api/job", {"command": "pause", "action": "pause"}, self._asked())

    def resume_print(self) -> bool:
        return self._post("/api/job", {"command": "pause", "action": "resume"}, self._asked())

    def send_gcode(self, gcode: str) -> bool:
        cmds = [c for c in gcode.split("\n") if c.strip()]
        return self._post("/api/printer/command", {"commands": cmds}, self._asked())

    def set_chamber_light(self, on: bool) -> bool:
        return False  # not modelled for OctoPrint

    # -- convenience controls ----------------------------------------------
    def set_nozzle_temp(self, temp: float) -> bool:
        return self._post("/api/printer/tool", {"command": "target", "targets": {"tool0": int(temp)}}, self._asked())

    def set_bed_temp(self, temp: float) -> bool:
        return self._post("/api/printer/bed", {"command": "target", "target": int(temp)}, self._asked())

    def home(self, axes: list[str] | None = None) -> bool:
        return self._post("/api/printer/printhead", {"command": "home", "axes": axes or ["x", "y", "z"]}, self._asked())


class PrusaLinkClient(OctoPrintClient):
    """PrusaLink (Prusa MK4/MINI/XL/MK3.9). OctoPrint-compatible for uploads and
    core control, but live status is richer via ``/api/v1/status``. Auth is the
    printer's API key (Settings → Network → PrusaLink) via ``X-Api-Key``."""

    flavor = "prusalink"

    #: Controls PrusaLink does not offer. Buddy firmware (MK4, MK4S, MK3.9, MINI,
    #: XL) answers 404 to OctoPrint's /api/printer/printhead, /tool, /bed and
    #: /command, and its v1 API has no equivalent, so homing, temperatures and
    #: raw G-code cannot be sent over the network. The API routes check this set
    #: and answer 400 unsupported_for_printer_type instead of reporting success.
    UNSUPPORTED_METHODS = frozenset({"send_gcode", "set_nozzle_temp", "set_bed_temp", "home"})

    #: The printer's own state text from the last poll (IDLE, PRINTING, FINISHED, ...).
    _link_state: str | None = None

    #: The print the printer is on: its id and the file's name. The status says only the id, so the name is asked once.
    _job_named: tuple[int, str] | None = None

    def _unsupported(self, what: str) -> bool:
        logger.warning("[%s] PrusaLink cannot %s over the network", self.serial_number, what)
        return False

    def send_gcode(self, gcode: str) -> bool:
        return self._unsupported("run G-code")

    def set_nozzle_temp(self, temp: float) -> bool:
        return self._unsupported("set the nozzle temperature")

    def set_bed_temp(self, temp: float) -> bool:
        return self._unsupported("set the bed temperature")

    def home(self, axes: list[str] | None = None) -> bool:
        return self._unsupported("home")

    async def _poll_once(self, client: httpx.AsyncClient) -> None:
        before = self._link_state if self.state.connected else None
        self._link_state = None  # a poll that fails says nothing: after a restart the printer is idle by itself
        await super()._poll_once(client)
        if not self.state.connected:  # the first poll, also after new firmware restarted the printer
            await self._read_firmware_version(client)
        # Buddy firmware stays in FINISHED or STOPPED until someone leaves that screen on the printer. Its "Set ready"
        # is for Prusa Connect and never shows here (the firmware's StatusRenderer leaves it out).
        if before in ("FINISHED", "STOPPED") and self._link_state in ("IDLE", "READY") and self.on_plate_ready:
            self.on_plate_ready()

    async def _read_firmware_version(self, client: httpx.AsyncClient) -> None:
        try:
            answer = await client.get(f"{self.base_url}/api/version")
            told = answer.json().get("firmware") if answer.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            return  # a badge on a card is no reason to call the printer unreachable
        if told:
            self.state.firmware_version = str(told).split("+")[0]  # the rest is Prusa's build number

    def _finish_status(self, mapped: str) -> str:
        # PrusaLink says how a print ended: FINISHED after the last line,
        # STOPPED when it was cancelled (on the printer or over the network).
        if self._link_state == "FINISHED":
            return "completed"
        if self._link_state == "STOPPED":
            return "cancelled"
        return super()._finish_status(mapped)

    # -- native PrusaLink v1 job control ----------------------------------------
    # The OctoPrint-compatible /api/job is a legacy shim on Buddy firmware; v1
    # addresses the running job by id: PUT /api/v1/job/{id}/pause|resume and
    # DELETE /api/v1/job/{id}. Fire-and-forget on the client loop, like _post.
    def _job_action(self, action: str) -> bool:
        if not self._loop:
            return False
        answer = self._asked()

        async def _do() -> None:
            try:
                async with httpx.AsyncClient(timeout=10.0, headers=self._headers(), verify=False) as client:
                    r = await client.get(f"{self.base_url}/api/v1/job")
                    if r.status_code == 204 or r.status_code >= 400:
                        logger.warning("[%s] PrusaLink: no job to %s (%s)", self.serial_number, action, r.status_code)
                        gone = r.status_code in (204, 404)
                        settle(answer, None if gone and action == "stop" else why_not(409 if gone else r.status_code))
                        return
                    job_id = (r.json() or {}).get("id")
                    if job_id is None:
                        logger.warning("[%s] PrusaLink: job has no id, cannot %s", self.serial_number, action)
                        settle(answer, "it does not say which print it is on")
                        return
                    url = f"{self.base_url}/api/v1/job/{job_id}"
                    resp = await (client.delete(url) if action == "stop" else client.put(f"{url}/{action}"))
                    if resp.status_code >= 400:
                        logger.warning("[%s] PrusaLink %s -> %s", self.serial_number, action, resp.status_code)
                    settle(answer, why_not(resp.status_code))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] PrusaLink %s failed: %s", self.serial_number, action, exc)
                settle(answer, "it did not answer")

        try:
            asyncio.run_coroutine_threadsafe(_do(), self._loop)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] PrusaLink schedule %s failed: %s", self.serial_number, action, exc)
            return False

    def stop_print(self) -> bool:
        return self._job_action("stop")

    def pause_print(self) -> bool:
        return self._job_action("pause")

    def resume_print(self) -> bool:
        return self._job_action("resume")

    async def _job_name(self, client: httpx.AsyncClient, job: dict) -> str | None:
        """The file the printer prints. None between prints, "" for a print whose name it doesn't tell: the name of the
        print before would be a wrong one."""
        told = job.get("file") or {}
        job_id = job.get("id")
        if told:
            self._remember_file(told)
        if told or job_id is None:
            return told.get("display_name") or told.get("name")
        if self._job_named and self._job_named[0] == job_id:
            return self._job_named[1]
        self.state.raw_data["printer_file"] = None  # the print before's
        try:
            answer = await client.get(f"{self.base_url}/api/v1/job")
            now_on = (answer.json() if answer.status_code == 200 else None) or {}
        except (httpx.HTTPError, ValueError):
            return ""  # asked again with the next look
        file = now_on.get("file") or {}
        name = str(file.get("display_name") or file.get("name") or "")
        if now_on.get("id") == job_id and name:
            self._job_named = (job_id, name)
            self._remember_file(file)
            return name
        return ""

    def _remember_file(self, file: dict) -> None:
        """Where the printer serves the file it prints, for reading what it takes once the print is over."""
        refs = file.get("refs")
        ref = refs.get("download") if isinstance(refs, dict) else None
        self.state.raw_data["printer_file"] = ref if isinstance(ref, str) and ref.startswith("/") else None

    async def planned_lengths_of(self, ref: str) -> dict[int, float]:
        """Millimeters each tool takes, read from the printer's copy of the file at ``ref``. Raises when it can't be."""
        from backend.app.services.octoprint.prusalink_file import read_planned_lengths

        if not ref.startswith("/") or ref.startswith("//"):
            return {}
        async with httpx.AsyncClient(timeout=20.0, headers=self._headers(), verify=False) as client:
            return await read_planned_lengths(client, f"{self.base_url}{ref}")

    async def _fetch_status(self, client: httpx.AsyncClient) -> tuple[dict, dict]:
        # Translate PrusaLink /api/v1/status into the OctoPrint shape our mapper
        # expects, so the same status_map applies.
        r = await client.get(f"{self.base_url}/api/v1/status")
        r.raise_for_status()
        s = r.json() or {}
        pr = s.get("printer") or {}
        job = s.get("job") or {}
        state_text = str(pr.get("state") or "").upper()
        self._link_state = state_text
        # The alarm feed reads this (ATTENTION, ERROR).
        self.state.raw_data["printer_state_text"] = state_text
        told = pr.get("status_printer")
        if not isinstance(told, dict):
            told = {}
        said = str(told.get("message") or "").strip()
        self.state.raw_data["printer_message"] = (
            "" if told.get("ok") or said.upper() in ("OK", state_text) else said[:2000]
        )
        # Busy is a moment, not a state: in a print, between its moves or as it ends, the print goes on.
        busy_with = self._prev_state if state_text == "BUSY" else None
        flags = {
            "operational": state_text in ("IDLE", "READY", "FINISHED", "STOPPED"),
            "printing": state_text == "PRINTING" or busy_with == "RUNNING",
            # ATTENTION is the printer waiting for someone (filament runout, MMU,
            # a crash detected): the job is still there and resumes from the
            # printer, so it is a pause, not a failure.
            "paused": state_text in ("PAUSED", "ATTENTION") or busy_with == "PAUSE",
            "error": state_text == "ERROR",
            "ready": state_text in ("IDLE", "READY"),
        }
        printer_json = {
            "state": {"flags": flags},
            "temperature": {
                "tool0": {"actual": pr.get("temp_nozzle"), "target": pr.get("target_nozzle")},
                "bed": {"actual": pr.get("temp_bed"), "target": pr.get("target_bed")},
            },
        }
        job_json = {
            "job": {"file": {"name": await self._job_name(client, job)}},
            "progress": {
                "completion": job.get("progress"),
                "printTimeLeft": job.get("time_remaining"),
                "printTime": job.get("time_printing"),
            },
        }
        return printer_json, job_json
