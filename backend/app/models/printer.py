from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, String, Text, false, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.core.database import Base


class Printer(Base):
    __tablename__ = "printers"
    # SQLite would give a freed id to the next row; see core/database AUTOINCREMENT_TABLES
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    # Bambu printers: the real device serial. Klipper printers: a synthetic
    # stable id derived at creation (e.g. "klipper:<uuid>").
    serial_number: Mapped[str] = mapped_column(String(50), unique=True)
    ip_address: Mapped[str] = mapped_column(String(253))
    # Bambu LAN access code. Nullable because Klipper/Moonraker printers on an
    # open LAN need no credential (stored as "" for Klipper on legacy DBs).
    access_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # For Bambu rows: the Bambu model string (X1C, P1S, ...). For Klipper rows:
    # the KlipperProfile key (e.g. "voron_2.4_350").
    model: Mapped[str | None] = mapped_column(String(50))
    # "bambu" (default) or "klipper". Drives which client/protocol is used and
    # which feature families apply (see services/printer_capabilities.py).
    connection_type: Mapped[str] = mapped_column(String(20), default="bambu", server_default="bambu")
    # Klipper/Moonraker connection details (NULL for Bambu rows).
    moonraker_port: Mapped[int] = mapped_column(default=7125, server_default="7125")
    # Optional Moonraker API key; stored as-is like access_code. Never returned
    # in API responses — see schemas/printer.py PrinterResponse.
    moonraker_api_key: Mapped[str | None] = mapped_column(String(255), nullable=True)

    @property
    def has_moonraker_api_key(self) -> bool:
        """Whether a Moonraker key is stored; responses report this, never the key."""
        return bool(self.moonraker_api_key)

    location: Mapped[str | None] = mapped_column(String(100))  # Group/location name
    # The build plate the operator says is on the printer ("Textured PEI Plate", ...).
    # The farm dispatcher only sends a file sliced for another plate type elsewhere
    # when this is set; NULL means "unknown, don't check".
    installed_plate: Mapped[str | None] = mapped_column(String(60), nullable=True)
    # Free text for the people at the printers: spare parts, quirks, what is fitted.
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Out of service: the printer stays connected and visible, but the farm dispatcher
    # gives it no new work. Jobs pinned to it wait; model and group jobs go to other
    # printers. Different from is_active, which disconnects the printer altogether.
    out_of_service: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    out_of_service_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    out_of_service_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    nozzle_count: Mapped[int] = mapped_column(default=1)  # 1 or 2, auto-detected from MQTT
    # Filament Track Switch: "auto" follows MQTT fila_switch, "installed"/"absent" force it.
    track_switch_mode: Mapped[str] = mapped_column(String(20), default="auto", server_default="auto")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_archive: Mapped[bool] = mapped_column(Boolean, default=True)
    print_hours_offset: Mapped[float] = mapped_column(Float, default=0.0)  # Baseline hours to add
    # What an hour of printing costs in wear on this machine (#694). Empty or 0
    # leaves wear cost off for the printer.
    wear_cost_per_hour: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Place in the order "Any model" jobs pick printers when Settings > Queue >
    # printer order is "priority" (#2915): lowest first, empty last, ties by id.
    dispatch_priority: Mapped[int | None] = mapped_column(Integer, nullable=True)
    runtime_seconds: Mapped[int] = mapped_column(
        default=0
    )  # Accumulated active runtime (RUNNING state only — see #1521)
    last_runtime_update: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )  # Last time runtime was updated
    # The printer's own print time (Moonraker job history, Bambu per-hotend
    # counters), kept by services/printer_print_time. When set, maintenance
    # counts hours on it instead of runtime_seconds + print_hours_offset.
    reported_print_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reported_print_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reported_print_counters: Mapped[str | None] = mapped_column(Text, nullable=True)
    reported_print_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # External camera configuration
    external_camera_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    external_camera_type: Mapped[str | None] = mapped_column(String(20), nullable=True)  # mjpeg, rtsp, snapshot
    external_camera_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Optional single-frame snapshot URL — when set, used for snapshot / finish-photo
    # / timelapse / plate-detect captures instead of opening the live stream and
    # skipping a warm-up frame. Bypasses MJPEG warm-up issues on sources that
    # expose a dedicated frame endpoint (e.g. go2rtc's /api/frame.jpeg). #1177.
    external_camera_snapshot_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Optional WebRTC (WHEP) endpoint for browser playback (#56). Independent of
    # the external camera toggle: browsers try it first and fall back to the
    # engine's MJPEG stream. Server-side captures never use it.
    camera_webrtc_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    camera_rotation: Mapped[int] = mapped_column(default=0)  # 0, 90, 180, 270 degrees
    # Per-role endpoint overrides {role: 'host:port'} used when the printer is
    # reached via a local connector relay (vendor-agnostic multi-port routing).
    endpoint_overrides: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Klipper: the user's picks for the light / chamber sensor where the
    # printer's config has several (or discovery is wrong). See
    # services/klipper/controls.py. {"light": "<object>", "chamber": "<object>"}.
    klipper_overrides: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Picked for the chamber light while the camera is in use (#1655). Only
    # counts when the app setting camera_light_mode is "selected".
    camera_light_auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Plate detection - check if build plate is empty before starting print
    plate_detection_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # ROI for plate detection (percentages: 0.0-1.0)
    plate_detection_roi_x: Mapped[float | None] = mapped_column(Float, nullable=True)  # X start %
    plate_detection_roi_y: Mapped[float | None] = mapped_column(Float, nullable=True)  # Y start %
    plate_detection_roi_w: Mapped[float | None] = mapped_column(Float, nullable=True)  # Width %
    plate_detection_roi_h: Mapped[float | None] = mapped_column(Float, nullable=True)  # Height %
    # Parts of the picture the check doesn't look at: [{x, y, w, h, camera}], fractions of the picture (OPHQ-103)
    plate_check_ignore: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Look through the camera inside the printer too when an external one is the main one (OPHQ-117)
    plate_check_both_cameras: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Queue: True after a print finishes/fails, until user acknowledges the plate is cleared.
    # Persisted so the gate survives crashes and power cycles (issue #961).
    awaiting_plate_clear: Mapped[bool] = mapped_column(Boolean, default=False)
    # Device identity: the printer host's primary NIC MAC, recorded while the
    # printer is reachable. For Klipper/Moonraker (whose serial_number is a random
    # synthetic id) this is the only stable hardware key, used to re-identify a
    # printer that changed IP (offline-relocate / relink flow). Normalized lower-case.
    mac_address: Mapped[str | None] = mapped_column(String(17), nullable=True)
    # Per-printer settings (DB is the source of truth; previously client-only).
    # chamber_heater: printer has a controllable chamber heater → show the control.
    chamber_heater: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # show_filament_panel: show the multi-material (AMS/CFS/MMU) panel for this printer.
    show_filament_panel: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    # show_bed_ejection: opt-in — show the bed-ejection & continuous-printing panel.
    show_bed_ejection: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Server-side bed ejection (services/bed_ejection.py): run this profile after a
    # successful print and clear the plate gate when it worked. consecutive_ejects
    # counts automatic ejects since a person last cleared the plate.
    auto_eject: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    ejection_profile_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    consecutive_ejects: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Optional per-printer WLED preset mapping. WLED owns all visual effects.
    wled_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    # Relationships
    archives: Mapped[list["PrintArchive"]] = relationship(back_populates="printer", cascade="all, delete-orphan")
    # Deleted with the printer, as providers: unassigned plugs are everyone's.
    smart_plugs: Mapped[list["SmartPlug"]] = relationship(back_populates="printer", cascade="all, delete-orphan")
    # Deleted with the printer: setting their printer_id to NULL (the default)
    # would make them providers for all printers.
    notification_providers: Mapped[list["NotificationProvider"]] = relationship(
        back_populates="printer", cascade="all, delete-orphan"
    )
    maintenance_items: Mapped[list["PrinterMaintenance"]] = relationship(
        back_populates="printer", cascade="all, delete-orphan"
    )
    kprofile_notes: Mapped[list["KProfileNote"]] = relationship(back_populates="printer", cascade="all, delete-orphan")
    ams_history: Mapped[list["AMSSensorHistory"]] = relationship(back_populates="printer", cascade="all, delete-orphan")
    sensor_history: Mapped[list["PrinterSensorHistory"]] = relationship(
        back_populates="printer", cascade="all, delete-orphan"
    )
    ha_sensors: Mapped[list["PrinterHASensor"]] = relationship(back_populates="printer", cascade="all, delete-orphan")


from backend.app.models.ams_history import AMSSensorHistory  # noqa: E402
from backend.app.models.archive import PrintArchive  # noqa: E402
from backend.app.models.kprofile_note import KProfileNote  # noqa: E402
from backend.app.models.maintenance import PrinterMaintenance  # noqa: E402
from backend.app.models.notification import NotificationProvider  # noqa: E402
from backend.app.models.printer_ha_sensor import PrinterHASensor  # noqa: E402
from backend.app.models.printer_sensor_history import PrinterSensorHistory  # noqa: E402
from backend.app.models.smart_plug import SmartPlug  # noqa: E402
