#!/usr/bin/env python3
"""Small ZWO ASI live-view service for Raspberry Pi and macOS."""

from __future__ import annotations

import ctypes as C
import io
import json
import os
import re
import signal
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from PIL import Image

def default_asi_sdk():
    if sys.platform == "darwin":
        candidates = (
            Path.home() / ".local/share/zwo-asi-sdk/lib/mac_arm64/libASICamera2.dylib",
            Path.home() / ".local/share/zwo-asi-sdk/lib/mac/libASICamera2.dylib",
            Path("/opt/homebrew/lib/libASICamera2.dylib"),
            Path("/usr/local/lib/libASICamera2.dylib"),
        )
        return next((path for path in candidates if path.is_file()), candidates[0])
    return Path("/usr/local/lib/libASICamera2.so")


SDK = Path(os.environ.get("ASI_SDK", str(default_asi_sdk()))).expanduser()
HOST = os.environ.get("PIER_CAMERA_HOST", "127.0.0.1")
PORT = int(os.environ.get("PIER_CAMERA_PORT", "8088"))
DEFAULT_DATA_DIR = (Path.home() / "Library/Application Support/Pier Camera/data"
                    if sys.platform == "darwin" else Path("/var/lib/pier-camera"))
DATA_DIR = Path(os.environ.get("PIER_CAMERA_DATA_DIR", str(DEFAULT_DATA_DIR))).expanduser()
IMAGE_DIR = Path(os.environ.get("PIER_CAMERA_IMAGE_DIR", str(DATA_DIR / "images"))).expanduser()
RECORDING_DIR = Path(os.environ.get("PIER_CAMERA_RECORDING_DIR", str(DATA_DIR / "recordings"))).expanduser()
STATE_DB = Path(os.environ.get("PIER_CAMERA_STATE_DB", str(DATA_DIR / "state.sqlite3"))).expanduser()
SNAPSHOT_API = os.environ.get("PIER_CAMERA_SNAPSHOT_API", "").strip().rstrip("/")
SNAPSHOT_TOKEN = os.environ.get("PIER_CAMERA_SNAPSHOT_TOKEN", "").strip()
SNAPSHOT_INTERVAL = max(60, int(os.environ.get("PIER_CAMERA_SNAPSHOT_INTERVAL", "300")))
SNAPSHOT_INTERVAL_OPTIONS = (1, 2, 5, 10, 15, 30, 60)
DEFAULT_SNAPSHOT_MINUTES = SNAPSHOT_INTERVAL // 60 if SNAPSHOT_INTERVAL % 60 == 0 and SNAPSHOT_INTERVAL // 60 in SNAPSHOT_INTERVAL_OPTIONS else 5


def image_from_zwo(raw, size):
    """Convert ZWO ASI_IMG_RGB24 bytes (BGR byte order) to a Pillow RGB image."""
    return Image.frombytes("RGB", size, raw, "raw", "BGR")


def snapshot_upload_url(store):
    configured = store.preference("snapshot_upload_url", None)
    return (configured if configured is not None and configured.strip() else SNAPSHOT_API).strip().rstrip("/")


def snapshot_interval_seconds(store):
    try:
        minutes = int(store.preference("snapshot_upload_interval_minutes", str(DEFAULT_SNAPSHOT_MINUTES)))
    except (TypeError, ValueError):
        minutes = DEFAULT_SNAPSHOT_MINUTES
    if minutes not in SNAPSHOT_INTERVAL_OPTIONS:
        minutes = DEFAULT_SNAPSHOT_MINUTES
    return minutes * 60


def validate_snapshot_upload_url(value):
    value = str(value or "").strip().rstrip("/")
    if not value:
        return ""
    if len(value) > 500:
        raise ValueError("Server URL must be 500 characters or fewer")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Enter an HTTP or HTTPS base URL without credentials, query, or fragment")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("Server URL has an invalid port") from exc
    return value


class CameraInfo(C.Structure):
    _fields_ = [("Name", C.c_char * 64), ("CameraID", C.c_int),
                ("MaxHeight", C.c_long), ("MaxWidth", C.c_long),
                ("IsColorCam", C.c_int), ("BayerPattern", C.c_int),
                ("SupportedBins", C.c_int * 16), ("SupportedVideoFormat", C.c_int * 8),
                ("PixelSize", C.c_double), ("MechanicalShutter", C.c_int),
                ("ST4Port", C.c_int), ("IsCoolerCam", C.c_int),
                ("IsUSB3Host", C.c_int), ("IsUSB3Camera", C.c_int),
                ("ElecPerADU", C.c_float), ("BitDepth", C.c_int),
                ("IsTriggerCam", C.c_int), ("Unused", C.c_char * 16)]


class CameraSerial(C.Structure):
    _fields_ = [("sn", C.c_ubyte * 8)]


class ControlCaps(C.Structure):
    _fields_ = [("Name", C.c_char * 64), ("Description", C.c_char * 128),
                ("MaxValue", C.c_long), ("MinValue", C.c_long),
                ("DefaultValue", C.c_long), ("IsAutoSupported", C.c_int),
                ("IsWritable", C.c_int), ("ControlType", C.c_int),
                ("Unused", C.c_char * 32)]


class StateStore:
    """Persist camera-specific controls and selection across app sessions."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS camera_settings (
                camera_id TEXT PRIMARY KEY,
                model_name TEXT NOT NULL,
                gain_value INTEGER,
                gain_auto INTEGER,
                exposure_value INTEGER,
                exposure_auto INTEGER,
                zoom REAL NOT NULL DEFAULT 1.0,
                rotation INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(camera_settings)")}
            if "zoom" not in columns:
                db.execute("ALTER TABLE camera_settings ADD COLUMN zoom REAL NOT NULL DEFAULT 1.0")
            if "rotation" not in columns:
                db.execute("ALTER TABLE camera_settings ADD COLUMN rotation INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE IF NOT EXISTS app_preferences (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS camera_aliases (
                identity TEXT PRIMARY KEY,
                alias TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS snapshot_camera_settings (
                identity TEXT PRIMARY KEY,
                model_name TEXT NOT NULL,
                gain_value INTEGER,
                gain_auto INTEGER,
                exposure_value INTEGER,
                exposure_auto INTEGER,
                updated_at TEXT NOT NULL
            )""")

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def camera_settings(self, camera_id):
        with self.lock, self.connect() as db:
            row = db.execute("SELECT model_name, gain_value, gain_auto, exposure_value, exposure_auto "
                             ", zoom, rotation FROM camera_settings WHERE camera_id=?", (str(camera_id),)).fetchone()
        if row is None:
            return None
        return {"model_name": row[0], "gain": {"value": row[1], "auto": bool(row[2])} if row[1] is not None else None,
                "exposure": {"value": row[3], "auto": bool(row[4])} if row[3] is not None else None,
                "zoom": float(row[5]), "rotation": int(row[6])}

    def save_control(self, camera_id, model_name, name, value, auto):
        columns = {"gain": ("gain_value", "gain_auto"), "exposure": ("exposure_value", "exposure_auto")}
        value_col, auto_col = columns[name]
        with self.lock, self.connect() as db:
            db.execute("INSERT OR IGNORE INTO camera_settings(camera_id, model_name, updated_at) VALUES(?,?,?)",
                       (str(camera_id), model_name, datetime.now(timezone.utc).isoformat()))
            db.execute(f"UPDATE camera_settings SET model_name=?, {value_col}=?, {auto_col}=?, updated_at=? WHERE camera_id=?",
                       (model_name, int(value), int(bool(auto)), datetime.now(timezone.utc).isoformat(), str(camera_id)))

    def snapshot_camera_settings(self, identity):
        with self.lock, self.connect() as db:
            row = db.execute("SELECT model_name, gain_value, gain_auto, exposure_value, exposure_auto "
                             "FROM snapshot_camera_settings WHERE identity=?", (str(identity),)).fetchone()
        if row is None:
            return None
        return {"model_name": row[0],
                "gain": {"value": row[1], "auto": bool(row[2])} if row[1] is not None else None,
                "exposure": {"value": row[3], "auto": bool(row[4])} if row[3] is not None else None}

    def save_snapshot_control(self, identity, model_name, name, value, auto):
        columns = {"gain": ("gain_value", "gain_auto"), "exposure": ("exposure_value", "exposure_auto")}
        value_col, auto_col = columns[name]
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self.connect() as db:
            db.execute("INSERT OR IGNORE INTO snapshot_camera_settings(identity, model_name, updated_at) VALUES(?,?,?)",
                       (str(identity), model_name, now))
            db.execute(f"UPDATE snapshot_camera_settings SET model_name=?, {value_col}=?, {auto_col}=?, updated_at=? WHERE identity=?",
                       (model_name, int(value), int(bool(auto)), now, str(identity)))

    def save_view(self, camera_id, model_name, zoom, rotation):
        with self.lock, self.connect() as db:
            db.execute("INSERT OR IGNORE INTO camera_settings(camera_id, model_name, updated_at) VALUES(?,?,?)",
                       (str(camera_id), model_name, datetime.now(timezone.utc).isoformat()))
            db.execute("UPDATE camera_settings SET model_name=?, zoom=?, rotation=?, updated_at=? WHERE camera_id=?",
                       (model_name, float(zoom), int(rotation), datetime.now(timezone.utc).isoformat(), str(camera_id)))

    def save_selection(self, camera_id):
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO app_preferences(key,value) VALUES('selected_camera_id',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(camera_id),))

    def selected_camera_id(self):
        with self.lock, self.connect() as db:
            row = db.execute("SELECT value FROM app_preferences WHERE key='selected_camera_id'").fetchone()
        try:
            return int(row[0]) if row else None
        except ValueError:
            return None

    def preference(self, key, default=None):
        with self.lock, self.connect() as db:
            row = db.execute("SELECT value FROM app_preferences WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_preference(self, key, value):
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO app_preferences(key,value) VALUES(?,?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    def camera_alias(self, identity):
        with self.lock, self.connect() as db:
            row = db.execute("SELECT alias FROM camera_aliases WHERE identity=?", (identity,)).fetchone()
        return row[0] if row else ""

    def save_camera_alias(self, identity, alias):
        with self.lock, self.connect() as db:
            if alias:
                db.execute("INSERT INTO camera_aliases(identity,alias,updated_at) VALUES(?,?,?) "
                           "ON CONFLICT(identity) DO UPDATE SET alias=excluded.alias,updated_at=excluded.updated_at",
                           (identity, alias, datetime.now(timezone.utc).isoformat()))
            else:
                db.execute("DELETE FROM camera_aliases WHERE identity=?", (identity,))


class RecordingManager:
    """Encode the camera's latest frames into local MP4 recordings."""

    VIDEO_FPS = {10, 15, 30}
    TIMELAPSE_FPS = {24, 30}
    TIMELAPSE_INTERVALS = {2, 5, 10, 30, 60}
    MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024
    VIDEO_LIMIT = 10 * 60
    MAX_TIMELAPSE_SECONDS = 24 * 60 * 60

    def __init__(self, directory):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        for incomplete in self.directory.glob(".*.partial.mp4"):
            incomplete.unlink(missing_ok=True)
        self.condition = threading.Condition()
        self.latest_frame = None
        self.active = None
        self.last_status = {"active": False, "message": "Ready to record"}

    def push(self, frame):
        with self.condition:
            self.latest_frame = frame
            self.condition.notify_all()

    def status(self):
        with self.condition:
            if not self.active:
                return dict(self.last_status)
            rec = self.active
            return {"active": True, "mode": rec["mode"], "filename": rec["filename"],
                    "fps": rec["fps"], "interval": rec["interval"], "frames": rec["frames"],
                    "elapsed": max(0, int(time.monotonic() - rec["started"])),
                    "limit": rec["max_seconds"]}

    def start(self, mode, camera, fps, interval, resolution, duration_hours):
        if mode not in {"video", "timelapse"}:
            raise ValueError("Choose Video or Time-lapse")
        fps = int(fps)
        interval = int(interval)
        allowed_fps = self.VIDEO_FPS if mode == "video" else self.TIMELAPSE_FPS
        if fps not in allowed_fps:
            raise ValueError("Unsupported frame rate")
        if mode == "timelapse" and interval not in self.TIMELAPSE_INTERVALS:
            raise ValueError("Unsupported time-lapse interval")
        duration_hours = float(duration_hours)
        if mode == "timelapse" and not 0.25 <= duration_hours <= 24:
            raise ValueError("Time-lapse duration must be between 0.25 and 24 hours")
        if resolution not in {"1080p", "full"}:
            raise ValueError("Unsupported recording size")
        if shutil.disk_usage(self.directory).free < self.MIN_FREE_BYTES:
            raise RuntimeError("At least 2 GB free space is required to record")
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("FFmpeg is not installed on the computer")

        width, height = int(camera["width"]), int(camera["height"])
        scale_filter = None
        if resolution == "1080p" and width > 1920:
            scale_filter = "scale=1920:-2"
        tag = "video" if mode == "video" else "timelapse"
        camera_name = re.sub(r"[^A-Za-z0-9_-]+", "_", camera["name"]).strip("_") or "camera"
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        stem = f"{camera_name}_{tag}_{timestamp}_{uuid.uuid4().hex[:6]}"
        filename = f"{stem}.mp4"
        partial_path = self.directory / f".{stem}.partial.mp4"
        output_size = f"{width}x{height}"
        command = [shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostats", "-y",
                   "-f", "rawvideo", "-pixel_format", "bgr24", "-video_size", output_size,
                   "-framerate", str(fps), "-i", "pipe:0", "-an"]
        if scale_filter:
            command += ["-vf", scale_filter]
        command += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(partial_path)]

        with self.condition:
            if self.active:
                raise RuntimeError("A recording is already in progress")
            try:
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, bufsize=0)
            except OSError as e:
                raise RuntimeError(f"Could not start video encoder: {e}") from e
            rec = {"mode": mode, "fps": fps, "interval": interval if mode == "timelapse" else None,
                   "filename": filename, "partial_path": partial_path, "process": process,
                   "started": time.monotonic(), "frames": 0, "stop": threading.Event(),
                   "reason": "Stopped", "error": None,
                   "max_seconds": self.VIDEO_LIMIT if mode == "video" else int(duration_hours * 3600)}
            self.active = rec
            rec["thread"] = threading.Thread(target=self._write_frames, args=(rec,), daemon=True)
            rec["thread"].start()
            return self.status()

    def _write_frames(self, rec):
        process = rec["process"]
        period = 1.0 / rec["fps"] if rec["mode"] == "video" else float(rec["interval"])
        next_frame_at = rec["started"]
        last_space_check = 0.0
        try:
            while not rec["stop"].is_set():
                now = time.monotonic()
                elapsed = now - rec["started"]
                if elapsed >= rec["max_seconds"]:
                    rec["reason"] = "Capture duration reached"
                    break
                if now - last_space_check >= 10:
                    if shutil.disk_usage(self.directory).free < self.MIN_FREE_BYTES:
                        rec["reason"] = "Stopped to preserve 2 GB of free space"
                        break
                    last_space_check = now
                wait_for = max(0, next_frame_at - now)
                with self.condition:
                    if self.latest_frame is None:
                        self.condition.wait(timeout=min(wait_for or 0.5, 0.5))
                        continue
                    if wait_for > 0:
                        self.condition.wait(timeout=min(wait_for, 0.5))
                        continue
                    frame = self.latest_frame
                process.stdin.write(frame)
                rec["frames"] += 1
                now = time.monotonic()
                next_frame_at += period
                if next_frame_at < now:
                    next_frame_at = now + period
        except (BrokenPipeError, OSError, ValueError) as e:
            rec["error"] = f"Video encoder stopped: {e}"
        finally:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            try:
                code = process.wait(timeout=120)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    code = process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    code = process.wait()
            final_path = self.directory / rec["filename"]
            if code == 0 and rec["frames"] > 0 and rec["error"] is None:
                os.replace(rec["partial_path"], final_path)
            else:
                rec["error"] = rec["error"] or f"Video encoder exited with code {code}"
                rec["partial_path"].unlink(missing_ok=True)
            with self.condition:
                self.last_status = {"active": False, "mode": rec["mode"], "filename": rec["filename"] if rec["error"] is None else None,
                                    "frames": rec["frames"], "elapsed": int(time.monotonic() - rec["started"]),
                                    "message": rec["error"] or rec["reason"]}
                if self.active is rec:
                    self.active = None
                self.condition.notify_all()

    def stop(self, reason="Stopped"):
        with self.condition:
            rec = self.active
            if not rec:
                return self.status()
            rec["reason"] = reason
            rec["stop"].set()
            self.condition.notify_all()
        if threading.current_thread() is not rec["thread"]:
            rec["thread"].join(timeout=130)
        return self.status()

    def save_still(self, camera, raw, size, captured_at=None):
        if not raw or not size or len(raw) != int(size[0]) * int(size[1]) * 3:
            raise RuntimeError("Waiting for a complete camera frame")
        label = camera.get("display_name") or camera["name"]
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", label).strip("_") or "camera"
        try:
            captured = datetime.fromisoformat((captured_at or "").replace("Z", "+00:00")).astimezone(timezone.utc)
        except (TypeError, ValueError):
            captured = datetime.now(timezone.utc)
        stem = f"{slug}_{captured.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"
        filename = f"{stem}.jpg"
        final_path = self.directory / filename
        partial_path = self.directory / f".{stem}.partial.jpg"
        image = image_from_zwo(raw, size)
        try:
            image.save(partial_path, format="JPEG", quality=95, optimize=True)
            os.replace(partial_path, final_path)
        finally:
            partial_path.unlink(missing_ok=True)
        stat = final_path.stat()
        return {"name": filename, "size": stat.st_size, "modified": stat.st_mtime, "kind": "image"}

    def list_files(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        files = []
        for path in self.directory.iterdir():
            if path.is_file() and path.suffix.lower() in {".mp4", ".jpg"} and not path.name.startswith("."):
                stat = path.stat()
                files.append({"name": path.name, "size": stat.st_size, "modified": stat.st_mtime,
                              "kind": "image" if path.suffix.lower() == ".jpg" else "video"})
        return sorted(files, key=lambda item: item["modified"], reverse=True)

    def file_path(self, filename):
        if not filename or Path(filename).name != filename or Path(filename).suffix.lower() not in {".mp4", ".jpg"}:
            return None
        path = self.directory / filename
        if path.resolve().parent != self.directory.resolve() or not path.is_file():
            return None
        return path

    def delete_file(self, filename):
        path = self.file_path(filename)
        if path is None:
            raise FileNotFoundError("Recording not found")
        with self.condition:
            if self.active and self.active["filename"] == filename:
                raise RuntimeError("Stop the active recording before deleting it")
        path.unlink()
        return {"deleted": filename}


class SnapshotUploader:
    """Capture and upload one JPEG from every camera on a rolling interval."""

    def __init__(self, camera):
        self.camera = camera
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.lock = threading.Lock()
        self.state = {"configured": False, "enabled": False, "interval": SNAPSHOT_INTERVAL,
                      "last_attempt": None, "last_success": None, "uploaded": 0,
                      "message": "Waiting for first snapshot"}
        self.thread = None
        if SNAPSHOT_TOKEN:
            self.thread = threading.Thread(target=self.run, name="snapshot-uploader", daemon=True)
            self.thread.start()

    def upload_url(self):
        return snapshot_upload_url(self.camera.store)

    def is_configured(self):
        return bool(self.upload_url() and SNAPSHOT_TOKEN)

    def interval_seconds(self):
        return snapshot_interval_seconds(self.camera.store)

    def wake(self):
        self.wake_event.set()

    def status(self):
        with self.lock:
            status = dict(self.state)
        configured = self.is_configured()
        enabled = configured and self.camera.store.preference("snapshot_upload_enabled", "1") != "0"
        interval = self.interval_seconds()
        status["configured"] = configured
        status["enabled"] = enabled
        status["url"] = self.upload_url()
        status["interval"] = interval
        status["interval_minutes"] = interval // 60
        if not configured:
            status["message"] = "Snapshot upload is not configured"
        elif not enabled:
            status["message"] = "Snapshot uploads are paused"
        return status

    def update(self, **values):
        with self.lock:
            self.state.update(values)

    @staticmethod
    def camera_key(info):
        identity = info.get("identity", "")
        if identity.startswith("serial:"):
            return "serial-" + identity.split(":", 1)[1]
        return f"cameraid-{int(info['id'])}"

    def upload(self, info, jpeg, captured_at):
        key = self.camera_key(info)
        url = self.upload_url() + "/" + urllib.parse.quote(key, safe="")
        headers = {
            "Authorization": "Bearer " + SNAPSHOT_TOKEN,
            "Content-Type": "image/jpeg",
            "X-Captured-At": captured_at,
            "X-Camera-Name": urllib.parse.quote(info.get("alias") or info.get("name", "Camera"), safe=""),
            "X-Camera-Model": urllib.parse.quote(info.get("name", ""), safe=""),
        }
        request = urllib.request.Request(url, data=jpeg, headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=25) as response:
            if response.status not in (200, 201):
                raise RuntimeError(f"Snapshot receiver returned HTTP {response.status}")

    def run(self):
        next_attempt = time.monotonic() + 5
        while not self.stop_event.is_set():
            if self.wake_event.wait(max(0, next_attempt - time.monotonic())):
                self.wake_event.clear()
                if self.stop_event.is_set():
                    return
                next_attempt = time.monotonic() + 1
                continue
            if self.stop_event.is_set():
                return
            if not self.is_configured() or self.camera.store.preference("snapshot_upload_enabled", "1") == "0":
                next_attempt = time.monotonic() + self.interval_seconds()
                continue
            attempt_started = time.monotonic()
            attempted_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            self.update(last_attempt=attempted_at, message="Capturing snapshots")
            uploaded = 0
            errors = []
            try:
                captures = self.camera.capture_snapshots()
                for info, jpeg, captured_at in captures:
                    if self.stop_event.is_set() or self.camera.store.preference("snapshot_upload_enabled", "1") == "0":
                        break
                    try:
                        self.upload(info, jpeg, captured_at)
                        uploaded += 1
                    except (OSError, urllib.error.URLError, RuntimeError) as exc:
                        errors.append(f"{info.get('display_name') or info['name']}: {exc}")
            except Exception as exc:
                errors.append(str(exc))
            success_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            paused = self.camera.store.preference("snapshot_upload_enabled", "1") == "0"
            message = "Snapshot uploads are paused" if paused else "; ".join(errors[:3]) if errors else (f"Uploaded {uploaded} camera snapshot(s)" if uploaded else "No camera frames available")
            self.update(last_success=success_at if uploaded else self.state.get("last_success"),
                        uploaded=uploaded, message=message)
            next_attempt = attempt_started + self.interval_seconds()

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()
        if self.thread:
            self.thread.join(timeout=65)


class ZwoCamera:
    def __init__(self):
        self.lib = C.CDLL(str(SDK))
        self.lib.ASIGetNumOfConnectedCameras.restype = C.c_int
        self.lib.ASIGetCameraProperty.argtypes = [C.POINTER(CameraInfo), C.c_int]
        self.lib.ASIGetCameraProperty.restype = C.c_int
        self.lib.ASIGetSerialNumber.argtypes = [C.c_int, C.POINTER(CameraSerial)]
        self.lib.ASIGetSerialNumber.restype = C.c_int
        self.lib.ASIOpenCamera.argtypes = [C.c_int]
        self.lib.ASIInitCamera.argtypes = [C.c_int]
        self.lib.ASICloseCamera.argtypes = [C.c_int]
        self.lib.ASIGetNumOfControls.argtypes = [C.c_int, C.POINTER(C.c_int)]
        self.lib.ASIGetControlCaps.argtypes = [C.c_int, C.c_int, C.POINTER(ControlCaps)]
        self.lib.ASIGetControlValue.argtypes = [C.c_int, C.c_int, C.POINTER(C.c_long), C.POINTER(C.c_int)]
        self.lib.ASISetControlValue.argtypes = [C.c_int, C.c_int, C.c_long, C.c_int]
        self.lib.ASISetROIFormat.argtypes = [C.c_int, C.c_int, C.c_int, C.c_int, C.c_int]
        self.lib.ASIStartVideoCapture.argtypes = [C.c_int]
        self.lib.ASIStopVideoCapture.argtypes = [C.c_int]
        self.lib.ASIGetVideoData.argtypes = [C.c_int, C.POINTER(C.c_ubyte), C.c_long, C.c_int]
        self.lib.ASIStartExposure.argtypes = [C.c_int, C.c_int]
        self.lib.ASIGetExpStatus.argtypes = [C.c_int, C.POINTER(C.c_int)]
        self.lib.ASIGetDataAfterExp.argtypes = [C.c_int, C.POINTER(C.c_ubyte), C.c_long]
        self.lib.ASIStopExposure.argtypes = [C.c_int]
        self.store = StateStore(STATE_DB)
        self.recorder = RecordingManager(RECORDING_DIR)
        self.lock = threading.RLock()
        self.snapshot_condition = threading.Condition(self.lock)
        self.snapshot_busy = set()
        self.frame_lock = threading.Condition()
        self.frame = None
        self.raw_frame = None
        self.frame_size = None
        self.frame_camera = None
        self.frame_seq = 0
        self.frame_updated = 0
        self.frame_captured_at = None
        self.running = True
        self.selected = None
        self.cam_id = None
        self.controls = {}
        self.state = "Waiting for camera"
        self.identity_cache = {}
        self.camera_signature = None
        self.thread = threading.Thread(target=self.capture_loop, daemon=True)
        self.thread.start()
        self.restore_selection()
        self.snapshot_uploader = SnapshotUploader(self)

    def restore_selection(self):
        """Reopen the previously selected SDK camera when it is attached."""
        preferred_id = self.store.selected_camera_id()
        if preferred_id is None:
            return
        if any(info["id"] == preferred_id for info in self.cameras()):
            try:
                self.select(preferred_id)
            except Exception as e:
                self.state = f"Previous camera unavailable: {e}"

    def cameras(self):
        with self.lock:
            found = []
            n = self.lib.ASIGetNumOfConnectedCameras()
            for i in range(max(0, n)):
                info = CameraInfo()
                if self.lib.ASIGetCameraProperty(C.byref(info), i) == 0:
                    found.append({"id": info.CameraID, "name": info.Name.decode(errors="replace"),
                                  "width": info.MaxWidth, "height": info.MaxHeight,
                                  "usb3": bool(info.IsUSB3Camera)})
            signature = tuple((c["id"], c["name"], c["width"], c["height"]) for c in found)
            # CameraID is an SDK handle, not a persistent identity. Read each
            # serial when the attached-camera set changes, then reuse it during
            # status polling instead of repeatedly opening cameras.
            if signature != self.camera_signature:
                self.camera_signature = signature
                current_ids = {c["id"] for c in found}
                self.identity_cache = {k: v for k, v in self.identity_cache.items() if k in current_ids}
                for c in found:
                    self._identify_camera(c)
            for c in found:
                identity = self.identity_cache.get(c["id"], f"cameraid:{c['id']}")
                c["identity"] = identity
                c["alias"] = self.store.camera_alias(identity)
                c["display_name"] = c["alias"] or c["name"]
            return found

    def _identify_camera(self, info):
        cam_id = info["id"]
        if cam_id in self.snapshot_busy:
            self.identity_cache.setdefault(cam_id, f"cameraid:{cam_id}")
            return
        opened_here = self.cam_id != cam_id
        try:
            if opened_here and self.lib.ASIOpenCamera(cam_id) != 0:
                return
            serial = CameraSerial()
            if self.lib.ASIGetSerialNumber(cam_id, C.byref(serial)) == 0:
                value = bytes(serial.sn).hex()
                if value.strip("0"):
                    self.identity_cache[cam_id] = f"serial:{value}"
        except Exception:
            pass
        finally:
            if opened_here:
                try:
                    self.lib.ASICloseCamera(cam_id)
                except Exception:
                    pass
        self.identity_cache.setdefault(cam_id, f"cameraid:{cam_id}")

    def set_camera_alias(self, cam_id, alias):
        alias = " ".join(str(alias).strip().split())
        if len(alias) > 48:
            raise ValueError("Camera name must be 48 characters or fewer")
        with self.lock:
            info = next((c for c in self.cameras() if c["id"] == int(cam_id)), None)
            if not info:
                raise RuntimeError("That camera is no longer connected")
            self.store.save_camera_alias(info["identity"], alias)
            if self.selected and self.cam_id == info["id"]:
                self.selected["alias"] = alias
                self.selected["display_name"] = alias or self.selected["name"]
            return {"id": info["id"], "identity": info["identity"], "alias": alias,
                    "display_name": alias or info["name"]}

    def select(self, cam_id):
        self.recorder.stop("Stopped because the selected camera changed")
        with self.lock:
            while int(cam_id) in self.snapshot_busy:
                self.snapshot_condition.wait(timeout=1)
            if self.cam_id is not None:
                self.save_active_snapshot_profile()
                self.lib.ASIStopVideoCapture(self.cam_id)
                self.lib.ASICloseCamera(self.cam_id)
                self.cam_id = None
            try:
                code = self.lib.ASIOpenCamera(int(cam_id))
                if code: raise RuntimeError(f"Open camera failed (SDK {code})")
                code = self.lib.ASIInitCamera(int(cam_id))
                if code: raise RuntimeError(f"Initialize camera failed (SDK {code})")
                info = next(c for c in self.cameras() if c["id"] == int(cam_id))
                # Full-frame RGB24 is easy to preview. Later we can add ROI and
                # lower bandwidth formats after measuring real use.
                code = self.lib.ASISetROIFormat(int(cam_id), info["width"], info["height"], 1,  RGB24)
                if code: raise RuntimeError(f"Set preview format failed (SDK {code})")
                self.cam_id = int(cam_id)
                self.selected = info
                self.controls = self.read_controls()
                saved = self.store.snapshot_camera_settings(info["identity"])
                if saved is None:
                    # Import profiles created before settings were keyed by the
                    # camera's stable serial identity.
                    saved = self.store.camera_settings(self.cam_id)
                if saved:
                    for name, control_type in (("gain", 0), ("exposure", 1)):
                        previous = saved.get(name)
                        caps = self.controls.get(name)
                        if previous is None or caps is None or not caps["writable"]:
                            continue
                        value = max(caps["min"], min(caps["max"], int(previous["value"])))
                        auto = bool(previous["auto"] and caps["auto_supported"])
                        self.lib.ASISetControlValue(self.cam_id, control_type, value, int(auto))
                code = self.lib.ASIStartVideoCapture(self.cam_id)
                if code: raise RuntimeError(f"Start video failed (SDK {code})")
                self.store.save_selection(self.cam_id)
                for name, control_type in (("gain", 0), ("exposure", 1)):
                    value, auto = C.c_long(), C.c_int()
                    if self.lib.ASIGetControlValue(self.cam_id, control_type, C.byref(value), C.byref(auto)) == 0:
                        self.store.save_control(self.cam_id, info["name"], name, value.value, bool(auto.value))
                self.state = "Streaming"
                return self.status()
            except Exception as e:
                self.state = str(e)
                raise

    def read_controls(self):
        count = C.c_int()
        if self.lib.ASIGetNumOfControls(self.cam_id, C.byref(count)) != 0:
            return {}
        caps_by_type = {}
        for idx in range(count.value):
            caps = ControlCaps()
            if self.lib.ASIGetControlCaps(self.cam_id, idx, C.byref(caps)) == 0:
                caps_by_type[caps.ControlType] = {"min": caps.MinValue, "max": caps.MaxValue,
                    "auto_supported": bool(caps.IsAutoSupported), "writable": bool(caps.IsWritable)}
        return {"gain": caps_by_type.get(0), "exposure": caps_by_type.get(1)}

    def set_control(self, name, value, auto):
        typ = {"gain": 0, "exposure": 1}[name]
        with self.lock:
            if self.cam_id is None: raise RuntimeError("No active camera")
            caps = self.controls.get(name)
            if not caps: raise RuntimeError(f"{name.title()} is not supported")
            if auto and not caps["auto_supported"]: raise RuntimeError(f"Auto {name} is not supported")
            if not caps["writable"]: raise RuntimeError(f"{name.title()} is read-only")
            code = self.lib.ASISetControlValue(self.cam_id, typ, int(value), int(bool(auto)))
            if code: raise RuntimeError(f"Set {name} failed (SDK {code})")
            self.store.save_control(self.cam_id, self.selected["name"], name, value, auto)
            self.store.save_snapshot_control(self.selected["identity"], self.selected["name"], name, value, auto)
            return self.status()

    def save_active_snapshot_profile(self):
        """Persist the camera's effective control values under its serial identity."""
        if self.cam_id is None or self.selected is None:
            return
        for name, control_type in (("gain", 0), ("exposure", 1)):
            value, auto = C.c_long(), C.c_int()
            with self.lock:
                code = self.lib.ASIGetControlValue(self.cam_id, control_type, C.byref(value), C.byref(auto))
            if code == 0:
                self.store.save_snapshot_control(self.selected["identity"], self.selected["name"],
                                                 name, value.value, bool(auto.value))

    def set_view(self, camera_id, zoom, rotation):
        zoom = float(zoom)
        rotation = int(rotation)
        if not 1.0 <= zoom <= 5.0:
            raise ValueError("Zoom must be between 1× and 5×")
        if not -180 <= rotation <= 180:
            raise ValueError("Rotation must be between −180° and 180°")
        with self.lock:
            if self.cam_id is None or self.selected is None:
                raise RuntimeError("No active camera")
            if int(camera_id) != self.cam_id:
                raise RuntimeError("Camera selection changed; try again")
            self.store.save_view(self.cam_id, self.selected["name"], zoom, rotation)
            return {"zoom": zoom, "rotation": rotation}

    def set_snapshot_upload(self, enabled):
        enabled = bool(enabled)
        if enabled and not self.snapshot_uploader.is_configured():
            raise RuntimeError("Snapshot upload is not configured on this computer")
        self.store.set_preference("snapshot_upload_enabled", "1" if enabled else "0")
        self.snapshot_uploader.wake()
        return self.snapshot_uploader.status()

    def set_snapshot_settings(self, url, interval_minutes):
        url = validate_snapshot_upload_url(url)
        try:
            interval_minutes = int(interval_minutes)
        except (TypeError, ValueError) as exc:
            raise ValueError("Choose an upload interval in minutes") from exc
        if interval_minutes not in SNAPSHOT_INTERVAL_OPTIONS:
            raise ValueError("Choose 1, 2, 5, 10, 15, 30, or 60 minutes")
        self.store.set_preference("snapshot_upload_url", url)
        self.store.set_preference("snapshot_upload_interval_minutes", interval_minutes)
        self.snapshot_uploader.wake()
        return self.snapshot_uploader.status()

    def start_recording(self, mode, fps, interval, resolution, duration_hours):
        with self.lock:
            if self.cam_id is None or self.selected is None:
                raise RuntimeError("Connect a camera before recording")
            return self.recorder.start(mode, self.selected, fps, interval, resolution, duration_hours)

    def stop_recording(self):
        return self.recorder.stop()

    def status(self):
        with self.lock:
            values = {}
            if self.cam_id is not None:
                for name, typ in (("gain", 0), ("exposure", 1)):
                    v, a = C.c_long(), C.c_int()
                    if self.lib.ASIGetControlValue(self.cam_id, typ, C.byref(v), C.byref(a)) == 0:
                        values[name] = {"value": v.value, "auto": bool(a.value), **(self.controls.get(name) or {})}
            state, selected = self.state, self.selected
            available = self.cameras()
            saved = self.store.camera_settings(self.cam_id) if self.cam_id is not None else None
            view = {"zoom": saved["zoom"], "rotation": saved["rotation"]} if saved else {"zoom": 1.0, "rotation": 0}
            with self.frame_lock:
                captured_at = self.frame_captured_at
            return {"state": state, "camera": selected, "cameras": available,
                    "controls": values, "view": view, "recording": self.recorder.status(),
                    "frame_seq": self.frame_seq,
                    "frame_captured_at": captured_at,
                    "snapshots": self.snapshot_uploader.status() if hasattr(self, "snapshot_uploader") else
                                 {"configured": bool(SNAPSHOT_API and SNAPSHOT_TOKEN),
                                  "enabled": bool(SNAPSHOT_API and SNAPSHOT_TOKEN), "url": SNAPSHOT_API,
                                  "interval": SNAPSHOT_INTERVAL,
                                  "interval_minutes": SNAPSHOT_INTERVAL // 60,
                                  "last_attempt": None, "last_success": None, "uploaded": 0,
                                  "message": "Starting"}}

    def recover_camera(self, cam_id, info):
        """Reopen after a stale SDK handle, without racing other SDK calls."""
        self.recorder.stop("Recording stopped because the camera disconnected")
        with self.lock:
            if self.cam_id != cam_id or self.selected != info:
                return
            self.state = "Camera handle closed; reconnecting"
            self.lib.ASICloseCamera(cam_id)
            code = self.lib.ASIOpenCamera(cam_id)
            if code == 0:
                code = self.lib.ASIInitCamera(cam_id)
            if code == 0:
                code = self.lib.ASISetROIFormat(cam_id, info["width"], info["height"], 1, RGB24)
            if code == 0:
                self.controls = self.read_controls()
                code = self.lib.ASIStartVideoCapture(cam_id)
            if code:
                self.lib.ASICloseCamera(cam_id)
                self.cam_id = None
                self.selected = None
                self.state = f"Camera reconnect failed (SDK {code}); select the camera to retry"
            else:
                self.state = "Streaming"

    def shutdown(self):
        """Stop SDK capture explicitly so a service restart releases USB cleanly."""
        if hasattr(self, "snapshot_uploader"):
            self.snapshot_uploader.stop()
        self.recorder.stop("Recording stopped because the service restarted")
        self.running = False
        self.thread.join(timeout=6)
        with self.lock:
            if self.cam_id is not None:
                self.save_active_snapshot_profile()
                self.lib.ASIStopVideoCapture(self.cam_id)
                self.lib.ASICloseCamera(self.cam_id)
                self.cam_id = None
                self.selected = None

    def save_still(self):
        """Save the latest full-resolution camera frame into the captures folder."""
        with self.frame_lock:
            raw, size, info, captured_at = self.raw_frame, self.frame_size, self.frame_camera, self.frame_captured_at
        if raw is None or size is None or info is None:
            raise RuntimeError("Waiting for the first camera frame")
        return self.recorder.save_still(info, raw, size, captured_at)

    def _capture_other_camera(self, info):
        """Capture a fresh frame using this camera's saved snapshot profile."""
        cam_id = int(info["id"])
        opened = False
        exposure_started = False
        video_started = False
        restore = []
        with self.snapshot_condition:
            if self.cam_id == cam_id:
                raise RuntimeError("Camera became the preview camera")
            self.snapshot_busy.add(cam_id)
        try:
            with self.lock:
                code = self.lib.ASIOpenCamera(cam_id)
            if code:
                raise RuntimeError(f"{info['name']}: open failed (SDK {code})")
            opened = True
            with self.lock:
                code = self.lib.ASIInitCamera(cam_id)
            if code:
                raise RuntimeError(f"{info['name']}: initialize failed (SDK {code})")
            with self.lock:
                code = self.lib.ASISetROIFormat(cam_id, int(info["width"]), int(info["height"]), 1, RGB24)
            if code:
                raise RuntimeError(f"{info['name']}: set image format failed (SDK {code})")

            saved = self.store.snapshot_camera_settings(info["identity"])
            if saved is None:
                # Migrate a camera's previous numeric-ID settings when possible.
                saved = self.store.camera_settings(cam_id)
            count = C.c_int()
            with self.lock:
                code = self.lib.ASIGetNumOfControls(cam_id, C.byref(count))
            if code != 0:
                raise RuntimeError(f"{info['name']}: could not read camera controls")
            caps_by_type = {}
            for index in range(count.value):
                caps = ControlCaps()
                with self.lock:
                    code = self.lib.ASIGetControlCaps(cam_id, index, C.byref(caps))
                if code == 0:
                    caps_by_type[caps.ControlType] = caps

            desired_auto = {}
            for name, control_type in (("gain", 0), ("exposure", 1)):
                caps = caps_by_type.get(control_type)
                if not caps or not caps.IsWritable:
                    continue
                old_value, old_auto = C.c_long(), C.c_int()
                with self.lock:
                    get_code = self.lib.ASIGetControlValue(cam_id, control_type, C.byref(old_value), C.byref(old_auto))
                if get_code == 0:
                    restore.append((control_type, old_value.value, old_auto.value))
                previous = (saved or {}).get(name)
                if previous:
                    value = int(previous["value"])
                    auto = bool(previous["auto"] and caps.IsAutoSupported)
                elif name == "gain":
                    # A new camera starts with plenty of sensitivity; auto
                    # exposure can shorten the exposure in bright conditions.
                    value = int(caps.MaxValue)
                    auto = False
                else:
                    value = int(caps.DefaultValue)
                    auto = bool(caps.IsAutoSupported)
                value = min(max(value, int(caps.MinValue)), int(caps.MaxValue))
                desired_auto[name] = auto
                with self.lock:
                    code = self.lib.ASISetControlValue(cam_id, control_type, value, int(auto))
                if code:
                    raise RuntimeError(f"{info['name']}: set {name} failed (SDK {code})")

            if any(desired_auto.values()):
                # ZWO auto gain/exposure only operates while video frames are
                # being read. Let it settle, then use the latest video frame.
                with self.lock:
                    code = self.lib.ASIStartVideoCapture(cam_id)
                if code:
                    raise RuntimeError(f"{info['name']}: start snapshot video failed (SDK {code})")
                video_started = True
                size = int(info["width"]) * int(info["height"]) * 3
                buf = (C.c_ubyte * size)()
                start = time.monotonic()
                deadline = start + 40
                latest = None
                frame_count = 0
                stable_count = 0
                previous_values = None
                while time.monotonic() < deadline:
                    timeout_ms = min(5000, max(100, int((deadline - time.monotonic()) * 1000)))
                    with self.lock:
                        code = self.lib.ASIGetVideoData(cam_id, buf, size, timeout_ms)
                    if code == 11:  # ASI_ERROR_TIMEOUT: wait for the next frame.
                        continue
                    if code:
                        raise RuntimeError(f"{info['name']}: snapshot video frame failed (SDK {code})")
                    latest = bytes(buf)
                    frame_count += 1
                    current_values = []
                    for control_type in (0, 1):
                        value, auto = C.c_long(), C.c_int()
                        with self.lock:
                            read_code = self.lib.ASIGetControlValue(cam_id, control_type,
                                                                   C.byref(value), C.byref(auto))
                        if read_code == 0:
                            current_values.append((value.value, auto.value))
                    current_values = tuple(current_values)
                    stable_count = stable_count + 1 if current_values == previous_values else 0
                    previous_values = current_values
                    if frame_count >= 4 and stable_count >= 2 and time.monotonic() - start >= 3:
                        break
                if latest is None:
                    raise RuntimeError(f"{info['name']}: no snapshot video frame received")
                raw = latest
            else:
                saved_exposure = (saved or {}).get("exposure") or {}
                exposure_value = int(saved_exposure.get("value", 100_000))
                exposure_value = min(max(exposure_value, 1), 30_000_000)
                with self.lock:
                    code = self.lib.ASIStartExposure(cam_id, 0)
                if code:
                    raise RuntimeError(f"{info['name']}: start still exposure failed (SDK {code})")
                exposure_started = True
                deadline = time.monotonic() + min(40, exposure_value / 1_000_000 + 8)
                status = C.c_int()
                while time.monotonic() < deadline:
                    with self.lock:
                        code = self.lib.ASIGetExpStatus(cam_id, C.byref(status))
                    if code:
                        raise RuntimeError(f"{info['name']}: exposure status failed (SDK {code})")
                    if status.value == 2:  # ASI_EXP_SUCCESS
                        break
                    if status.value == 3:  # ASI_EXP_FAILED
                        raise RuntimeError(f"{info['name']}: still exposure failed")
                    time.sleep(0.1)
                else:
                    raise RuntimeError(f"{info['name']}: still exposure timed out")

                size = int(info["width"]) * int(info["height"]) * 3
                buf = (C.c_ubyte * size)()
                with self.lock:
                    code = self.lib.ASIGetDataAfterExp(cam_id, buf, size)
                if code:
                    raise RuntimeError(f"{info['name']}: read still image failed (SDK {code})")
                raw = bytes(buf)

            # Persist the effective values, including values chosen by auto,
            # so this camera resumes from its own most recent settings.
            for name, control_type in (("gain", 0), ("exposure", 1)):
                value, auto = C.c_long(), C.c_int()
                with self.lock:
                    code = self.lib.ASIGetControlValue(cam_id, control_type, C.byref(value), C.byref(auto))
                if code == 0:
                    self.store.save_snapshot_control(info["identity"], info["name"],
                                                     name, value.value, bool(auto.value))
            return raw
        finally:
            if exposure_started:
                with self.lock:
                    self.lib.ASIStopExposure(cam_id)
            if opened:
                with self.lock:
                    if video_started:
                        self.lib.ASIStopVideoCapture(cam_id)
                    for control_type, value, auto in restore:
                        self.lib.ASISetControlValue(cam_id, control_type, value, auto)
                    self.lib.ASICloseCamera(cam_id)
            with self.snapshot_condition:
                self.snapshot_busy.discard(cam_id)
                self.snapshot_condition.notify_all()

    def capture_snapshots(self):
        """Return one compressed image for each attached camera."""
        captured = []
        devices = self.cameras()
        for info in devices:
            cam_id = int(info["id"])
            with self.lock:
                selected = self.cam_id == cam_id
            if selected:
                with self.frame_lock:
                    raw = self.raw_frame
                    size = self.frame_size
                    frame_info = self.frame_camera
                    updated = self.frame_updated
                    captured_at = self.frame_captured_at
                interval = self.snapshot_uploader.interval_seconds() if hasattr(self, "snapshot_uploader") else SNAPSHOT_INTERVAL
                if not raw or not size or not frame_info or int(frame_info["id"]) != cam_id or time.monotonic() - updated > interval * 2:
                    continue
            else:
                try:
                    raw = self._capture_other_camera(info)
                except Exception as exc:
                    self.snapshot_uploader.update(message=f"{info['name']}: {exc}")
                    continue
                size = (int(info["width"]), int(info["height"]))
                captured_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            image = image_from_zwo(raw, size)
            image.thumbnail((1600, 1200))
            jpeg = io.BytesIO()
            image.save(jpeg, format="JPEG", quality=84, optimize=True)
            captured.append((info, jpeg.getvalue(), captured_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")))
        return captured

    def capture_loop(self):
        while self.running:
            with self.lock:
                cam_id, info = self.cam_id, self.selected
            if cam_id is None or not info:
                time.sleep(1)
                continue
            size = info["width"] * info["height"] * 3
            buf = (C.c_ubyte * size)()
            # A generous wait lets long manual exposures finish without a busy loop.
            with self.lock:
                if self.cam_id != cam_id:
                    continue
                rc = self.lib.ASIGetVideoData(cam_id, buf, size, 5000)
            if rc != 0:
                if rc == 4:
                    self.recover_camera(cam_id, info)
                    time.sleep(1)
                elif rc != 11:
                    self.state = f"Camera frame error (SDK {rc})"
                continue
            try:
                raw = bytes(buf)
                image = image_from_zwo(raw, (info["width"], info["height"]))
                image.thumbnail((1600, 1000))
                stream = io.BytesIO()
                image.save(stream, format="JPEG", quality=82)
                with self.frame_lock:
                    self.raw_frame = raw
                    self.frame_size = (info["width"], info["height"])
                    self.frame_camera = dict(info)
                    self.frame = stream.getvalue()
                    self.frame_seq += 1
                    self.frame_updated = time.monotonic()
                    self.frame_captured_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    self.frame_lock.notify_all()
                self.recorder.push(raw)
                self.state = "Streaming"
            except Exception as e:
                self.state = f"Preview conversion error: {e}"


RGB24 = 1
camera = ZwoCamera()

PAGE = r'''<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Pier Camera</title>
<style>
:root{color-scheme:dark;--panel:#1b232c;--panel-deep:#11171d;--accent:#2563eb;--accent-hover:#1d4ed8;--text:#e9eef4;--muted:#aab6c3}
*{box-sizing:border-box}[hidden]{display:none!important}body{font:16px system-ui;max-width:1100px;margin:24px auto;padding:0 16px;background:#101419;color:var(--text)}
h1{font-size:1.6rem}h2{font-size:1.2rem}section{background:var(--panel);border-radius:12px;padding:16px;margin:14px 0}
label{display:inline-block}input,select,button{font:inherit;padding:8px 10px;border-radius:7px}input,select{background:#0f1720;color:var(--text);border:1px solid #465363}button{cursor:pointer;background:var(--accent);color:#fff;border:1px solid var(--accent);font-weight:600;transition:background-color .12s ease,border-color .12s ease}button:hover:not(:disabled){background:var(--accent-hover);border-color:var(--accent-hover)}button:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid #93c5fd;outline-offset:2px}button:disabled{opacity:.55;cursor:not-allowed}
.preview-viewport{position:relative;width:100%;height:75vh;min-height:240px;max-height:700px;overflow:hidden;display:flex;align-items:center;justify-content:center;background:#080a0c;border-radius:8px}
img{object-fit:fill;transform-origin:center center;will-change:transform;user-select:none;-webkit-user-drag:none}.preview-viewport.can-pan{touch-action:none;cursor:grab}.preview-viewport.is-dragging{cursor:grabbing}
.capture-timestamp{position:absolute;z-index:2;top:12px;left:12px;color:#fff;font-size:14px;font-weight:700;line-height:1.35;-webkit-text-stroke:1px #000;text-shadow:-1px -1px 0 #000,1px -1px 0 #000,-1px 1px 0 #000,1px 1px 0 #000;pointer-events:none}
.site-header{display:flex;align-items:center;justify-content:space-between;gap:16px}.site-header h1{margin:0}.header-actions{display:flex;align-items:center;gap:8px}.help-button{width:40px;height:40px;padding:0;border-radius:50%;font-size:23px;line-height:1}.about-dialog{width:min(90vw,34rem);padding:24px;border:1px solid #465363;border-radius:12px;background:var(--panel);color:var(--text);box-shadow:0 20px 60px #0009}.about-dialog h2{margin-top:0}.about-dialog p{line-height:1.5}.about-actions{display:flex;justify-content:flex-end;margin-top:20px}
.row{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.muted{color:var(--muted)}
.camera-name-row{margin-top:12px}
.recording-list{display:grid;gap:10px;margin-top:12px}.recording-item{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px;background:var(--panel-deep);border-radius:8px}
.recording-info{display:grid;gap:4px;min-width:0}.recording-name{overflow-wrap:anywhere}.recording-actions{display:flex;gap:8px;flex-shrink:0;align-items:center}.file-menu{position:relative}.file-menu>summary{display:grid;place-items:center;width:40px;height:38px;list-style:none;cursor:pointer;border:1px solid var(--accent);border-radius:7px;background:var(--accent);color:#fff;font-size:24px;font-weight:700;line-height:1}.file-menu>summary::-webkit-details-marker{display:none}.file-menu-panel{position:absolute;z-index:5;right:0;top:calc(100% + 4px);min-width:140px;display:grid;gap:3px;padding:5px;border:1px solid #465363;border-radius:8px;background:var(--panel);box-shadow:0 8px 24px #0009}.file-menu-panel button{width:100%;text-align:left;background:transparent;border:0;color:var(--text);font-weight:500}.file-menu-panel button:hover:not(:disabled){background:#334155;border-color:#334155}
.setting-row{display:grid;grid-template-columns:6rem minmax(140px,1fr) 5.5rem 5rem;align-items:center;column-gap:12px;margin:14px 0}
.setting-label{margin:0;text-align:right}.setting-row input[type=range]{width:100%;margin:0;padding:0;accent-color:#60a5fa}
.setting-value{margin:0;text-align:right;font-variant-numeric:tabular-nums}.auto-control{display:flex;align-items:center;justify-content:flex-start;gap:6px;margin:0;white-space:nowrap}.auto-control input{margin:0;accent-color:var(--accent)}
.snapshot-control{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:14px}.snapshot-actions{display:inline-flex;align-items:center;gap:8px}.snapshot-toggle{display:inline-flex;align-items:center;gap:8px;font-weight:600}.snapshot-toggle input{accent-color:var(--accent)}.icon-button{width:40px;height:38px;display:grid;place-items:center;padding:7px}.icon-button svg{width:20px;height:20px}
.record-fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:14px;margin:12px 0}.record-field{display:grid;align-content:start;gap:6px}.record-field>label{font-weight:600}.record-field select,.record-field input{width:100%}.record-actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.snapshot-settings-dialog{width:min(90vw,34rem);padding:24px;border:1px solid #465363;border-radius:12px;background:var(--panel);color:var(--text);box-shadow:0 20px 60px #0009}.snapshot-settings-dialog h2{margin-top:0}.snapshot-settings-dialog input,.snapshot-settings-dialog select{width:100%;margin-top:6px}.dialog-field{display:grid;gap:4px;margin:14px 0;font-weight:600}.dialog-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:20px}dialog::backdrop{background:#000b}
.help-dialog{width:min(92vw,780px);max-height:88vh;overflow:auto;padding:24px;border:1px solid #465363;border-radius:12px;background:var(--panel);color:var(--text);box-shadow:0 20px 60px #0009}.help-dialog h2{margin:0}.help-dialog h3{font-size:1.05rem;margin:0 0 8px}.help-dialog p,.help-dialog li{line-height:1.5}.help-header{display:flex;align-items:center;justify-content:space-between;gap:16px;position:sticky;top:-24px;background:var(--panel);padding:0 0 12px;z-index:2}.help-section{padding:14px 0;border-top:1px solid #3a4653}.help-section:first-of-type{border-top:0}.help-dialog code{display:inline-block;max-width:100%;padding:3px 6px;border-radius:4px;background:#0f1720;color:#dbeafe;overflow-wrap:anywhere}.help-dialog dl{display:grid;grid-template-columns:minmax(130px,180px) 1fr;gap:8px 14px;margin:12px 0}.help-dialog dt{font-weight:700}.help-dialog dd{margin:0;overflow-wrap:anywhere}.help-attribution{font-size:.85rem;margin-top:12px}.about-dialog a,.help-dialog a{color:#bfdbfe;text-decoration:underline;text-underline-offset:2px}.about-dialog a:hover,.help-dialog a:hover{color:#fff}
@media(max-width:600px){.setting-row{grid-template-columns:4.5rem minmax(70px,1fr) 4.5rem 3.8rem;column-gap:6px}.recording-item{align-items:flex-start;flex-direction:column}.recording-actions{align-self:flex-end}}
</style></head><body>
<header class="site-header"><h1>Pier Camera</h1><div class="header-actions"><button id="helpButton" class="help-button" type="button" aria-label="Help" title="Help">?</button><button id="aboutButton" type="button">About</button></div></header><p id="status" class="muted">Connecting…</p><section>
<div class="row"><label>Camera <select id="camera"></select></label><button id="connect" type="button" hidden>Reconnect</button></div>
<div class="row camera-name-row"><label>Camera name <input id="cameraName" maxlength="48" placeholder="Optional name"></label><button id="saveCameraName">Save name</button></div>
<div class="setting-row"><label class="setting-label" for="gain">Gain</label><input id="gain" type="range"><output id="gainVal" class="setting-value"></output><label class="auto-control"><input id="gainAuto" type="checkbox">Auto</label></div>
<div class="setting-row"><label class="setting-label" for="exposure">Exposure</label><input id="exposure" type="range"><output id="exposureVal" class="setting-value"></output><label class="auto-control"><input id="expAuto" type="checkbox">Auto</label></div>
<div class="setting-row"><label class="setting-label" for="zoom">Zoom</label><input id="zoom" type="range" min="1" max="5" step="0.1"><output id="zoomVal" class="setting-value">1.0×</output><span aria-hidden="true"></span></div>
<div class="setting-row"><label class="setting-label" for="rotation">Rotate</label><input id="rotation" type="range" min="-180" max="180" step="1"><output id="rotationVal" class="setting-value">0°</output><span aria-hidden="true"></span></div>
<div class="row"><button id="resetView">Reset view</button></div>
<div class="snapshot-control"><div class="snapshot-actions"><label class="snapshot-toggle"><input id="serverUpload" type="checkbox">Upload snapshots to server</label><button id="snapshotSettingsButton" class="icon-button" type="button" aria-label="Snapshot upload settings" title="Snapshot upload settings"><svg aria-hidden="true" viewBox="-16 -16 576 512" fill="currentColor"><path d="M195.1 9.5C198.1-5.3 211.2-16 226.4-16l59.8 0c15.2 0 28.3 10.7 31.3 25.5L332 79.5c14.1 6 27.3 13.7 39.3 22.8l67.8-22.5c14.4-4.8 30.2 1.2 37.8 14.4l29.9 51.8c7.6 13.2 4.9 29.8-6.5 39.9L447 233.3c.9 7.4 1.3 15 1.3 22.7s-.5 15.3-1.3 22.7l53.4 47.5c11.4 10.1 14 26.8 6.5 39.9l-29.9 51.8c-7.6 13.1-23.4 19.2-37.8 14.4l-67.8-22.5c-12.1 9.1-25.3 16.7-39.3 22.8l-14.4 69.9c-3.1 14.9-16.2 25.5-31.3 25.5l-59.8 0c-15.2 0-28.3-10.7-31.3-25.5l-14.4-69.9c-14.1-6-27.2-13.7-39.3-22.8L73.5 432.3c-14.4 4.8-30.2-1.2-37.8-14.4L5.8 366.1c-7.6-13.2-4.9-29.8 6.5-39.9l53.4-47.5c-.9-7.4-1.3-15-1.3-22.7s.5-15.3 1.3-22.7L12.3 185.8c-11.4-10.1-14-26.8-6.5-39.9L35.7 94.1c7.6-13.2 23.4-19.2 37.8-14.4l67.8 22.5c12.1-9.1 25.3-16.7 39.3-22.8L195.1 9.5zM256.3 336a80 80 0 1 0-.6-160 80 80 0 1 0 .6 160z"></path></svg></button></div><span id="snapshotStatus" class="muted"></span></div>
 </section><section><div class="preview-viewport" id="previewViewport"><img id="preview" alt="Camera preview will appear here"><div id="captureTimestamp" class="capture-timestamp" hidden></div></div></section>
<section><h2>Capture</h2><div class="record-fields"><div class="record-field"><label for="recordMode">Mode</label><select id="recordMode"><option value="video">Video</option><option value="timelapse">Time-lapse</option><option value="capture">Capture</option></select></div><div class="record-field" id="videoFpsField"><label for="videoFps">Video frame rate</label><select id="videoFps"><option value="10">10 fps</option><option value="15" selected>15 fps</option><option value="30">30 fps</option></select></div><div class="record-field" id="intervalField" hidden><label for="recordInterval">Time between frames</label><select id="recordInterval"><option value="2">2 seconds</option><option value="5">5 seconds</option><option value="10" selected>10 seconds</option><option value="30">30 seconds</option><option value="60">1 minute</option></select></div><div class="record-field" id="timelapseFpsField" hidden><label for="timelapseFps">Playback fps</label><select id="timelapseFps"><option value="24" selected>24 fps</option><option value="30">30 fps</option></select></div><div class="record-field" id="durationField" hidden><label for="timelapseDuration">Capture for (hours)</label><input id="timelapseDuration" type="number" min="0.25" max="24" step="0.25" value="12"></div><div class="record-field" id="recordResolutionField"><label for="recordResolution">Size</label><select id="recordResolution"><option value="1080p" selected>1080p</option><option value="full">Full camera resolution</option></select></div></div><div class="record-actions"><button id="startRecording">Start video</button><button id="stopRecording" hidden>Stop</button><span id="message" class="muted"></span></div><p id="recordingEstimate" class="muted">Estimated file size: waiting for camera details…</p><p id="recordingStatus" class="muted">Ready to record</p></section>
<section><div class="row"><h2 style="margin:0">Saved captures</h2><button id="refreshRecordings" type="button" aria-label="Refresh saved captures" title="Refresh saved captures"><svg aria-hidden="true" width="20" height="20" viewBox="0 0 512 512" fill="currentColor"><path d="M65.9 228.5c13.3-93 93.4-164.5 190.1-164.5 53 0 101 21.5 135.8 56.2 .2 .2 .4 .4 .6 .6l7.6 7.2-47.9 0c-17.7 0-32 14.3-32 32s14.3 32 32 32l128 0c17.7 0 32-14.3 32-32l0-128c0-17.7-14.3-32-32-32s-32 14.3-32 32l0 53.4-11.3-10.7C390.5 28.6 326.5 0 256 0 127 0 20.3 95.4 2.6 219.5 .1 237 12.2 253.2 29.7 255.7s33.7-9.7 36.2-27.1zm443.5 64c2.5-17.5-9.7-33.7-27.1-36.2s-33.7 9.7-36.2 27.1c-13.3 93-93.4 164.5-190.1 164.5-53 0-101-21.5-135.8-56.2-.2-.2-.4-.4-.6-.6l-7.6-7.2 47.9 0c17.7 0 32-14.3 32-32s-14.3-32-32-32L32 320c-8.5 0-16.7 3.4-22.7 9.5S-.1 343.7 0 352.3l1 127c.1 17.7 14.6 31.9 32.3 31.7S65.2 496.4 65 478.7l-.4-51.5 10.7 10.1c46.3 46.1 110.2 74.7 180.7 74.7 129 0 235.7-95.4 253.4-219.5z"></path></svg></button></div><div id="recordingList" class="recording-list"><span class="muted">Loading…</span></div></section>
<dialog id="aboutDialog" aria-labelledby="aboutTitle"><div class="about-dialog"><h2 id="aboutTitle">Pier Camera</h2><p>Live viewing, camera controls, recording, and optional snapshot uploads for ZWO ASI cameras.</p><p>Copyright 2026 by Craig Rairdin.</p><p>Licensed under the <a href="https://opensource.org/license/mit/" target="_blank" rel="noopener">MIT License</a>.</p><p>Prepared for use at <a href="https://astropeak.space" target="_blank" rel="noopener">AstroPeak Observatories</a>.</p><div class="about-actions"><button id="closeAbout" type="button">Close</button></div></div></dialog>
<dialog id="snapshotSettingsDialog" class="snapshot-settings-dialog" aria-labelledby="snapshotSettingsTitle"><h2 id="snapshotSettingsTitle">Snapshot upload settings</h2><label class="dialog-field" for="snapshotUrl">Server URL<input id="snapshotUrl" type="url" spellcheck="false" placeholder="https://example.com/v1/snapshots"></label><p class="muted">Enter the base URL that accepts snapshot uploads. The camera ID is added automatically. Leave blank to use the app’s configured default.</p><label class="dialog-field" for="snapshotFrequency">Upload every<select id="snapshotFrequency"><option value="1">1 minute</option><option value="2">2 minutes</option><option value="5">5 minutes</option><option value="10">10 minutes</option><option value="15">15 minutes</option><option value="30">30 minutes</option><option value="60">60 minutes</option></select></label><p id="snapshotSettingsMessage" class="muted" aria-live="polite"></p><div class="dialog-actions"><button id="cancelSnapshotSettings" type="button">Cancel</button><button id="saveSnapshotSettings" type="button">Save settings</button></div></dialog>
<dialog id="helpDialog" class="help-dialog" aria-labelledby="helpTitle"><div class="help-header"><h2 id="helpTitle">Help</h2><button id="closeHelp" type="button">Close</button></div><section class="help-section"><h3>Camera and preview</h3><p>Selecting a camera connects to it automatically. When one camera is attached, <b>Reconnect</b> reinitializes it if the preview stops responding. The camera list refreshes automatically. Reloading the page reconnects the browser preview.</p><p>Gain and exposure sliders set manual values. Selecting <b>Auto</b> lets the camera choose that setting and disables its slider. Exposure uses a logarithmic scale to cover the camera’s supported range. Zoom ranges from 1× to 5×, rotation from −180° to 180°, and the preview can be dragged while zoomed in. Zoom and rotation are saved separately for each camera. The timestamp overlay uses the browser’s local time.</p></section><section class="help-section"><h3>Capture modes</h3><p><b>Capture</b> saves the latest full-resolution frame to the computer without additional settings. The image appears under <b>Saved captures</b>. Use its <b>⋯</b> menu to download or delete it.</p><p><b>Video frame rate</b> sets the number of frames written per second. Video recordings are limited to 10 minutes. <b>Time-lapse</b> uses two rates: <b>Time between frames</b> is the elapsed camera time between source frames; <b>Playback fps</b> is the number of frames shown per second in the finished video. For example, one frame every 10 seconds played at 24 fps speeds time up about 240×. Capture duration is real time, up to 24 hours; recording can be stopped earlier.</p><p><b>Size</b> selects 1080p or full camera resolution for video. Full resolution uses more storage and processing. Size estimates are approximate because video compression depends on scene detail and noise. Keep at least 2 GB free on the computer. Still images are saved at full camera resolution.</p><p>The circular-arrow button reloads the saved captures list. Each item’s <b>⋯</b> menu contains Download and Delete.</p></section><section class="help-section"><h3>Server snapshot uploads</h3><p>When <b>Upload snapshots to server</b> is enabled, the app sends a JPEG snapshot from each attached camera at the selected interval. The gear button sets the receiver’s base URL and upload frequency. The app appends a camera-specific key to the base URL.</p><p>Configured base URL: <code id="snapshotHelpUrl">Loading…</code></p><p>Request path: <code id="snapshotHelpRequest">Loading…</code></p><dl><dt>Method</dt><dd><code>POST</code></dd><dt>Authorization</dt><dd><code>Authorization: Bearer &lt;token&gt;</code>. The token is stored in the host’s protected service configuration; it is not shown in the page or included in the URL.</dd><dt>Content type</dt><dd><code>Content-Type: image/jpeg</code></dd><dt>Capture time</dt><dd><code>X-Captured-At</code>: an ISO 8601 timestamp in UTC, for example <code>2026-11-17T20:30:00Z</code>.</dd><dt>Camera name</dt><dd><code>X-Camera-Name</code>: the saved camera name, or the model name if no name is set.</dd><dt>Camera model</dt><dd><code>X-Camera-Model</code>: the model reported by the ZWO SDK.</dd><dt>Body</dt><dd>JPEG image bytes, resized to at most 1600×1200 pixels to limit upload size.</dd><dt>Camera key</dt><dd>A serial-based key such as <code>serial-…</code>. If the SDK does not provide a serial number, the app uses <code>cameraid-…</code>.</dd></dl><p>The receiver should accept the request and return HTTP 200 or 201. The receiver determines how images are stored, retained, and published. A receiver may be restricted to a private network or available over the public internet; HTTPS should be used for internet-accessible receivers.</p></section><p class="help-attribution">Gear and refresh icons: <a href="https://fontawesome.com" target="_blank" rel="noopener">Font Awesome Free</a>, CC BY 4.0.</p><div class="dialog-actions"><button id="closeHelpFooter" type="button">Close</button></div></dialog>
<script>
const $=id=>document.getElementById(id);let lastCamera='',lastFrame=-1,unchanged=0,viewCamera='',viewDirty=false,viewTimer,recordingWasActive=false,cameraWidth=1920,cameraHeight=1080,panX=0,panY=0,dragPointer=null,dragStartX=0,dragStartY=0,dragStartPanX=0,dragStartPanY=0,snapshotConfigured=false,snapshotSettingsData=null,messageTimer;const dirty=new Set(),dragging=new Set(),timers={};let exposureMin=32,exposureMax=2000000000;
async function api(path,data,method){let options={};if(method||data){options.method=method||'POST';if(data){options.headers={'Content-Type':'application/json'};options.body=JSON.stringify(data)}}let r=await fetch(path,options);let j=await r.json();if(!r.ok)throw Error(j.error||r.statusText);return j}
function showMessage(text){clearTimeout(messageTimer);$('message').textContent=text;messageTimer=setTimeout(()=>{$('message').textContent=''},4000)}
function startStream(id){$('preview').src='/stream?ts='+Date.now();lastCamera=String(id);unchanged=0}
async function connect(){try{await api('/api/select',{id:+$('camera').value});lastCamera='';lastFrame=-1;await load()}catch(e){$('message').textContent=e.message}}
async function saveCameraName(){try{let result=await api('/api/camera-name',{id:+$('camera').value,alias:$('cameraName').value});$('message').textContent=result.alias?'Camera name saved':'Camera name cleared';await load()}catch(e){$('message').textContent=e.message}}
function exposureFromSlider(position){return Math.round(exposureMin*Math.pow(exposureMax/exposureMin,position/1000))}
function exposureSlider(value){return Math.round(1000*Math.log(value/exposureMin)/Math.log(exposureMax/exposureMin))}
function showExposure(value){return value>=1000000?(value/1000000).toFixed(2)+' s':value>=1000?(value/1000).toFixed(2)+' ms':value+' µs'}
function showViewValues(){$('zoomVal').textContent=(+$('zoom').value).toFixed(1)+'×';$('rotationVal').textContent=$('rotation').value+'°'}
function applyView(){let img=$('preview'),box=$('previewViewport');if(!img.naturalWidth||!img.naturalHeight||!box.clientWidth||!box.clientHeight)return;let ratio=img.naturalWidth/img.naturalHeight,angle=(+$('rotation').value)*Math.PI/180,c=Math.abs(Math.cos(angle)),s=Math.abs(Math.sin(angle)),zoom=+$('zoom').value;let width=Math.min(box.clientWidth/(c+s/ratio),box.clientHeight/(s+c/ratio)),height=width/ratio;img.style.width=width+'px';img.style.height=height+'px';if(zoom<=1){panX=0;panY=0}else{let rotatedWidth=(width*c+height*s)*zoom,rotatedHeight=(width*s+height*c)*zoom;panX=Math.max(-Math.max(0,(rotatedWidth-box.clientWidth)/2),Math.min(Math.max(0,(rotatedWidth-box.clientWidth)/2),panX));panY=Math.max(-Math.max(0,(rotatedHeight-box.clientHeight)/2),Math.min(Math.max(0,(rotatedHeight-box.clientHeight)/2),panY))}box.classList.toggle('can-pan',zoom>1);img.style.transform=`translate3d(${panX}px,${panY}px,0) scale(${zoom}) rotate(${$('rotation').value}deg)`}
function startPan(e){if(+$('zoom').value<=1||!$('preview').contains(e.target)||!e.isPrimary||(e.pointerType==='mouse'&&e.button!==0))return;e.preventDefault();dragPointer=e.pointerId;dragStartX=e.clientX;dragStartY=e.clientY;dragStartPanX=panX;dragStartPanY=panY;$('previewViewport').classList.add('is-dragging');$('previewViewport').setPointerCapture(e.pointerId)}
function movePan(e){if(e.pointerId!==dragPointer)return;panX=dragStartPanX+e.clientX-dragStartX;panY=dragStartPanY+e.clientY-dragStartY;applyView()}
function endPan(e){if(e.pointerId!==dragPointer)return;dragPointer=null;$('previewViewport').classList.remove('is-dragging');if($('previewViewport').hasPointerCapture(e.pointerId))$('previewViewport').releasePointerCapture(e.pointerId)}
function updateSnapshotUi(s){if(!s)return;snapshotSettingsData=s;snapshotConfigured=!!s.configured;$('serverUpload').disabled=!snapshotConfigured;if(document.activeElement!==$('serverUpload'))$('serverUpload').checked=!!s.enabled;let interval=`${s.interval_minutes||Math.max(1,Math.round(s.interval/60))} minute${(s.interval_minutes||Math.max(1,Math.round(s.interval/60)))===1?'':'s'}`;$('snapshotStatus').textContent=s.configured?`${s.enabled?'Enabled':'Paused'} · every ${interval} · ${s.message}`:s.message;let helpUrl=$('snapshotHelpUrl');if(helpUrl)helpUrl.textContent=s.url||'(not configured)';let helpRequest=$('snapshotHelpRequest');if(helpRequest)helpRequest.textContent=(s.url||'(base URL)')+'/serial-<hex> or /cameraid-<id>'}
async function setSnapshotUpload(){let checkbox=$('serverUpload'),requested=checkbox.checked;checkbox.disabled=true;try{updateSnapshotUi(await api('/api/snapshots',{enabled:requested}))}catch(e){checkbox.checked=!requested;$('snapshotStatus').textContent=e.message}finally{checkbox.disabled=!snapshotConfigured}}
function openSnapshotSettings(){$('snapshotUrl').value=snapshotSettingsData?.url||'';$('snapshotFrequency').value=String(snapshotSettingsData?.interval_minutes||5);$('snapshotSettingsMessage').textContent='';$('snapshotSettingsDialog').showModal()}
async function saveSnapshotSettings(){let button=$('saveSnapshotSettings');button.disabled=true;$('snapshotSettingsMessage').textContent='Saving…';try{let settings=await api('/api/snapshot-settings',{url:$('snapshotUrl').value,interval_minutes:+$('snapshotFrequency').value});updateSnapshotUi(settings);$('snapshotSettingsDialog').close();showMessage('Snapshot upload settings saved')}catch(e){$('snapshotSettingsMessage').textContent=e.message}finally{button.disabled=false}}
function updateCaptureTimestamp(value){let node=$('captureTimestamp');node.hidden=!value;if(value)node.textContent=`Captured ${new Date(value).toLocaleString()}`}
function queueViewSave(immediate=false){viewDirty=true;clearTimeout(viewTimer);let cameraId=Number(viewCamera);let send=async()=>{if(!viewCamera||String(cameraId)!==viewCamera)return;try{await api('/api/view',{camera_id:cameraId,zoom:+$('zoom').value,rotation:+$('rotation').value});viewDirty=false}catch(e){viewDirty=false;$('message').textContent=e.message;load()}};if(immediate)send();else viewTimer=setTimeout(send,300)}
function formatDuration(seconds){let h=Math.floor(seconds/3600),m=Math.floor(seconds%3600/60),s=seconds%60;return h?`${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`:`${m}:${String(s).padStart(2,'0')}`}
function updateRecordingUi(r,hasCamera){let active=!!(r&&r.active),mode=$('recordMode').value,capture=mode==='capture';$('recordMode').disabled=active;$('videoFps').disabled=active;$('recordInterval').disabled=active;$('timelapseFps').disabled=active;$('timelapseDuration').disabled=active;$('recordResolution').disabled=active;$('camera').disabled=active;$('connect').disabled=active;$('startRecording').hidden=active;$('startRecording').disabled=active||!hasCamera;$('stopRecording').hidden=!active;$('startRecording').textContent=capture?'Save image':mode==='timelapse'?'Start time-lapse':'Start video';let idleMessage=capture&&r&&r.message==='Ready to record'?'Ready to capture an image':(r&&r.message)||'Ready to record';$('recordingStatus').textContent=active?`${r.mode==='timelapse'?'Time-lapse':'Video'} recording · ${r.frames} frames · ${formatDuration(r.elapsed)}${r.mode==='timelapse'?' of '+formatDuration(r.limit):''}`:idleMessage;if(recordingWasActive&&!active)loadRecordings();recordingWasActive=active}
function updateModeOptions(){let mode=$('recordMode').value,tl=mode==='timelapse',capture=mode==='capture';$('videoFpsField').hidden=tl||capture;$('intervalField').hidden=!tl;$('timelapseFpsField').hidden=!tl;$('durationField').hidden=!tl;$('recordResolutionField').hidden=capture;$('recordingEstimate').hidden=capture;$('startRecording').textContent=capture?'Save image':tl?'Start time-lapse':'Start video'}
function formatSize(mb){return mb>=1024?(mb/1024).toFixed(1)+' GB':mb<1?(mb*1024).toFixed(0)+' KB':mb.toFixed(0)+' MB'}
function sizeRange(center){return `${formatSize(center*0.5)}–${formatSize(center*2)}`}
function updateEstimate(){let timelapse=$('recordMode').value==='timelapse';if($('recordMode').value==='capture')return;let full=$('recordResolution').value==='full',width=full?cameraWidth:1920,height=full?cameraHeight:1080,fps=+(timelapse?$('timelapseFps').value:$('videoFps').value),mbPerMinute=45*(width*height/(1920*1080))*(fps/24);if(!timelapse){$('recordingEstimate').textContent=`Rough estimate: ${sizeRange(mbPerMinute)} per recorded minute; ${sizeRange(mbPerMinute*10)} for the 10-minute limit.`;return}let hours=+$('timelapseDuration').value,interval=+$('recordInterval').value;if(!Number.isFinite(hours)||hours<0.25||hours>24){$('recordingEstimate').textContent='Enter a capture duration from 0.25 to 24 hours to estimate size.';return}let frames=Math.floor(hours*3600/interval)+1,clipMinutes=frames/fps/60,centerSize=mbPerMinute*clipMinutes;$('recordingEstimate').textContent=`Rough estimate: about ${formatDuration(Math.round(clipMinutes*60))} of video and ${sizeRange(centerSize)} total (${sizeRange(mbPerMinute)} per output-video minute).`}
async function loadRecordings(){try{let files=await api('/api/recordings'),list=$('recordingList');list.replaceChildren();if(!files.length){let empty=document.createElement('span');empty.className='muted';empty.textContent='No saved captures yet';list.append(empty);return}for(let f of files){let item=document.createElement('div');item.className='recording-item';let info=document.createElement('div');info.className='recording-info';let name=document.createElement('strong');name.className='recording-name';name.textContent=f.name;let details=document.createElement('span');details.className='muted';details.textContent=`${f.kind==='image'?'Image':'Video'} · ${(f.size/1048576).toFixed(1)} MB · ${new Date(f.modified*1000).toLocaleString()}`;info.append(name,details);let actions=document.createElement('div');actions.className='recording-actions';let menu=document.createElement('details');menu.className='file-menu';let summary=document.createElement('summary');summary.textContent='⋯';summary.setAttribute('aria-label',`Actions for ${f.name}`);summary.title='More actions';let panel=document.createElement('div');panel.className='file-menu-panel';panel.setAttribute('role','menu');let download=document.createElement('button');download.type='button';download.textContent='Download';download.setAttribute('role','menuitem');download.onclick=()=>{menu.open=false;window.location.href='/recordings/'+encodeURIComponent(f.name)};let del=document.createElement('button');del.type='button';del.textContent='Delete';del.setAttribute('role','menuitem');del.onclick=async()=>{if(!confirm(`Delete ${f.name}?`))return;try{await api('/api/recordings/'+encodeURIComponent(f.name),null,'DELETE');await loadRecordings()}catch(e){$('recordingStatus').textContent=e.message}};panel.append(download,del);menu.append(summary,panel);actions.append(menu);item.append(info,actions);list.append(item)}}catch(e){$('recordingList').textContent=e.message}}
async function startRecording(){try{if($('recordMode').value==='capture'){$('recordingStatus').textContent='Saving image…';let saved=await api('/api/capture',{});showMessage(`Saved ${saved.name}`);$('recordingStatus').textContent='Ready to capture an image';await loadRecordings();return}$('recordingStatus').textContent='Starting…';await api('/api/recording/start',{mode:$('recordMode').value,fps:+($('recordMode').value==='timelapse'?$('timelapseFps').value:$('videoFps').value),interval:+$('recordInterval').value,resolution:$('recordResolution').value,duration_hours:+$('timelapseDuration').value});await load()}catch(e){$('recordingStatus').textContent=e.message}}
async function stopRecording(){try{$('recordingStatus').textContent='Finishing video file…';$('stopRecording').disabled=true;await api('/api/recording/stop',{});$('stopRecording').disabled=false;await load();await loadRecordings()}catch(e){$('stopRecording').disabled=false;$('recordingStatus').textContent=e.message}}
function controlValue(name){return name==='gain'?+$('gain').value:exposureFromSlider(+$('exposure').value)}
function queueControl(name,immediate=false){const autoField=name==='gain'?'gainAuto':'expAuto';dirty.add(name);dirty.add(autoField);clearTimeout(timers[name]);const send=async()=>{if(dragging.has(name))return;try{await api('/api/control',{name,value:controlValue(name),auto:$(autoField).checked});dirty.delete(name);dirty.delete(autoField)}catch(e){dirty.delete(name);dirty.delete(autoField);$('message').textContent=e.message;load()}};if(immediate)send();else timers[name]=setTimeout(send,250)}
async function load(){try{let s=await api('/api/status');$('status').textContent=s.state;updateSnapshotUi(s.snapshots);updateCaptureTimestamp(s.frame_captured_at);updateRecordingUi(s.recording,!!s.camera);let sel=$('camera'),old=sel.value;sel.innerHTML='';for(let c of s.cameras){let o=document.createElement('option');o.value=c.id;o.textContent=`${c.display_name} — ${c.name} · ID ${c.id} · ${c.width}×${c.height}`;sel.append(o)}$('connect').hidden=s.cameras.length!==1;if(s.camera){cameraWidth=s.camera.width;cameraHeight=s.camera.height;sel.value=s.camera.id;let selected=s.cameras.find(c=>c.id===s.camera.id);if(selected&&document.activeElement!==$('cameraName'))$('cameraName').value=selected.alias||'';updateEstimate();let id=String(s.camera.id);if(lastCamera!==id||lastFrame<0||s.frame_seq<lastFrame)startStream(id);else if(s.frame_seq===lastFrame)unchanged++;else unchanged=0;if(unchanged>=3)startStream(id);lastFrame=s.frame_seq;if(viewCamera!==id){viewCamera=id;viewDirty=false;panX=0;panY=0}if(!viewDirty){$('zoom').value=s.view.zoom;$('rotation').value=s.view.rotation;showViewValues();applyView()}}else{lastCamera='';lastFrame=-1;viewCamera='';panX=0;panY=0;$('preview').removeAttribute('src');if(old)sel.value=old}
let g=s.controls.gain,e=s.controls.exposure;if(g){$('gain').min=g.min;$('gain').max=g.max;if(!dirty.has('gain')){$('gain').value=g.value;$('gainVal').textContent=g.value}if(!dirty.has('gainAuto'))$('gainAuto').checked=g.auto;$('gain').disabled=$('gainAuto').checked}else $('gain').disabled=true;if(e){exposureMin=e.min;exposureMax=e.max;$('exposure').min=0;$('exposure').max=1000;$('exposure').step=1;if(!dirty.has('exposure')){$('exposure').value=exposureSlider(e.value);$('exposureVal').textContent=showExposure(e.value)}if(!dirty.has('expAuto'))$('expAuto').checked=e.auto;$('exposure').disabled=$('expAuto').checked}else $('exposure').disabled=true}catch(e){$('status').textContent=e.message}}
$('camera').onchange=connect;$('connect').onclick=connect;$('saveCameraName').onclick=saveCameraName;$('gain').onpointerdown=()=>dragging.add('gain');$('gain').oninput=()=>{$('gainVal').textContent=$('gain').value;queueControl('gain')};$('gain').onchange=()=>{dragging.delete('gain');queueControl('gain',true)};$('gainAuto').onchange=()=>{$('gain').disabled=$('gainAuto').checked;queueControl('gain',true)};$('exposure').onpointerdown=()=>dragging.add('exposure');$('exposure').oninput=()=>{$('exposureVal').textContent=showExposure(exposureFromSlider(+$('exposure').value));queueControl('exposure')};$('exposure').onchange=()=>{dragging.delete('exposure');queueControl('exposure',true)};$('expAuto').onchange=()=>{$('exposure').disabled=$('expAuto').checked;queueControl('exposure',true)};load();setInterval(load,4000);
$('zoom').oninput=()=>{showViewValues();if(+$('zoom').value<=1){panX=0;panY=0}applyView();queueViewSave()};$('zoom').onchange=()=>queueViewSave(true);$('rotation').oninput=()=>{showViewValues();applyView();queueViewSave()};$('rotation').onchange=()=>queueViewSave(true);$('resetView').onclick=()=>{$('zoom').value=1;$('rotation').value=0;panX=0;panY=0;showViewValues();applyView();queueViewSave(true)};$('preview').onload=applyView;$('previewViewport').addEventListener('pointerdown',startPan);$('previewViewport').addEventListener('pointermove',movePan);$('previewViewport').addEventListener('pointerup',endPan);$('previewViewport').addEventListener('pointercancel',endPan);$('serverUpload').onchange=setSnapshotUpload;$('snapshotSettingsButton').onclick=openSnapshotSettings;$('saveSnapshotSettings').onclick=saveSnapshotSettings;$('cancelSnapshotSettings').onclick=()=>$('snapshotSettingsDialog').close();$('snapshotSettingsDialog').addEventListener('click',e=>{if(e.target===$('snapshotSettingsDialog'))$('snapshotSettingsDialog').close()});if(window.ResizeObserver)new ResizeObserver(applyView).observe($('previewViewport'));else window.onresize=applyView;
$('recordMode').onchange=()=>{updateModeOptions();updateEstimate()};for(let id of ['videoFps','recordInterval','timelapseFps','recordResolution'])$(id).onchange=updateEstimate;$('timelapseDuration').oninput=updateEstimate;$('startRecording').onclick=startRecording;$('stopRecording').onclick=stopRecording;$('refreshRecordings').onclick=loadRecordings;updateModeOptions();updateEstimate();loadRecordings();
$('aboutButton').onclick=()=>$('aboutDialog').showModal();$('closeAbout').onclick=()=>$('aboutDialog').close();$('aboutDialog').addEventListener('click',e=>{if(e.target===$('aboutDialog'))$('aboutDialog').close()});$('helpButton').onclick=()=>$('helpDialog').showModal();$('closeHelp').onclick=()=>$('helpDialog').close();$('closeHelpFooter').onclick=()=>$('helpDialog').close();$('helpDialog').addEventListener('click',e=>{if(e.target===$('helpDialog'))$('helpDialog').close()});
</script></body></html>'''

class Handler(BaseHTTPRequestHandler):
    def respond(self, code, body, content_type="application/json"):
        payload = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/": return self.respond(200, PAGE, "text/html; charset=utf-8")
        if path.startswith("/captures/"):
            filename = Path(path.rsplit("/", 1)[-1]).name
            image_path = IMAGE_DIR / filename
            if image_path.suffix.lower() != ".jpg" or not image_path.is_file() or image_path.resolve().parent != IMAGE_DIR.resolve():
                return self.respond(404, json.dumps({"error":"Image not found"}))
            payload = image_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "private, no-store")
            self.end_headers()
            self.wfile.write(payload)
            return
        if path == "/api/recording": return self.respond(200, json.dumps(camera.recorder.status()))
        if path == "/api/recordings": return self.respond(200, json.dumps(camera.recorder.list_files()))
        if path.startswith("/recordings/"):
            filename = unquote(path.rsplit("/", 1)[-1])
            recording_path = camera.recorder.file_path(filename)
            if recording_path is None:
                return self.respond(404, json.dumps({"error":"Recording not found"}))
            self.send_response(200)
            content_type = "image/jpeg" if recording_path.suffix.lower() == ".jpg" else "video/mp4"
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(recording_path.stat().st_size))
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "private, no-store")
            self.end_headers()
            with recording_path.open("rb") as recording_file:
                shutil.copyfileobj(recording_file, self.wfile)
            return
        if path == "/api/status": return self.respond(200, json.dumps(camera.status()))
        if path == "/api/cameras": return self.respond(200, json.dumps(camera.cameras()))
        if path == "/stream":
            self.send_response(200); self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame"); self.send_header("Cache-Control", "no-store"); self.end_headers()
            seq = -1
            try:
                while True:
                    with camera.frame_lock:
                        camera.frame_lock.wait_for(lambda: camera.frame_seq != seq, timeout=10)
                        frame, seq = camera.frame, camera.frame_seq
                    if frame:
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
            except (BrokenPipeError, ConnectionResetError): pass
            return
        return self.respond(404, json.dumps({"error":"Not found"}))

    def do_POST(self):
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            if self.path == "/api/select": result = camera.select(data["id"])
            elif self.path == "/api/camera-name": result = camera.set_camera_alias(data["id"], data.get("alias", ""))
            elif self.path == "/api/control": result = camera.set_control(data["name"], data["value"], data["auto"])
            elif self.path == "/api/capture": result = camera.save_still()
            elif self.path == "/api/settings":
                result = camera.set_control("gain", data["gain"], data["gain_auto"])
                result = camera.set_control("exposure", data["exposure"], data["exposure_auto"])
            elif self.path == "/api/view": result = camera.set_view(data["camera_id"], data["zoom"], data["rotation"])
            elif self.path == "/api/snapshots": result = camera.set_snapshot_upload(data["enabled"])
            elif self.path == "/api/snapshot-settings": result = camera.set_snapshot_settings(data.get("url", ""), data.get("interval_minutes"))
            elif self.path == "/api/recording/start":
                result = camera.start_recording(data["mode"], data["fps"], data["interval"], data["resolution"], data["duration_hours"])
            elif self.path == "/api/recording/stop": result = camera.stop_recording()
            else: return self.respond(404, json.dumps({"error":"Not found"}))
            return self.respond(200, json.dumps(result))
        except Exception as e:
            return self.respond(400, json.dumps({"error":str(e)}))

    def do_DELETE(self):
        path = urlparse(self.path).path
        if not path.startswith("/api/recordings/"):
            return self.respond(404, json.dumps({"error":"Not found"}))
        filename = unquote(path.rsplit("/", 1)[-1])
        try:
            result = camera.recorder.delete_file(filename)
            return self.respond(200, json.dumps(result))
        except FileNotFoundError as e:
            return self.respond(404, json.dumps({"error":str(e)}))
        except Exception as e:
            return self.respond(400, json.dumps({"error":str(e)}))

    def log_message(self, fmt, *args):
        print(f"{self.log_date_time_string()} {self.client_address[0]} {fmt % args}", flush=True)


if __name__ == "__main__":
    print(f"Pier Camera listening on {HOST}:{PORT}", flush=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    def request_stop(_signum, _frame):
        raise SystemExit
    signal.signal(signal.SIGTERM, request_stop)
    try:
        server.serve_forever()
    except SystemExit:
        pass
    finally:
        server.server_close()
        camera.shutdown()
