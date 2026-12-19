#!/usr/bin/env bash
# Log in through the headed login container on a Linux desktop with X11/XWayland.
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ -z "${DISPLAY:-}" ]]; then
  echo "DISPLAY is not set. This container needs an X11/XWayland display." >&2
  echo "On a Linux desktop, start XWayland or log in on the host instead." >&2
  exit 1
fi

if command -v xhost >/dev/null 2>&1; then
  if ! xhost +local:docker >/dev/null 2>&1; then
    echo "Warning: could not run 'xhost +local:docker'." >&2
    echo "If the browser fails with a permissions error, try 'xhost +local:'" >&2
    echo "(less restrictive) or use scripts/login-host.sh." >&2
  fi
fi

exec docker compose --profile tools run --rm login