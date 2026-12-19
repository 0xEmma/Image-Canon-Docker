#!/usr/bin/env bash
# Write a Docker Compose env file containing AUTH_JSON_B64 from an auth.json.
# The value is base64 so it is safe on one line in an env file.
set -euo pipefail
cd "$(dirname "$0")/.."

auth_file="${1:-config/auth.json}"
out="${2:-auth.env}"

if [[ ! -f "$auth_file" ]]; then
  echo "Auth file not found: $auth_file" >&2
  echo "Log in first (scripts/login-host.sh or the Linux login container)." >&2
  exit 1
fi

b64="$(base64 "$auth_file" | tr -d '\n')"
umask 077
printf 'AUTH_JSON_B64=%s\n' "$b64" > "$out"
chmod 600 "$out"

echo "Wrote $out. Start the headless sync with:"
echo "  docker compose --env-file $out up -d --build"
echo "WARNING: env vars can be visible in 'docker inspect'; prefer mounting auth.json or using a Docker secret when possible."