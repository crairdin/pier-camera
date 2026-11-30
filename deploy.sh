#!/bin/bash
# Install or update Pier Camera on Raspberry Pi OS.
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
APP_DIR=/opt/pier-camera
PIER_USER=${PIER_USER:-${SUDO_USER:-$(id -un)}}
USER_HOME=$(getent passwd "$PIER_USER" | cut -d: -f6)
if [ -z "$USER_HOME" ]; then
    echo "No local account named '$PIER_USER'. Set PIER_USER to the Pi account that should run the app." >&2
    exit 1
fi

DEFAULT_SDK="$USER_HOME/.local/share/zwo-asi-sdk/lib/armv8/libASICamera2.so"
ASI_SDK=${ASI_SDK:-$DEFAULT_SDK}
if [ ! -r "$ASI_SDK" ]; then
    cat >&2 <<EOF
ZWO ASI Camera SDK library not found: $ASI_SDK

Install the Linux ARM64 ASI Camera SDK from ZWO, then rerun this installer
with ASI_SDK set to the path of libASICamera2.so. See README.md.
EOF
    exit 1
fi

# Listen on all interfaces for simple private-LAN access by default. An
# installer can restrict this to one interface by setting PIER_CAMERA_HOST.
PIER_CAMERA_HOST=${PIER_CAMERA_HOST:-0.0.0.0}

sudo apt-get update
sudo apt-get install -y python3-pil ffmpeg
sudo install -d -m 0755 "$APP_DIR"
sudo install -m 0644 "$SCRIPT_DIR/app.py" "$APP_DIR/app.py"
sed "s/^User=.*/User=$PIER_USER/" "$SCRIPT_DIR/pier-camera.service" | sudo tee /etc/systemd/system/pier-camera.service >/dev/null

if ! sudo test -e /etc/default/pier-camera; then
    sudo install -m 0600 /dev/null /etc/default/pier-camera
    sudo tee /etc/default/pier-camera >/dev/null <<EOF
PIER_CAMERA_HOST=$PIER_CAMERA_HOST
PIER_CAMERA_PORT=8088
ASI_SDK=$ASI_SDK
PIER_CAMERA_IMAGE_DIR=/var/lib/pier-camera/images
PIER_CAMERA_RECORDING_DIR=/var/lib/pier-camera/recordings
PIER_CAMERA_SNAPSHOT_API=
PIER_CAMERA_SNAPSHOT_TOKEN=
PIER_CAMERA_SNAPSHOT_INTERVAL=300
EOF
fi

sudo chmod 0600 /etc/default/pier-camera
sudo systemctl daemon-reload
sudo systemctl enable --now pier-camera.service
sudo systemctl --no-pager --full status pier-camera.service
cat <<EOF

Pier Camera is listening on $PIER_CAMERA_HOST:8088.
Use the Pi's LAN address to open it from another device.
The app has no built-in login; keep it on a trusted private network or use an
authenticated HTTPS reverse proxy for access beyond that network.
EOF
