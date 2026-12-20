# Pier Camera

Pier Camera is a browser-based live viewer and capture tool for ZWO ASI
planetary cameras on Raspberry Pi or macOS. It supports camera selection and naming,
manual or automatic gain and exposure, preview zoom and rotation, still images,
video, time-lapse, and optional timed JPEG uploads to a snapshot receiver.

[Install on a Pi](#install-on-a-pi) · [Install on macOS](#install-on-macos)

## Raspberry Pi requirements

- Raspberry Pi 4 or 5 running 64-bit Raspberry Pi OS.
- A ZWO ASI camera connected by USB.
- A reachable network interface. Tailscale is optional.
- ZWO's Linux ARM64 ASI Camera SDK and its camera access rules. The SDK is not
  included in this project; obtain it from [ZWO's developer SDK page](https://www.zwoastro.com/software/product-sdk/).
- A local Pi account that can run `sudo`.

The installer installs the remaining system packages (`python3-pil` and
`ffmpeg`). Follow ZWO's instructions for the SDK and its udev rules, then make
the SDK library readable by the account running Pier Camera.

## Install on a Pi

Copy and extract the release package on the Pi, enter the extracted directory,
and run:

```sh
PIER_USER="$(id -un)" ./deploy.sh
```

Replace the value of `PIER_USER` with the Pi account that should run the app. If the SDK library
is not at
`/home/<user>/.local/share/zwo-asi-sdk/lib/armv8/libASICamera2.so`, supply its
path explicitly:

```sh
PIER_USER="$(id -un)" ASI_SDK=/path/to/libASICamera2.so ./deploy.sh
```

The installer creates and enables the `pier-camera.service` system service,
and stores configuration in `/etc/default/pier-camera`. By default, it listens
on all Pi network interfaces so another device on the same private LAN can
open `http://<pi-lan-ip>:8088/`. To restrict it to one interface, set
`PIER_CAMERA_HOST` during installation. For example, to listen only on a Pi's
Tailscale address:

```sh
PIER_CAMERA_HOST="$(tailscale ip -4)" PIER_USER="$(id -un)" ./deploy.sh
```

The app has no built-in login. Anyone who can reach it can control the camera
and manage saved captures. Keep it on a trusted private network; do not expose
port 8088 directly to the public internet. For remote access, use a private VPN such as Tailscale. If the page must be
publicly reachable, put it behind an authenticated HTTPS reverse proxy.

The first installation creates the app's config file with snapshot uploading
off. Add a receiver URL and bearer token to that file to enable uploads. Keep
the file private (mode `0600`) and restart the service after editing it. The
web page also lets the user set the receiver URL and upload interval; it never
shows or stores the bearer token.

## Update a Pi

Extract a newer release package and run `deploy.sh` again with the same
`PIER_USER` and `ASI_SDK` values. The installer replaces the app and service
unit while preserving `/etc/default/pier-camera`, settings, and saved captures.
The service restarts as part of installation.

For multiple Pis, install a candidate release on one pilot Pi first. After
review, install the same versioned package on the remaining Pis. This project
does not yet include a multi-Pi deployment command.

## Install on macOS

The macOS installer is separate from the Raspberry Pi installer. It keeps the
Pi setup intact and installs a user LaunchAgent on the Mac so Pier Camera
starts when that user logs in. The app's settings and captures go under
`~/Library/Application Support/Pier Camera/data`.

Requirements:

- Python 3.9 or newer and Apple Command Line Tools (install with `xcode-select --install` if needed).
- The SDK's `libASICamera2.dylib`. It is not bundled with Pier Camera.
- Internet access for Pillow and, if needed, FFmpeg and libusb.

Download the [ASI Camera SDK from ZWO](https://www.zwoastro.com/software/product-sdk/).
Unzip the SDK and extract the Linux/Mac tar.bz2 inside it. In the extracted
SDK, use `lib/mac_arm64/libASICamera2.dylib` for Apple silicon or
`lib/mac/libASICamera2.dylib` for Intel. Keep the SDK in a permanent folder.
The Apple silicon setup was developed with SDK 1.42 on macOS 26.5.
Intel Macs have not been verified.

Sign in to the Mac, quit ASICap, and open Terminal in the extracted Pier
Camera folder. Substitute the full library path below. If the SDK expects
Homebrew libusb and it is missing, the installer links a private copy of
the library to libusb in the app environment.

```sh
ASI_SDK="/path/to/lib/mac_arm64/libASICamera2.dylib" bash deploy-macos.sh
```

The installer creates a Python virtual environment, copies the app, and
registers `com.craigrairdin.pier-camera` with `launchd`. By default it listens
on the Mac's Tailnet address at port 8088 when the Tailscale command is
available. Otherwise, it listens on localhost only. To choose a specific
address, set `PIER_CAMERA_HOST` during installation:

```sh
PIER_CAMERA_HOST="$(tailscale ip -4)" ASI_SDK=/path/to/libASICamera2.dylib ./deploy-macos.sh
```

To update, run `bash deploy-macos.sh` from the new release. The installer
keeps the SDK path, network address, snapshot credentials and saved data.
The service runs while the user is logged in. Open the address printed by
the installer. There is no built-in login.

For optional uploads, set `PIER_CAMERA_SNAPSHOT_API` and
`PIER_CAMERA_SNAPSHOT_TOKEN` in the installer environment. The installer saves
them in the private LaunchAgent file. Use the gear in the web page to set
the upload interval. Use your own receiver and token.

Quit ASICap/ASIStudio while Pier Camera is using a camera; the camera should
have one controlling application at a time. The same Mac can still browse to
the Pi-hosted app when the cameras are connected to the Pi.

## Optional snapshot receiver

`snapshot-receiver/` contains a small receiver and a sample gallery for a
separately managed web server. The receiver accepts authenticated JPEG uploads;
the gallery reads its generated JSON index. It is optional and is not needed
for camera viewing or local recording. Configure its bind address, token,
storage path, retention, and static-site routing for the specific server.

Snapshot uploads use the latest preview frame for the selected camera. For
other attached cameras, the app captures a fresh frame using that camera's saved
gain and exposure profile. Auto settings use a brief video capture so the
camera can adjust before the frame is uploaded. Cameras without a saved profile
default to maximum gain and auto exposure. Profiles are associated with camera
serial numbers when available.

## Data and configuration

- Service configuration: `/etc/default/pier-camera`
- Camera settings database: `/var/lib/pier-camera/state.sqlite3`
- Still captures: `/var/lib/pier-camera/images`
- Videos and time-lapses: `/var/lib/pier-camera/recordings`
- Service logs: `journalctl -u pier-camera`

On macOS, the LaunchAgent writes logs under
`~/Library/Application Support/Pier Camera/data/logs/`.

The project is licensed under the MIT License. The license allows commercial
use and redistribution, including selling copies, provided the original
copyright and license notices remain with the software. Contributors are
encouraged to add their own copyright notice for their changes alongside the
original notice. The ZWO SDK is a separate vendor download and is not bundled
here; third-party components retain their own license terms.
