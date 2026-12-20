# Changelog

## 0.4.0

- Add a macOS SDK path and user data directory while preserving the Raspberry Pi defaults.
- Add a separate macOS LaunchAgent installer; the Raspberry Pi systemd installer remains unchanged.

## 0.3.0

- Capture fresh snapshots from non-selected cameras using their own saved gain and exposure profile.
- Use a short video capture when a camera profile enables auto gain or auto exposure.
- Default cameras without a saved profile to maximum gain and auto exposure.
- Store snapshot profiles by camera serial number when available.

## 0.2.0

- Put the snapshot timeline on its own full-width row.
- Keep the selected historical image in view when new snapshots arrive.
- Add a scrollable camera thumbnail strip, showing up to five cameras at once.
- Make keyboard changes to the timeline redraw the selected frame reliably.
- Document how to install the static gallery entry page.
