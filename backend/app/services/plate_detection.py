"""Build plate empty detection using OpenCV.

Analyzes camera frames to detect if there are objects on the build plate.
Uses calibration-based difference detection - compares current frame to
a reference image of the empty plate.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)

# Optional OpenCV import - feature disabled if not available
try:
    import cv2
    import numpy as np

    OPENCV_AVAILABLE = True
except ImportError:
    OPENCV_AVAILABLE = False
    logger.info("OpenCV not available - plate detection feature disabled")


# The camera inside a printer that also has an external one (which is then the main one)
SECOND = "built_in"


def _get_calibration_dir() -> Path:
    """Get the calibration directory from settings (ensures persistence in Docker)."""
    from backend.app.core.config import settings

    return settings.plate_calibration_dir


_REFERENCE_FILE = re.compile(r"printer_(\d+)_(?:ref_\d+\.jpg|metadata\.json)")


def _reference_files() -> list[tuple[int, Path]]:
    directory = _get_calibration_dir()
    if not directory.is_dir():
        return []
    return [
        (int(m[1]), path) for path in directory.iterdir() if (m := _REFERENCE_FILE.fullmatch(path.name)) is not None
    ]


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError as e:
        logger.warning("Could not remove plate reference %s: %s", path, e)


def remove_printer_references(printer_id: int) -> None:
    """Remove a deleted printer's plate references (camera images of its bed).

    Named by printer id, so the next printer given the id (SQLite reuses it)
    would show them and compare its plate against them.
    """
    for owner, path in _reference_files():
        if owner == printer_id:
            _remove(path)


class PlateDetectionResult:
    """Result of plate detection analysis."""

    def __init__(
        self,
        is_empty: bool,
        confidence: float,
        difference_percent: float,
        message: str,
        debug_image: bytes | None = None,
        needs_calibration: bool = False,
        failure_reason: str | None = None,
    ):
        self.is_empty = is_empty
        self.confidence = confidence  # 0.0 to 1.0
        self.difference_percent = difference_percent  # How different from reference
        self.message = message
        self.debug_image = debug_image  # Optional annotated image for debugging
        self.needs_calibration = needs_calibration  # True if no reference image exists
        # Why the check could not run (no_camera_frame, decode_failed,
        # analysis_error, opencv_missing); None when it ran. is_empty is then
        # True only so that a print is not blocked.
        self.failure_reason = failure_reason

    def to_dict(self) -> dict:
        return {
            "is_empty": bool(self.is_empty),
            "confidence": float(round(self.confidence, 2)),
            "difference_percent": float(round(self.difference_percent, 2)),
            "message": self.message,
            "has_debug_image": self.debug_image is not None,
            "needs_calibration": bool(self.needs_calibration),
            "failure_reason": self.failure_reason,
        }


class PlateDetector:
    """Detects if the build plate is empty using calibration-based difference detection."""

    # Default region of interest (ROI) as percentage of image dimensions
    # These define where the build plate typically appears in the camera view
    # Format: (x_start%, y_start%, width%, height%)
    DEFAULT_ROI = (0.15, 0.35, 0.70, 0.55)  # Center-lower portion of frame

    # Detection thresholds for difference detection
    # Using mean pixel difference (0-100% scale)
    # Small objects may only cause 1-2% mean difference
    DEFAULT_DIFFERENCE_THRESHOLD = 1.0
    DEFAULT_BLUR_SIZE = 21  # Gaussian blur kernel size (must be odd) - unused with edge detection

    def __init__(
        self,
        roi: tuple[float, float, float, float] | None = None,
        difference_threshold: float = DEFAULT_DIFFERENCE_THRESHOLD,
        blur_size: int = DEFAULT_BLUR_SIZE,
        camera: str | None = None,
        zones: list[dict] | None = None,
    ):
        """Initialize the plate detector.

        Args:
            roi: Region of interest as (x%, y%, w%, h%) - percentages of image size
            difference_threshold: Percentage of pixels that must differ to trigger "not empty"
            blur_size: Gaussian blur kernel size for noise reduction
            camera: ``SECOND`` for a printer's other camera, whose pictures are kept apart; None for the main one
            zones: parts of the picture that don't count, each ``{x, y, w, h}`` as fractions of it, with the
                ``camera`` it is for (as above)
        """
        if not OPENCV_AVAILABLE:
            raise RuntimeError("OpenCV is not installed. Install with: pip install opencv-python-headless")

        self.roi = roi or self.DEFAULT_ROI
        self.difference_threshold = difference_threshold
        self.blur_size = blur_size if blur_size % 2 == 1 else blur_size + 1  # Must be odd
        self.camera = camera
        self.zones = [z for z in zones or [] if (z.get("camera") or None) == camera]

    # Maximum number of reference images to store of one kind (empty, or not ready) from one camera
    MAX_REFERENCES = 5
    # ... and of all kinds and both cameras together
    MAX_SLOTS = 20

    def _get_metadata_path(self, printer_id: int) -> Path:
        """Get the path to the metadata JSON file for a printer."""
        _get_calibration_dir().mkdir(parents=True, exist_ok=True)
        return _get_calibration_dir() / f"printer_{printer_id}_metadata.json"

    def _load_metadata(self, printer_id: int) -> dict:
        """Load metadata for a printer's references."""
        import json

        meta_path = self._get_metadata_path(printer_id)
        if meta_path.exists():
            try:
                with open(meta_path) as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError, KeyError, ValueError):
                pass
        return {"references": {}}

    def _save_metadata(self, printer_id: int, metadata: dict) -> None:
        """Save metadata for a printer's references."""
        import json

        meta_path = self._get_metadata_path(printer_id)
        with open(meta_path, "w") as f:
            json.dump(metadata, f, indent=2)

    def _get_reference_paths(self, printer_id: int) -> list[Path]:
        """Get all existing reference image paths for a printer."""
        _get_calibration_dir().mkdir(parents=True, exist_ok=True)
        paths = []
        for i in range(self.MAX_SLOTS):
            path = _get_calibration_dir() / f"printer_{printer_id}_ref_{i}.jpg"
            if path.exists():
                paths.append(path)
        return paths

    def _slots(self, printer_id: int, not_ready: bool = False) -> list[int]:
        """The slots that hold this camera's pictures of one kind, oldest first."""
        refs = self._load_metadata(printer_id).get("references", {})
        return [
            i
            for i in range(self.MAX_SLOTS)
            if (_get_calibration_dir() / f"printer_{printer_id}_ref_{i}.jpg").exists()
            and (refs.get(str(i), {}).get("camera") or None) == self.camera
            and bool(refs.get(str(i), {}).get("not_ready")) == not_ready
        ]

    def get_references(self, printer_id: int) -> list[dict]:
        """Get all references with metadata for a printer.

        Returns list of dicts with: index, label, timestamp, has_image
        """

        metadata = self._load_metadata(printer_id)
        refs = metadata.get("references", {})
        result = []

        for i in range(self.MAX_SLOTS):
            path = _get_calibration_dir() / f"printer_{printer_id}_ref_{i}.jpg"
            if path.exists():
                ref_meta = refs.get(str(i), {})
                result.append(
                    {
                        "index": i,
                        "label": ref_meta.get("label", ""),
                        "timestamp": ref_meta.get("timestamp", ""),
                        "camera": ref_meta.get("camera") or None,
                        "not_ready": bool(ref_meta.get("not_ready")),
                        "has_image": True,
                    }
                )

        return result

    def update_reference_label(self, printer_id: int, index: int, label: str) -> bool:
        """Update the label for a reference."""
        if index < 0 or index >= self.MAX_SLOTS:
            return False

        path = _get_calibration_dir() / f"printer_{printer_id}_ref_{index}.jpg"
        if not path.exists():
            return False

        metadata = self._load_metadata(printer_id)
        if "references" not in metadata:
            metadata["references"] = {}
        if str(index) not in metadata["references"]:
            metadata["references"][str(index)] = {}

        metadata["references"][str(index)]["label"] = label
        self._save_metadata(printer_id, metadata)
        return True

    def delete_reference(self, printer_id: int, index: int) -> bool:
        """Delete a specific reference by index."""
        if index < 0 or index >= self.MAX_SLOTS:
            return False

        path = _get_calibration_dir() / f"printer_{printer_id}_ref_{index}.jpg"
        if not path.exists():
            return False

        # Delete image
        logger.info("Deleting reference %s for printer %s: %s", index, printer_id, path)
        path.unlink()

        # Remove from metadata
        metadata = self._load_metadata(printer_id)
        refs = metadata.get("references", {})
        if str(index) in refs:
            del refs[str(index)]
        metadata["references"] = refs
        self._save_metadata(printer_id, metadata)

        # Shift remaining references down to fill the gap
        for i in range(index + 1, self.MAX_SLOTS):
            old_img = _get_calibration_dir() / f"printer_{printer_id}_ref_{i}.jpg"
            new_img = _get_calibration_dir() / f"printer_{printer_id}_ref_{i - 1}.jpg"
            if old_img.exists():
                old_img.rename(new_img)
                # Also shift metadata
                if str(i) in refs:
                    refs[str(i - 1)] = refs[str(i)]
                    del refs[str(i)]

        metadata["references"] = refs
        self._save_metadata(printer_id, metadata)
        return True

    def get_reference_thumbnail(self, printer_id: int, index: int, max_size: int = 150) -> bytes | None:
        """Get a thumbnail of a reference image.

        Returns JPEG bytes or None if not found.
        """
        path = _get_calibration_dir() / f"printer_{printer_id}_ref_{index}.jpg"
        if not path.exists():
            return None

        try:
            img = cv2.imread(str(path))
            if img is None:
                return None

            # Calculate thumbnail size maintaining aspect ratio
            h, w = img.shape[:2]
            if w > h:
                new_w = max_size
                new_h = int(h * max_size / w)
            else:
                new_h = max_size
                new_w = int(w * max_size / h)

            thumb = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_AREA)
            _, buffer = cv2.imencode(".jpg", thumb, [cv2.IMWRITE_JPEG_QUALITY, 80])
            return buffer.tobytes()
        except Exception as e:
            logger.error("Error creating thumbnail: %s", e)
            return None

    def _blank_zones(self, frame: np.ndarray) -> np.ndarray:
        """The frame with the zones that don't count filled in, the same way in every picture that is compared."""
        if not self.zones:
            return frame
        height, width = frame.shape[:2]
        frame = frame.copy()
        for z in self.zones:
            x, y = int(width * z["x"]), int(height * z["y"])
            frame[y : y + int(height * z["h"]) + 1, x : x + int(width * z["w"]) + 1] = 127
        return frame

    def _extract_roi(self, frame: np.ndarray) -> tuple[np.ndarray, int, int, int, int]:
        """Extract the region of interest from a frame.

        Returns:
            Tuple of (roi_frame, x_start, y_start, roi_width, roi_height)
        """
        height, width = frame.shape[:2]
        x_start = int(width * self.roi[0])
        y_start = int(height * self.roi[1])
        roi_width = int(width * self.roi[2])
        roi_height = int(height * self.roi[3])
        roi_frame = frame[y_start : y_start + roi_height, x_start : x_start + roi_width]
        return roi_frame, x_start, y_start, roi_width, roi_height

    def _preprocess_for_comparison(self, frame: np.ndarray) -> np.ndarray:
        """Preprocess a frame for comparison.

        Uses heavy blur to create "blob" representation - smooths out texture
        and noise while preserving large objects. Then normalizes brightness
        to reduce lighting sensitivity.
        """
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        # Very heavy blur to smooth texture, keep only large shapes
        blurred = cv2.GaussianBlur(gray, (51, 51), 0)
        # Normalize to 0-255 range to reduce brightness sensitivity
        normalized = cv2.normalize(blurred, None, 0, 255, cv2.NORM_MINMAX)
        return normalized

    def calibrate(
        self, image_data: bytes, printer_id: int, label: str | None = None, not_ready: bool = False
    ) -> tuple[bool, str, int]:
        """Calibrate by saving a reference image of the empty plate, or of one that is not ready.

        Stores up to MAX_REFERENCES (5) images of a kind per camera. When they are full,
        the oldest one of that kind is removed and others are shifted.

        Args:
            image_data: JPEG image data as bytes
            printer_id: Printer database ID
            label: Optional label for this reference (e.g., "High Temp Plate")
            not_ready: The picture shows a plate that is not ready: a part, a purge line, no plate at all

        Returns:
            Tuple of (success, message, index) where index is the slot used
        """
        from datetime import datetime

        try:
            # Decode image
            nparr = np.frombuffer(image_data, np.uint8)
            frame = cv2.imdecode(nparr, cv2.IMREAD_COLOR)

            if frame is None:
                return False, "Failed to decode image", -1

            # Room for one more of this kind
            num_kind = len(self._slots(printer_id, not_ready))
            if num_kind >= self.MAX_REFERENCES:
                self.delete_reference(printer_id, self._slots(printer_id, not_ready)[0])
                num_kind = self.MAX_REFERENCES - 1

            # Save to next available slot
            slot_index = len(self._get_reference_paths(printer_id))
            reference_path = _get_calibration_dir() / f"printer_{printer_id}_ref_{slot_index}.jpg"
            write_success = cv2.imwrite(str(reference_path), frame, [cv2.IMWRITE_JPEG_QUALITY, 95])

            if not write_success:
                logger.error("cv2.imwrite failed for %s", reference_path)
                return False, "Failed to save reference image", -1

            # Verify the file actually exists and has content
            if not reference_path.exists():
                logger.error("Reference image not found after save: %s", reference_path)
                return False, "Reference image not found after save", -1

            file_size = reference_path.stat().st_size
            if file_size < 1000:  # JPEG should be at least 1KB
                logger.error("Reference image too small (%s bytes): %s", file_size, reference_path)
                reference_path.unlink()  # Clean up invalid file
                return False, f"Reference image corrupted (only {file_size} bytes)", -1

            logger.info("Saved reference image: %s (%s bytes)", reference_path, file_size)

            # Save metadata
            metadata = self._load_metadata(printer_id)
            if "references" not in metadata:
                metadata["references"] = {}
            metadata["references"][str(slot_index)] = {
                "label": label or "",
                "timestamp": datetime.now().isoformat(),
                **({"camera": self.camera} if self.camera else {}),
                **({"not_ready": True} if not_ready else {}),
            }
            self._save_metadata(printer_id, metadata)

            logger.info(
                f"Saved plate calibration reference {num_kind + 1}/{self.MAX_REFERENCES} for printer {printer_id}"
            )
            kind = "Not-ready picture" if not_ready else "Calibration"
            return True, f"{kind} saved ({num_kind + 1}/{self.MAX_REFERENCES} references)", slot_index

        except Exception as e:
            logger.exception("Error during plate calibration")
            # Don't expose exception details to user - log has full info
            error_type = type(e).__name__
            return False, f"Calibration error: {error_type}", -1

    def get_calibration_count(self, printer_id: int) -> int:
        """Get the number of pictures of this camera's empty plate."""
        return len(self._slots(printer_id))

    def has_calibration(self, printer_id: int, plate_type: str | None = None) -> bool:
        """Check if there is a picture of this camera's empty plate."""
        return len(self._slots(printer_id)) > 0

    def analyze_frame(
        self, image_data: bytes, printer_id: int, plate_type: str | None = None, include_debug_image: bool = False
    ) -> PlateDetectionResult:
        """Analyze a camera frame to detect if the plate is empty.

        Compares the current frame to all calibration reference images and uses
        the best match (lowest difference) for the final result.

        Args:
            image_data: JPEG image data as bytes
            printer_id: Printer database ID (for reference lookup)
            plate_type: Unused - kept for API compatibility
            include_debug_image: If True, include annotated image in result

        Returns:
            PlateDetectionResult with analysis results
        """
        try:
            # Check for calibration
            def paths(slots):
                return [_get_calibration_dir() / f"printer_{printer_id}_ref_{i}.jpg" for i in slots]

            reference_paths = paths(self._slots(printer_id))
            if not reference_paths:
                return PlateDetectionResult(
                    is_empty=True,  # Default to empty when not calibrated
                    confidence=0.0,
                    difference_percent=0.0,
                    message="No calibration - please calibrate with empty plate first",
                    needs_calibration=True,
                )

            # Decode current image
            nparr = np.frombuffer(image_data, np.uint8)
            current_frame = cv2.imdecode(nparr, cv2.IMREAD_COLOR)

            if current_frame is None:
                return PlateDetectionResult(
                    is_empty=True,
                    confidence=0.0,
                    difference_percent=0.0,
                    message="Failed to decode current image",
                    failure_reason="decode_failed",
                )

            # Extract ROI from current frame
            current_roi, x_start, y_start, roi_width, roi_height = self._extract_roi(self._blank_zones(current_frame))
            current_processed = self._preprocess_for_comparison(current_roi)

            # Compare against all references, find best match (lowest difference)
            best_difference_percent = float("inf")
            best_ref_idx = -1
            best_diff = None

            def compare(ref_path):
                """(difference in percent, the difference itself) to one kept picture, or None when it can't be read."""
                reference_frame = cv2.imread(str(ref_path), cv2.IMREAD_COLOR)
                if reference_frame is None:
                    return None

                # Ensure same dimensions
                if current_frame.shape != reference_frame.shape:
                    reference_frame = cv2.resize(reference_frame, (current_frame.shape[1], current_frame.shape[0]))

                # Extract ROI and preprocess
                reference_roi, _, _, _, _ = self._extract_roi(self._blank_zones(reference_frame))
                diff = cv2.absdiff(current_processed, self._preprocess_for_comparison(reference_roi))
                return (float(diff.mean()) / 255.0) * 100, diff

            for idx, ref_path in enumerate(reference_paths):
                found = compare(ref_path)
                if found and found[0] < best_difference_percent:
                    best_difference_percent, best_diff = found
                    best_ref_idx = idx

            if best_ref_idx == -1:
                return PlateDetectionResult(
                    is_empty=True,
                    confidence=0.0,
                    difference_percent=0.0,
                    message="Failed to load any reference images - please recalibrate",
                    needs_calibration=True,
                )

            difference_percent = best_difference_percent

            # Determine if plate is empty (use best match)
            is_empty = difference_percent < self.difference_threshold

            # A picture of a plate that is not ready wins when it looks more like this one
            looks_not_ready = False
            others: list[float] = []
            if is_empty:
                others = [found[0] for p in paths(self._slots(printer_id, not_ready=True)) if (found := compare(p))]
                if others and min(others) < difference_percent:
                    is_empty, looks_not_ready = False, True

            # Calculate confidence
            if is_empty:
                # Higher confidence when very little difference
                confidence = 1.0 - min(1.0, difference_percent / self.difference_threshold)
            else:
                # Higher confidence when clearly different
                confidence = min(1.0, difference_percent / (self.difference_threshold * 2))
            if looks_not_ready:
                confidence = min(1.0, (difference_percent - min(others)) / difference_percent)

            # Generate message
            num_refs = len(reference_paths)
            if is_empty:
                message = (
                    f"Plate appears empty (difference: {difference_percent:.1f}%, ref {best_ref_idx + 1}/{num_refs})"
                )
            elif looks_not_ready:
                message = f"The plate looks like a picture of one that is not ready (difference: {min(others):.1f}%, to the empty plate {difference_percent:.1f}%)"
            else:
                message = f"Objects detected on plate (difference: {difference_percent:.1f}%, best ref {best_ref_idx + 1}/{num_refs})"

            # Generate debug image if requested
            debug_image = None
            if include_debug_image and best_diff is not None:
                debug_frame = current_frame.copy()

                # Draw ROI rectangle
                cv2.rectangle(
                    debug_frame,
                    (x_start, y_start),
                    (x_start + roi_width, y_start + roi_height),
                    (0, 255, 0),
                    2,
                )

                for z in self.zones:
                    x, y = int(debug_frame.shape[1] * z["x"]), int(debug_frame.shape[0] * z["y"])
                    corner = (x + int(debug_frame.shape[1] * z["w"]), y + int(debug_frame.shape[0] * z["h"]))
                    cv2.rectangle(  # pyright: ignore[reportPossiblyUnboundVariable]
                        debug_frame, (x, y), corner, (160, 160, 160), 2
                    )

                # Create colored difference overlay
                # Red = areas that are different from reference
                # Amplify diff for visibility (multiply by 3, cap at 255)
                diff_amplified = np.minimum(best_diff * 3, 255).astype(np.uint8)
                diff_colored = cv2.cvtColor(diff_amplified, cv2.COLOR_GRAY2BGR)
                diff_colored[:, :, 0] = 0  # Remove blue
                diff_colored[:, :, 1] = 0  # Remove green
                # Red channel has the diff

                # Overlay difference on ROI
                roi_overlay = debug_frame[y_start : y_start + roi_height, x_start : x_start + roi_width]
                cv2.addWeighted(diff_colored, 0.5, roi_overlay, 0.5, 0, roi_overlay)

                # Add status text
                status_text = "EMPTY" if is_empty else "OBJECTS DETECTED"
                color = (0, 255, 0) if is_empty else (0, 0, 255)
                cv2.putText(debug_frame, status_text, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 1, color, 2)
                cv2.putText(
                    debug_frame,
                    f"Diff: {difference_percent:.1f}% (ref {best_ref_idx + 1}/{num_refs})",
                    (10, 60),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.7,
                    color,
                    2,
                )
                cv2.putText(
                    debug_frame,
                    f"Confidence: {confidence:.0%}",
                    (10, 90),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.7,
                    color,
                    2,
                )

                # Encode debug image as JPEG
                _, buffer = cv2.imencode(".jpg", debug_frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
                debug_image = buffer.tobytes()

            return PlateDetectionResult(
                is_empty=is_empty,
                confidence=confidence,
                difference_percent=difference_percent,
                message=message,
                debug_image=debug_image,
            )

        except Exception as e:
            logger.exception("Error analyzing frame for plate detection")
            return PlateDetectionResult(
                is_empty=True,  # Default to empty on error (don't block prints)
                confidence=0.0,
                difference_percent=0.0,
                message=f"Analysis error: {e!s}",
                failure_reason="analysis_error",
            )


async def capture_camera_image(
    printer_id: int,
    ip_address: str,
    access_code: str,
    model: str,
    external_camera_url: str | None = None,
    external_camera_type: str | None = None,
    use_external: bool = False,
    external_camera_snapshot_url: str | None = None,
) -> tuple[bytes | None, str]:
    """Capture an image from the printer camera.

    If there's an active camera stream, uses the buffered frame instead of
    creating a new connection (which would fail while stream is active).

    Returns:
        Tuple of (image_data, camera_source) or (None, error_message)
    """
    image_data: bytes | None = None
    camera_source = "unknown"

    # Try external camera first if requested and available
    if use_external and external_camera_url and external_camera_type:
        try:
            from backend.app.api.routes.camera import live_frame_for_capture
            from backend.app.services.external_camera import capture_frame

            # What this function's docstring already promised, but only the
            # built-in fallback below delivered: an external camera is
            # single-reader too, so capturing while a viewer watches fails
            # (#2707).
            defer, buffered = live_frame_for_capture(printer_id)
            if defer:
                if buffered:
                    image_data = buffered
                    camera_source = "external (buffered)"
                    logger.debug("Using buffered external frame for printer %s", printer_id)
            else:
                image_data = await capture_frame(
                    external_camera_url,
                    external_camera_type,
                    snapshot_url=external_camera_snapshot_url,
                )
                if image_data:
                    camera_source = "external"
                    logger.debug("Captured frame from external camera for printer %s", printer_id)
        except Exception as e:
            logger.warning("Failed to capture from external camera: %s", e)

    # Fall back to built-in camera
    if image_data is None:
        # First, check if there's an active stream with a buffered frame
        # This avoids blocking when camera viewer is open
        try:
            from backend.app.api.routes.camera import get_buffered_frame

            buffered = get_buffered_frame(printer_id)
            if buffered:
                image_data = buffered
                camera_source = "built-in (buffered)"
                logger.debug("Using buffered frame from active stream for printer %s", printer_id)
        except Exception as e:
            logger.debug("Could not get buffered frame: %s", e)

        # If no buffered frame, try to capture a new one
        if image_data is None:
            import tempfile

            from backend.app.services.camera import capture_camera_frame

            fd, tmp_name = tempfile.mkstemp(suffix=".jpg")
            os.close(fd)
            tmp_path = Path(tmp_name)
            tmp_path.chmod(0o600)

            try:
                success = await capture_camera_frame(ip_address, access_code, model, tmp_path, timeout=10)
                if success:
                    with open(tmp_path, "rb") as f:
                        image_data = f.read()
                    camera_source = "built-in"
                    logger.debug("Captured frame from built-in camera for printer %s", printer_id)
            finally:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass  # Best-effort cleanup of temporary camera capture file

    return image_data, camera_source


async def _capture_built_in(printer_id: int, ip_address: str, access_code: str, model: str) -> bytes | None:
    """A picture from the camera inside the printer and from no other: while the external one is in use, the live
    view's frames are its."""
    import tempfile

    from backend.app.services.camera import capture_camera_frame

    fd, tmp_name = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        if await capture_camera_frame(ip_address, access_code, model, tmp_path, timeout=10):
            return tmp_path.read_bytes()
    except Exception as e:
        logger.warning("Failed to capture from the built-in camera of printer %s: %s", printer_id, e)
    finally:
        tmp_path.unlink(missing_ok=True)
    return None


def check_settings(printer) -> dict:
    """What a printer's settings say about its plate check, as arguments for check_plate_empty and calibrate_plate."""

    def of(name, default=None):
        return getattr(printer, name, default)

    external = bool(of("external_camera_enabled") and of("external_camera_url") and of("external_camera_type"))
    corner = [of(f"plate_detection_roi_{k}") for k in "xywh"]
    zones = of("plate_check_ignore")
    return {
        "printer_id": printer.id,
        "ip_address": printer.ip_address,
        "access_code": printer.access_code,
        "model": printer.model,
        "external_camera_url": of("external_camera_url"),
        "external_camera_type": of("external_camera_type"),
        "external_camera_snapshot_url": of("external_camera_snapshot_url"),
        "use_external": external,
        "roi": tuple(corner) if all(v is not None for v in corner) else None,
        "zones": zones if isinstance(zones, list) else None,
        "second_camera": external and of("plate_check_both_cameras") is True,
    }


async def check_plate_empty(
    printer_id: int,
    ip_address: str,
    access_code: str,
    model: str,
    plate_type: str | None = None,
    include_debug_image: bool = False,
    external_camera_url: str | None = None,
    external_camera_type: str | None = None,
    use_external: bool = False,
    roi: tuple[float, float, float, float] | None = None,
    external_camera_snapshot_url: str | None = None,
    zones: list[dict] | None = None,
    second_camera: bool = False,
) -> PlateDetectionResult:
    """Check if the build plate is empty for a printer.

    Args:
        printer_id: Printer database ID
        ip_address: Printer IP address
        access_code: Printer access code
        model: Printer model string
        plate_type: Type of build plate for calibration lookup
        include_debug_image: If True, include annotated image in result
        external_camera_url: URL of external camera (if configured)
        external_camera_type: Type of external camera (mjpeg, rtsp, snapshot)
        use_external: If True, prefer external camera over built-in
        roi: Region of interest as (x%, y%, w%, h%) - percentages of image size
        zones: Parts of the picture that don't count (see PlateDetector)
        second_camera: Look through the camera inside the printer too, beside the external one. The plate is empty
            only when both say so, and a camera that can't tell counts as a check that did not run.

    Returns:
        PlateDetectionResult with analysis results
    """
    if not OPENCV_AVAILABLE:
        return PlateDetectionResult(
            is_empty=True,
            confidence=0.0,
            difference_percent=0.0,
            message="OpenCV not available - plate detection disabled",
            failure_reason="opencv_missing",
        )

    image_data, camera_source = await capture_camera_image(
        printer_id,
        ip_address,
        access_code,
        model,
        external_camera_url,
        external_camera_type,
        use_external,
        external_camera_snapshot_url=external_camera_snapshot_url,
    )

    if image_data is None:
        return PlateDetectionResult(
            is_empty=True,  # Default to empty on error
            confidence=0.0,
            difference_percent=0.0,
            message="Failed to capture camera frame from any source",
            failure_reason="no_camera_frame",
        )

    # Analyze the captured frame
    detector = PlateDetector(roi=roi, zones=zones)
    result = detector.analyze_frame(image_data, printer_id, plate_type, include_debug_image)

    # Add camera source to message
    result.message = f"[{camera_source}] {result.message}"

    if second_camera and result.is_empty and not result.failure_reason and not result.needs_calibration:
        frame = await _capture_built_in(printer_id, ip_address, access_code, model)
        if frame is None:
            result.failure_reason = "no_camera_frame"
            result.message = "Failed to capture a picture from the camera inside the printer"
            return result
        # The box around the plate is set for the main camera, so the other one looks at all of its picture.
        other = PlateDetector(roi=(0.0, 0.0, 1.0, 1.0), camera=SECOND, zones=zones)
        second = other.analyze_frame(frame, printer_id, plate_type, include_debug_image)
        second.message = f"[camera inside the printer] {second.message}"
        if not second.is_empty or second.failure_reason or second.needs_calibration:
            return second
        result.message = f"{result.message}; {second.message}"

    return result


async def calibrate_plate(
    printer_id: int,
    ip_address: str,
    access_code: str,
    model: str,
    label: str | None = None,
    external_camera_url: str | None = None,
    external_camera_type: str | None = None,
    use_external: bool = False,
    external_camera_snapshot_url: str | None = None,
    second_camera: bool = False,
    not_ready: bool = False,
) -> tuple[bool, str, int]:
    """Calibrate plate detection by capturing a reference image of the empty plate.

    Args:
        printer_id: Printer database ID
        ip_address: Printer IP address
        access_code: Printer access code
        model: Printer model string
        label: Optional label for this reference (e.g., "High Temp Plate")
        external_camera_url: URL of external camera (if configured)
        external_camera_type: Type of external camera (mjpeg, rtsp, snapshot)
        use_external: If True, prefer external camera over built-in

    Returns:
        Tuple of (success, message, index)
    """
    if not OPENCV_AVAILABLE:
        return False, "OpenCV not available - plate detection disabled", -1

    image_data, camera_source = await capture_camera_image(
        printer_id,
        ip_address,
        access_code,
        model,
        external_camera_url,
        external_camera_type,
        use_external,
        external_camera_snapshot_url=external_camera_snapshot_url,
    )

    if image_data is None:
        return False, "Failed to capture camera frame for calibration", -1

    # Both pictures are taken before either is kept, so the two cameras never know different plates
    second_data = None
    if second_camera:
        second_data = await _capture_built_in(printer_id, ip_address, access_code, model)
        if second_data is None:
            return False, "Failed to capture a picture from the camera inside the printer", -1

    success, message, index = PlateDetector().calibrate(image_data, printer_id, label, not_ready)
    if success and second_data is not None:
        success, message, index = PlateDetector(camera=SECOND).calibrate(second_data, printer_id, label, not_ready)
        camera_source = f"{camera_source} and the camera inside the printer"

    if success:
        message = f"[{camera_source}] {message}"

    return success, message, index


def get_calibration_status(printer_id: int, plate_type: str | None = None) -> dict:
    """Get calibration status for a printer.

    Returns:
        Dict with calibration info including reference count
    """
    if not OPENCV_AVAILABLE:
        return {
            "available": False,
            "calibrated": False,
            "reference_count": 0,
            "max_references": 5,
            "message": "OpenCV not available",
        }

    detector = PlateDetector()
    calibrated = detector.has_calibration(printer_id)
    ref_count = detector.get_calibration_count(printer_id)

    if calibrated:
        message = f"Calibrated with {ref_count}/{detector.MAX_REFERENCES} reference(s)"
    else:
        message = "Not calibrated - please calibrate with empty plate"

    return {
        "available": True,
        "calibrated": calibrated,
        "reference_count": ref_count,
        "max_references": detector.MAX_REFERENCES,
        "message": message,
    }


def is_plate_detection_available() -> bool:
    """Check if plate detection feature is available (OpenCV installed)."""
    return OPENCV_AVAILABLE
