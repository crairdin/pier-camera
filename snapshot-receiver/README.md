# Optional Snapshot Receiver

This service accepts JPEG snapshots from Pier Camera, writes them to a
web-accessible directory, prunes old images, and creates an index for the
included sample gallery. Run it on a separate server with Python 3. It is
optional; Pier Camera's live preview and local recordings do not depend on it.

## Upload API

```text
POST http://<receiver-tailnet-ip>:8090/v1/snapshots/{camera_key}
```

Headers:

- `Authorization: Bearer <token>`
- `Content-Type: image/jpeg`
- `X-Captured-At: <ISO 8601 UTC timestamp>`
- `X-Camera-Name: <camera display name>`
- `X-Camera-Model: <camera model>`

The body is the raw JPEG data. The camera name, model, and capture-time
headers are optional to the receiver. Accepted images are written atomically
under `astro-snapshots/{camera_key}/`; files older than the configured
retention period are removed. `GET /v1/snapshots` returns the JSON index.

The receiver's `PI_SNAPSHOT_BIND` setting controls its listening interface.
Use a Tailnet address for direct access over Tailscale, or loopback when a local
reverse proxy forwards requests. Do not expose the upload endpoint directly to
the public internet. A separate static web server can publish the generated
`astro-snapshots` directory and sample gallery if public viewing is desired.

## Configuration

Set these environment variables in a private service environment file:

- `PI_SNAPSHOT_TOKEN`: required bearer token; use a unique random value.
- `PI_SNAPSHOT_BIND`: interface address; defaults to `127.0.0.1`.
- `PI_SNAPSHOT_PORT`: listener port; defaults to `8090`.
- `PI_SNAPSHOT_WEB_ROOT`: root of the static site; defaults to
  `/srv/www/astro-site`.
- `PI_SNAPSHOT_RETENTION_SECONDS`: retention duration; defaults to 86400
  (24 hours).

Install the service under a dedicated user or user service, ensure that user
can write to `$PI_SNAPSHOT_WEB_ROOT/astro-snapshots`, and adapt the sample
systemd unit paths to the host. Configure the static web server separately to
serve that directory. The receiver does not configure DNS, TLS, reverse proxy,
firewall, or public access rules.

The gallery expects to be served from the `astro-snapshots/` path. Adjust its
static-site route if another URL layout is used. Copy `gallery.html` to that
path as `index.html`, along with `gallery.css` and `gallery.js`.

The gallery shows up to five camera thumbnails at once; the arrows scroll
through additional cameras. Set `THUMBNAILS_VISIBLE` in `gallery.js` and the
matching `repeat(...)` value in `gallery.css` together if a different limit is
needed.
