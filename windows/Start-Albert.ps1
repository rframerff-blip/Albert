#requires -Version 7.0
[CmdletBinding()]
param([switch] $NoBrowser)
$ErrorActionPreference = 'Stop'
Push-Location
try {
    . "$PSScriptRoot\Environment.ps1"
    # Use this edition's models and database settings even when started directly
    # (not via the desktop shortcut's Launch.ps1). Explicit settings, including
    # ALBERT_MODEL, still win.
    $modelsScript = "$PSScriptRoot\installer\Models.ps1"
    if ((Test-Path -LiteralPath $modelsScript) -and (Test-Path -LiteralPath "$PSScriptRoot\installer\edition.json")) {
        if (!$root) { $root = "$env:LOCALAPPDATA\Albert" }
        . $modelsScript
        Set-ModelDefaults
    }
    # Same private database settings as Launch.ps1 (port 55432, password file,
    # database names). Start it if it is not running, as Launch.ps1 does.
    $databaseScript = "$PSScriptRoot\installer\Database.ps1"
    if ((Test-Path -LiteralPath $databaseScript) -and (Test-Path -LiteralPath "$env:LOCALAPPDATA\Albert\database\initialized")) {
        if (!$root) { $root = "$env:LOCALAPPDATA\Albert" }
        . $databaseScript
        Start-Database
    }
    # Restore the tailnet-only Tailscale route that lets the phone open the
    # llama.cpp chat (TCP 8080 -> 127.0.0.1:8080) if it went missing.
    $tailscaleScript = "$PSScriptRoot\installer\Tailscale.ps1"
    if (Test-Path -LiteralPath $tailscaleScript) {
        try {
            . $tailscaleScript
            $llamaPhone = Set-AlbertLlamaPhoneAccess
            if (!$llamaPhone.Ok) { Write-Warning $llamaPhone.Message }
        } catch {
            Write-Warning "llama.cpp phone access was not restored: $_"
        }
    }
    $options = @()
    if (!$NoBrowser) { $options += '--open-browser' }
    & $env:ALBERT_PYTHON -B .\albert_windows.py @options
    if ($LASTEXITCODE) { throw "Albert exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
