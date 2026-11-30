#!/usr/bin/env python3
"""Tailnet-only JPEG receiver with a public rolling 24-hour gallery."""

from __future__ import annotations

import hmac
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

BIND = os.environ.get("PI_SNAPSHOT_BIND", "127.0.0.1")
PORT = int(os.environ.get("PI_SNAPSHOT_PORT", "8090"))
WEB_ROOT = Path(os.environ.get("PI_SNAPSHOT_WEB_ROOT", "/srv/www/astro-site"))
SNAPSHOT_ROOT = WEB_ROOT / "astro-snapshots"
TOKEN = os.environ.get("PI_SNAPSHOT_TOKEN", "")
RETENTION_SECONDS = int(os.environ.get("PI_SNAPSHOT_RETENTION_SECONDS", "86400"))
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
CAMERA_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def clean_label(value: str, limit: int = 80) -> str:
    value = " ".join(str(value).split())
    return "".join(ch for ch in value if ch.isprintable())[:limit]


def parse_capture_time(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("X-Captured-At must be an ISO 8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError("X-Captured-At must include a time zone")
    parsed = parsed.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    if abs((parsed - now).total_seconds()) > 600:
        raise ValueError("Capture time must be within 10 minutes of server time")
    return parsed


def write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(data, output, separators=(",", ":"))
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_name, path)
        os.chmod(path, 0o644)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def prune_and_build_index() -> dict:
    now = time.time()
    cameras = []
    SNAPSHOT_ROOT.mkdir(parents=True, exist_ok=True)
    for folder in SNAPSHOT_ROOT.iterdir():
        if not folder.is_dir() or folder.is_symlink() or not CAMERA_KEY_RE.fullmatch(folder.name):
            continue
        images = []
        for image in folder.glob("*.jpg"):
            if image.is_symlink() or not image.is_file():
                continue
            try:
                stat = image.stat()
                if now - stat.st_mtime > RETENTION_SECONDS:
                    image.unlink(missing_ok=True)
                    continue
                captured_text = image.stem
                captured = datetime.strptime(captured_text, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
                images.append({
                    "captured_at": captured.isoformat().replace("+00:00", "Z"),
                    "received_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat().replace("+00:00", "Z"),
                    "url": f"/astro-snapshots/{folder.name}/{image.name}",
                    "bytes": stat.st_size,
                })
            except (OSError, ValueError):
                continue
        images.sort(key=lambda item: item["captured_at"])
        if not images:
            try:
                (folder / "camera.json").unlink(missing_ok=True)
                folder.rmdir()
            except OSError:
                pass
            continue
        metadata = {}
        try:
            metadata = json.loads((folder / "camera.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        cameras.append({
            "id": folder.name,
            "name": clean_label(metadata.get("name", "")) or folder.name,
            "model": clean_label(metadata.get("model", "")),
            "count": len(images),
            "latest": images[-1],
            "snapshots": images,
        })
    cameras.sort(key=lambda item: item["name"].casefold())
    index = {
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "retention_hours": RETENTION_SECONDS // 3600,
        "cameras": cameras,
    }
    write_json_atomic(SNAPSHOT_ROOT / "index.json", index)
    return index


class Receiver(BaseHTTPRequestHandler):
    server_version = "PierSnapshotReceiver/1.0"

    def send_json(self, code: int, data: dict) -> None:
        payload = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            return self.send_json(200, {"ok": True, "service": "pier-snapshot-receiver"})
        if path == "/v1/snapshots":
            return self.send_json(200, prune_and_build_index())
        self.send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        match = re.fullmatch(r"/v1/snapshots/([^/]+)", urlparse(self.path).path)
        if not match:
            return self.send_json(404, {"error": "Not found"})
        if not TOKEN:
            return self.send_json(503, {"error": "Receiver is not configured"})
        auth = self.headers.get("Authorization", "")
        supplied = auth[7:] if auth.startswith("Bearer ") else ""
        if not hmac.compare_digest(supplied, TOKEN):
            return self.send_json(401, {"error": "Unauthorized"})
        camera_key = match.group(1)
        if not CAMERA_KEY_RE.fullmatch(camera_key):
            return self.send_json(400, {"error": "Invalid camera key"})
        if self.headers.get_content_type() != "image/jpeg":
            return self.send_json(415, {"error": "Send a JPEG with Content-Type image/jpeg"})
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if length < 4 or length > MAX_UPLOAD_BYTES:
            return self.send_json(413, {"error": "JPEG size must be between 4 bytes and 16 MB"})
        try:
            captured = parse_capture_time(self.headers.get("X-Captured-At"))
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        payload = self.rfile.read(length)
        if len(payload) != length or not payload.startswith(b"\xff\xd8") or not payload.endswith(b"\xff\xd9"):
            return self.send_json(400, {"error": "Upload is not a complete JPEG image"})

        folder = SNAPSHOT_ROOT / camera_key
        folder.mkdir(parents=True, exist_ok=True)
        filename = captured.strftime("%Y%m%dT%H%M%SZ.jpg")
        destination = folder / filename
        fd, temp_name = tempfile.mkstemp(prefix=".upload-", suffix=".jpg", dir=folder)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp_name, destination)
            os.chmod(destination, 0o644)
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass

        name = clean_label(unquote(self.headers.get("X-Camera-Name", "")))
        model = clean_label(unquote(self.headers.get("X-Camera-Model", "")))
        if name or model or not (folder / "camera.json").exists():
            meta = {"id": camera_key, "name": name or model or camera_key, "model": model}
            write_json_atomic(folder / "camera.json", meta)
        index = prune_and_build_index()
        public_url = f"/astro-snapshots/{camera_key}/{filename}"
        self.send_json(201, {"ok": True, "camera": camera_key, "url": public_url,
                             "cameras": len(index["cameras"])})

    def log_message(self, fmt: str, *args) -> None:
        print(f"{self.log_date_time_string()} {self.client_address[0]} {fmt % args}", flush=True)


def prune_loop() -> None:
    while True:
        try:
            prune_and_build_index()
        except Exception as exc:
            print(f"Retention/index update failed: {exc}", flush=True)
        time.sleep(300)


def main() -> None:
    if not TOKEN:
        raise SystemExit("PI_SNAPSHOT_TOKEN must be set")
    SNAPSHOT_ROOT.mkdir(parents=True, exist_ok=True)
    prune_and_build_index()
    threading.Thread(target=prune_loop, daemon=True).start()
    server = ThreadingHTTPServer((BIND, PORT), Receiver)
    server.daemon_threads = True
    print(f"Pier snapshot receiver listening on {BIND}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
