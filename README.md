# image.canon Docker downloader

A small self-hosted tool that logs into image.canon, pages through the items in
your account, and downloads new photos/videos to a Linux host. It runs as a
Docker container and can sync on an interval or once on demand.

> **Unofficial use.** image.canon does not publish a public download API for
> this. This project reconstructs the flow used by the official web app
> (Canon ID token -> temporary AWS credentials -> SigV4-signed API requests).
> It is not affiliated with or endorsed by Canon. Canon can change endpoints,
> auth, or terms at any time. Use your own account and respect image.canon's
> terms and retention policy (originals are commonly retained for ~30 days).

## What it does

- Interactive login with a real browser, including MFA/passkeys.
- Refreshes the Canon ID token and temporary AWS credentials before they expire.
- Lists account items with `getFileList`, following pagination.
- Downloads originals when available. Use `sync --previews` to include previews.
- Skips files already present in `manifest.json` (content-id based), with
  size verification.
- Supports resumed partial downloads, retries, bounded concurrency, and a dry
  run.
- Stores files as `<contentId>.<ext>`, with optional date subfolders, and writes
  an atomic manifest.

## Requirements

- Linux host (or any Docker host) with Docker Engine + Compose v2.
- A Canon ID account with items uploaded to image.canon.
- A browser session for the one-time login. Canon ID may require MFA or a
  passkey; the login command opens a real Chromium window for that reason.
- Enough disk space for the originals you want to keep.

## Quick start

```bash
cd image-canon-docker
mkdir -p config downloads
cp .env.example .env          # optional, for interval/concurrency
```

### 1. Log in once

Use a Linux desktop with X11/XWayland. The login container needs access to the
display; the compose file now passes `DISPLAY` and mounts `/tmp/.X11-unix`
automatically. If X access control blocks the container, allow Docker:

```bash
xhost +local:docker
docker compose --profile tools build login
docker compose --profile tools run --rm login
```

Or use the wrapper, which runs the `xhost` step and compose command:

```bash
scripts/login.sh
```

A Chromium window opens. Complete sign-in, including any MFA. When the app
loads, the container writes `config/auth.json` (mode `600`).

### Windows / no X server

The login container is Linux and cannot open a native Windows window. If
`DISPLAY` is unset, it now fails with that message instead of a raw Playwright
crash. Log in on the Windows host with a normal browser, then copy
`config/auth.json` to the Linux device (or mount it into the sync container):

```powershell
cd image-canon-docker
powershell -ExecutionPolicy Bypass -File scripts/login-host.ps1
```

The script creates a local virtualenv, installs Playwright/Chromium, and opens
a headed browser. It writes `config/auth.json`; keep that file private.

On a Linux machine, you can also log in on the host with a normal browser and
copy the resulting `auth.json` into `config/`:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-login.txt
python -m playwright install chromium
python -m image_canon login --auth-file config/auth.json
chmod 600 config/auth.json
```

`login --headless` only works if the browser already has a valid Canon ID
session; a fresh account with MFA normally needs the visible browser.

### Headless deploy (pre-auth)

The sync daemon itself is headless: it only needs the auth file/token and the
download directory. The initial login is the one step that normally needs a
human and a browser (MFA/passkeys). Do that once on a machine with a display
(or on the Windows host with `scripts/login-host.ps1`), then move the auth
material to the headless Linux device.

Recommended: mount the auth file and let the container refresh it.
The `config/` mount must be writable by the container UID (1000 by default);
keep only `auth.json` there and restrict permissions.

```bash
# on the Linux device, with config/auth.json present and writable by UID 1000
docker compose up -d
```

Optional: inject the auth through the environment instead of a mounted file.
This is convenient for secret managers, but environment variables can appear in
`docker inspect` and process listings. Prefer a mounted file or Docker secret
when you can.

```bash
# Linux/macOS: writes auth.env (mode 600) with AUTH_JSON_B64
scripts/export-auth-env.sh config/auth.json

docker compose --env-file auth.env up -d --build
```

Windows PowerShell equivalent:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\export-auth-env.ps1
docker compose --env-file auth.env up -d --build
```

The sync service passes `AUTH_JSON_B64` to the container. If `/config/auth.json`
does not exist, the CLI writes it to `/tmp/image-canon-auth.json` inside the
container; on restart the env is injected again. If `/config/auth.json` exists,
it takes precedence over the env value.

A fully headless *initial* login is not reliable for a fresh Canon ID account
with MFA/passkeys. If you already have a logged-in browser session/cookies,
`login --headless` may be able to reuse it, but do not depend on it. If Canon
offers a device/OAuth flow for your account, that would be the better
automation path; this tool currently uses the web client's callback flow.

### 2. Start the daemon

Make sure the auth file/env is in place first; otherwise the container exits
(with up to three restarts) with an authentication error.

```bash
docker compose up -d --build
docker compose logs -f sync
```

Use `--build` after code/Dockerfile changes; `up` alone can reuse a stale image.

Check a bounded first pass (5 items) before letting the daemon run:

```bash
docker compose run --rm sync sync --once --max-items 5
```

`--max-items` limits how many items are processed in that pass. The full
`sync --once` downloads everything and can be large; use it once you trust the
first pass.

The default interval is one hour. Override it with `.env`:

```ini
SYNC_INTERVAL_SECONDS=1800
IMAGE_CANON_CONCURRENCY=4
```

Useful commands:

```bash
docker compose exec sync image-canon-sync status
docker compose exec sync image-canon-sync sync --once --dry-run
docker compose --profile tools run --rm login          # re-login, if the token expires
```

If login becomes invalid (token revocation, long outage), re-run the login
command and restart the daemon:

```bash
docker compose --profile tools run --rm login
docker compose restart sync
```

## Configuration

| Setting | Default | Notes |
| --- | --- | --- |
| `SYNC_INTERVAL_SECONDS` | `3600` | Daemon interval; `--once` ignores it. |
| `IMAGE_CANON_CONCURRENCY` | `4` | Parallel downloads (capped at 8). |
| `IMAGE_CANON_SUBFOLDERS` / `sync --subfolders` | `off` | Date subfolders for new files; see below. |
| `AUTH_FILE` / `--auth-file` | `/config/auth.json` in Compose, `./config/auth.json` locally | Contains tokens; keep private. |
| `DOWNLOAD_DIR` / `--download-dir` | `/downloads` in Compose, `./downloads` locally | Bind-mount to back this up. |
| `IMAGE_CANON_API_BASE` | `https://prd-fe-api.ihub.image.canon` | Override only for testing. |

### Date subfolders

Folders are created inside the download directory, using the date each item was
shot. An item shot on 2026-12-30 goes to:

| Rule | Folder | Canon software equivalent |
| --- | --- | --- |
| `off` | (none) | Off |
| `date` | `2026-12-30/` | Date Shot |
| `year-month` | `2026/12/` | Year Shot\Month Shot |
| `year-month-date` | `2026/12/2026-12-30/` | Year Shot\Month Shot\Date Shot |
| `year-date` | `2026/2026-12-30/` | Year Shot\Date Shot |
| `year` | `2026/` | (none) |

Earlier versions always used `year-month`; set that to keep the old layout.
Changing the rule affects new downloads only; existing files are not moved or
downloaded again. An item with no readable shot date is filed under the date it
was downloaded.

The container runs as UID/GID `1000`. If your host uses a different UID for
`downloads/` or `config/`, either adjust the UID in the Dockerfile or set the
container user, e.g.:

```yaml
services:
  sync:
    user: "1000:1000"
```

## How it works

The official web app performs these steps:

1. Canon ID returns an ID token (JWT) to `/logincallback`.
2. The app calls AWS STS `AssumeRoleWithWebIdentity` with that token and a
   frontend role, getting temporary access key/secret/session token.
3. API Gateway requests are SigV4-signed with those credentials. The ID token
   is sent in the `userid` header; the bucket region is sent in
   `X-Ihub-User-Region`.
4. `getFileList` returns flat items (`imageId`, `sourceDevice`, `datePath`,
   `extName`, `analysisStatus`). The client builds the S3 key
   `sourceDevice/datePath/imageId.ext`, chooses the bucket zone from the bucket
   info (`expand_original` for analyzed, `original` for none, `extra_large`
   preview while analyzing), and presigns an S3 GET URL with the temporary AWS
   credentials.
5. The app refreshes the ID token via `refreshTokenWeb` and repeats STS when
   needed.

This tool implements the same flow in Python, including SigV4 and the token
refresh path. It does not use a headless browser during normal sync; only the
one-time login uses Playwright.

## Test suite

The repo includes a mock image.canon API and tests for paging, deduplication,
original-vs-preview selection, presigned key/zone selection, flat-item handling,
bucket-region handling, expired-token refresh/HTTP 423, dry runs, and token
refresh. The SigV4 signer is cross-checked against Botocore.

Live check: JPG and CR3 originals download through `expand_original`, and a
rerun skips files already in the manifest. Packaging also verified that an
expired live ID token is refreshed before the next request and the following
item downloads.

```bash
docker build --target test -t image-canon-test .
docker run --rm image-canon-test
```

Locally (optional):

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e .[test]
pytest -q
```

Build the other targets:

```bash
docker build --target runtime -t image-canon-runtime:local .
docker build --target login -t image-canon-login:local .
```

Optional runtime smoke tests (mock API, dummy credentials):

```bash
docker run --rm --entrypoint python -v "$PWD/tests:/app/tests:ro" image-canon-runtime:local \
  /app/tests/integration_smoke.py
docker run --rm --entrypoint python -v "$PWD/tests:/app/tests:ro" image-canon-runtime:local \
  /app/tests/integration_env_smoke.py
```

GitHub Actions runs the Python tests and builds the test/runtime/login images on
pushes and pull requests.

## Important limitations

- **Unofficial and brittle.** Endpoint names, request shapes, and auth may
  change. If downloads stop after a Canon update, start by checking logs and
  re-running login. A `401/403` usually means re-login; a `404/400` on
  `getFileList` may mean the API shape changed.
- **No camera upload.** This only downloads what is already in image.canon.
  It does not pair a camera or push photos to the cloud.
- **Retention.** image.canon may delete originals after its retention window.
  Run the daemon regularly and back up `downloads/` if the files matter.
- **Originals vs previews.** Originals are the default. To back up previews on demand,
  run `docker compose run --rm sync sync --once --previews`. Previews have separate
  manifest entries. A legacy preview stays on disk when the original becomes available.
  The sync summary reports items offered without an original as `pending_originals`.
- **Videos** can be very large. `--concurrency` and disk space matter; the
  downloader resumes `.part` files when the server supports ranges.
- **No album/date filters in v0.1** — it syncs the account listing. Filtering
  can be added later.
- **No deletion or pruning.** Deleted cloud items remain locally until you
  remove them.

## Security

- `config/auth.json` contains live tokens. Keep it `chmod 600`, keep it out of
  git, and do not share it. The `.dockerignore` excludes it from images.
- See [SECURITY.md](SECURITY.md) for vulnerability reporting and credential
  handling.
- Download URLs may be presigned and are short-lived. The tool logs content
  IDs and filenames, not full URLs; debug mode suppresses urllib3/botocore
  logs that can print presigned URLs or temporary session tokens.
- The sync container mounts `config/` (the auth file, writable so tokens can
  refresh) and `downloads/`. It does not mount the Docker socket or your home
  directory. Keep only `auth.json` in `config/` and restrict its permissions.
- Re-login if your Canon ID account is compromised. Tokens are credentials.

## Troubleshooting

- **Login window does not appear / `DISPLAY` is not set.**
  `Looks like you launched a headed browser without having a XServer running`
  means the Linux container has no X display. On a Linux desktop, ensure X11/
  XWayland is running, run `xhost +local:docker`, and use
  `docker compose --profile tools run --rm login` (the compose file passes
  `DISPLAY` and mounts `/tmp/.X11-unix`). On Windows, the container cannot
  show a window; run `scripts/login-host.ps1` on the host or log in on the
  Linux device. `--headless` only works with an existing SSO session.
- **`BrowserType.launch` failed.** The login image installs Chromium and system
  dependencies; rebuild with `docker compose --profile tools build --no-cache
  login`. If the error mentions X11/DISPLAY, it is the display problem above,
  not a missing browser.
- **Auth file not found.** Run login first, or pass `--auth-file`. In Compose,
  check that `config/auth.json` exists and is writable by UID 1000, or inject
  `AUTH_JSON_B64` with `--env-file auth.env`.
- **Container exits 2 with `the following arguments are required: command`.**
  It was started without a CLI subcommand, usually a stale image. The sync
  service now pins `command: ["sync"]`; rebuild with `docker compose up -d
  --build`. For a single pass, use `docker compose run --rm sync sync --once`.
- **`Authentication failed` / repeated `401` or `423`.** The CLI refreshes an
  expired or near-expiry ID token before a pass and treats `423` as a
  stale-token signal. If refresh still fails (revoked session, missing browser
  cookies, or a bad nonce), re-login. A manual `--once` after a long gap also
  refreshes before the first request.
- **Permission denied writing downloads.** Ensure the container UID (`1000` by
  default) can write the bind mount, or adjust `user:`/ownership.
- **HTTP 503.** The client signs with the API Gateway region (`eu-west-1`) and
  sends the bucket region code in `X-Ihub-User-Region`; an earlier mismatch
  caused persistent 503s. If it persists, check the bucket/region in the logs
  and re-login; transient gateway 503s can occur, and the client retries
  briefly.
- **A file is missing from the manifest but exists on disk.** Delete the stale
  `.part` file and run `sync --once`; or add it to the manifest manually.

## License

MIT — see [LICENSE](LICENSE).

## Layout

```
image-canon-docker/
  .github/workflows/ci.yml  CI: pytest + Docker target builds
  image_canon/
    auth.py        auth file, refresh, JWT helpers
    api.py         API client, STS, SigV4 requests, presigned downloads
    sigv4.py       minimal SigV4 signer
    downloader.py  pagination, dedupe, downloads, manifest
    login.py       Playwright interactive login
    cli.py         sync/status/login commands
  tests/           mock API + pytest suite (flat item, region regression)
  Dockerfile       runtime/login/test targets
  docker-compose.yml
  scripts/         login wrappers and auth.env exporter
  config/          auth.json lives here (private, gitignored)
  downloads/       downloaded media (gitignored)
  LICENSE          MIT license
  SECURITY.md      vulnerability reporting
```