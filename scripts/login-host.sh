#!/usr/bin/env bash
# Log in on a Linux host with a normal headed browser (no container/X11 needed).
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-login.txt
python -m pip install -e .
python -m playwright install chromium

mkdir -p config
python -m image_canon login --auth-file config/auth.json
chmod 600 config/auth.json

echo "Saved config/auth.json. Copy it to the Linux device and keep it private."