# Log in on the Windows host with a normal headed browser.
# The Linux login container cannot open a Windows window.
$ErrorActionPreference = "Stop"

$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    $python = Get-Command py -ErrorAction SilentlyContinue
}
if (-not $python) {
    throw "Python 3 was not found on PATH. Install Python or add it to PATH."
}

if (-not (Test-Path ".venv")) {
    & $python.Source -m venv .venv
}

$venvPython = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    throw "Virtualenv Python not found: $venvPython"
}

& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r requirements-login.txt
& $venvPython -m pip install -e .
& $venvPython -m playwright install chromium

New-Item -ItemType Directory -Force -Path config | Out-Null
& $venvPython -m image_canon login --auth-file config/auth.json

Write-Host "`nSaved config/auth.json. Copy it to the Linux device and keep it private."
Write-Host "For a headless container, you can create an env file with:"
Write-Host "  powershell -ExecutionPolicy Bypass -File scripts\export-auth-env.ps1"
Write-Host "Then start the sync service with: docker compose --env-file auth.env up -d --build"