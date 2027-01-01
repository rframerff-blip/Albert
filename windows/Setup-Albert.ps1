#requires -Version 7.0
# Source setup only. No packaging, live configuration, service or database changes.
[CmdletBinding()]
param([switch] $WithOCR, [switch] $WithVoice)
$ErrorActionPreference = 'Stop'
if (!$IsWindows) { throw 'Run this installer on Windows x64, not Linux or WSL.' }
$env:PYTHONUTF8 = '1'
$check = "import sys,sysconfig; sys.exit(0 if sys.version_info[:2] == (3,12) and sysconfig.get_platform() == 'win-amd64' else 1)"
& py -3.12 -B -c $check
if ($LASTEXITCODE) { throw 'Install CPython 3.12 x64 with the Windows py launcher.' }

function Install-Environment([string]$Directory, [string]$Requirements) {
    $python = Join-Path $Directory 'Scripts\python.exe'
    if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
        if (Test-Path -LiteralPath $Directory) {
            throw "Not a Windows virtual environment: $Directory. Choose a clean location."
        }
        & py -3.12 -m venv $Directory
        if ($LASTEXITCODE) { throw "Cannot create $Directory" }
    }
    & $python -B -c $check
    if ($LASTEXITCODE) { throw "Expected a Python 3.12 x64 environment in $Directory." }
    & $python -m pip install --upgrade pip
    if ($LASTEXITCODE) { throw "Cannot update pip in $Directory" }
    & $python -m pip install -r (Join-Path $PSScriptRoot $Requirements)
    if ($LASTEXITCODE) { throw "Cannot install $Requirements" }
    & $python -m pip check
    if ($LASTEXITCODE) { throw "Conflicting dependencies in $Directory" }
}

Install-Environment (Join-Path $PSScriptRoot '..\.venv-win') 'requirements.txt'
if ($WithOCR) { Install-Environment (Join-Path $HOME 'paddle-env') 'requirements-paddle.txt' }
if ($WithVoice) { & "$PSScriptRoot\Setup-Voice.ps1" }
Write-Host 'Source environment ready. Follow windows\DATABASE.md before starting Albert.'
