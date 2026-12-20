#!/bin/bash
# Install or update Pier Camera as a per-user macOS LaunchAgent.
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PYTHON=${PYTHON:-python3}
APP_ROOT="$HOME/Library/Application Support/Pier Camera"
APP_DIR="$APP_ROOT/app"
VENV_DIR="$APP_ROOT/native"
DATA_DIR="$APP_ROOT/data"
LOG_DIR="$DATA_DIR/logs"
LAUNCH_AGENTS="$HOME/Library/LaunchAgents"
LABEL=com.craigrairdin.pier-camera
PLIST="$LAUNCH_AGENTS/$LABEL.plist"
PIER_CAMERA_HOST=${PIER_CAMERA_HOST:-}
PIER_CAMERA_PORT=${PIER_CAMERA_PORT:-8088}

if [ "$(uname -s)" != "Darwin" ]; then
    echo "This installer is for macOS." >&2
    exit 1
fi
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "Python 3 is required. Install Python, then rerun this installer." >&2
    exit 1
fi
if [ -f "$PLIST" ] && [ -z "$PIER_CAMERA_HOST" ]; then
    PIER_CAMERA_HOST=$(/usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:PIER_CAMERA_HOST" "$PLIST" 2>/dev/null || true)
fi
if [ -z "$PIER_CAMERA_HOST" ] && command -v tailscale >/dev/null 2>&1; then
    PIER_CAMERA_HOST=$(tailscale ip -4 2>/dev/null | head -n 1 || true)
fi
PIER_CAMERA_HOST=${PIER_CAMERA_HOST:-127.0.0.1}

if [ -f "$PLIST" ]; then
    ASI_SDK=${ASI_SDK:-$(/usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:ASI_SDK" "$PLIST" 2>/dev/null || true)}
fi
ASI_SDK=${ASI_SDK:-}
if [ -z "$ASI_SDK" ]; then
    for candidate in \
        "$HOME/.local/share/zwo-asi-sdk/lib/mac_arm64/libASICamera2.dylib" \
        "$HOME/.local/share/zwo-asi-sdk/lib/mac/libASICamera2.dylib" \
        "/opt/homebrew/lib/libASICamera2.dylib" \
        "/usr/local/lib/libASICamera2.dylib"; do
        if [ -r "$candidate" ]; then
            ASI_SDK=$candidate
            break
        fi
    done
fi
if [ -z "$ASI_SDK" ] || [ ! -r "$ASI_SDK" ]; then
    cat >&2 <<EOF
ZWO's macOS ASI SDK library was not found.
Install the macOS SDK from ZWO, then run:
  ASI_SDK=/path/to/libASICamera2.dylib ./deploy-macos.sh
EOF
    exit 1
fi

mkdir -p "$APP_DIR" "$DATA_DIR/images" "$DATA_DIR/recordings" "$LOG_DIR" "$LAUNCH_AGENTS"
"$PYTHON" -m venv "$VENV_DIR"
if ! command -v ffmpeg >/dev/null 2>&1; then
    "$VENV_DIR/bin/python" -m pip install --only-binary=:all: imageio-ffmpeg
    ffmpeg_path=$("$VENV_DIR/bin/python" -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())')
    ln -sf "$ffmpeg_path" "$VENV_DIR/bin/ffmpeg"
fi
"$VENV_DIR/bin/python" -m pip install Pillow
ASI_SDK=$("$VENV_DIR/bin/python" -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$ASI_SDK")
# ZWO 1.42 links to Homebrew libusb. Use a private copy on Macs without it.
usb_path=/opt/homebrew/opt/libusb/lib/libusb-1.0.0.dylib
if [ ! -f "$usb_path" ] && otool -L "$ASI_SDK" | grep -F "$usb_path " >/dev/null; then
    "$VENV_DIR/bin/python" -m pip install --only-binary=:all: libusb-package
    usb=$("$VENV_DIR/bin/python" -c 'import libusb_package; print(libusb_package.get_library_path())')
    tmp_sdk=$(mktemp "$APP_DIR/asi.XXXXXX")
    trap 'rm -f "$tmp_sdk"' EXIT
    cp -L "$ASI_SDK" "$tmp_sdk"
    chmod u+w "$tmp_sdk"
    install_name_tool -change "$usb_path" "$usb" "$tmp_sdk"
    codesign --force --sign - "$tmp_sdk"
    "$VENV_DIR/bin/python" -c 'import ctypes,sys; ctypes.CDLL(sys.argv[1])' "$tmp_sdk"
    ASI_SDK="$APP_DIR/libASICamera2.dylib"
    mv "$tmp_sdk" "$ASI_SDK"
    trap - EXIT
fi
"$VENV_DIR/bin/python" -c 'import ctypes,sys; ctypes.CDLL(sys.argv[1])' "$ASI_SDK"
install -m 0644 "$SCRIPT_DIR/app.py" "$APP_DIR/app.py"

"$PYTHON" - "$PLIST" "$LABEL" "$VENV_DIR/bin/python" "$APP_DIR/app.py" "$APP_DIR" "$ASI_SDK" "$DATA_DIR" "$PIER_CAMERA_HOST" "$PIER_CAMERA_PORT" <<'PY'
import os
import plistlib
import sys

plist_path, label, python, app, app_dir, sdk, data_dir, host, port = sys.argv[1:]
previous = {}
if os.path.isfile(plist_path):
    with open(plist_path, "rb") as stream:
        previous = plistlib.load(stream).get("EnvironmentVariables", {})
environment = {
    "PATH": os.path.dirname(python) + os.pathsep + os.environ["PATH"],
    "ASI_SDK": sdk,
    "PIER_CAMERA_HOST": host,
    "PIER_CAMERA_PORT": port,
    "PIER_CAMERA_DATA_DIR": data_dir,
    "PIER_CAMERA_IMAGE_DIR": os.path.join(data_dir, "images"),
    "PIER_CAMERA_RECORDING_DIR": os.path.join(data_dir, "recordings"),
    "PIER_CAMERA_STATE_DB": os.path.join(data_dir, "state.sqlite3"),
}
for key in ("PIER_CAMERA_SNAPSHOT_TOKEN", "PIER_CAMERA_SNAPSHOT_API", "PIER_CAMERA_SNAPSHOT_INTERVAL"):
    if key in os.environ or key in previous:
        environment[key] = os.environ.get(key, previous.get(key))
document = {
    "Label": label,
    "ProgramArguments": [python, app],
    "WorkingDirectory": app_dir,
    "EnvironmentVariables": environment,
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 5,
    "StandardOutPath": os.path.join(data_dir, "logs", "pier-camera.log"),
    "StandardErrorPath": os.path.join(data_dir, "logs", "pier-camera.log"),
}
with open(plist_path, "wb") as stream:
    plistlib.dump(document, stream)
PY
chmod 0600 "$PLIST"

GUI_DOMAIN="gui/$(id -u)"
launchctl bootout "$GUI_DOMAIN" "$PLIST" >/dev/null 2>&1 || true
for attempt in 1 2 3 4 5; do
    if launchctl bootstrap "$GUI_DOMAIN" "$PLIST"; then break; fi
    if [ "$attempt" -eq 5 ]; then exit 1; fi
    sleep 2
done


cat <<EOF
Pier Camera is installed as a macOS LaunchAgent.
Open http://$PIER_CAMERA_HOST:$PIER_CAMERA_PORT/
App and capture data: $DATA_DIR
Logs: $LOG_DIR/pier-camera.log
EOF
