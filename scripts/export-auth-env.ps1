# Write a Docker Compose env file containing AUTH_JSON_B64 from auth.json.
param(
    [string]$AuthFile = "config/auth.json",
    [string]$Out = "auth.env"
)

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

if (-not (Test-Path $AuthFile)) {
    throw "Auth file not found: $AuthFile. Log in first with scripts/login-host.ps1."
}

$json = Get-Content -Raw -Encoding UTF8 $AuthFile
$b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))
"AUTH_JSON_B64=" + $b64 | Set-Content -Path $Out -NoNewline -Encoding ASCII

# Restrict the env file to the current user where possible.
icacls $Out /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null

Write-Host "Wrote $Out. Start the headless sync with:"
Write-Host "  docker compose --env-file $Out up -d --build"
Write-Host "WARNING: env vars can be visible in 'docker inspect'; prefer mounting auth.json or using a Docker secret when possible."