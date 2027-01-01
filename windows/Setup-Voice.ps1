#requires -Version 7.0
<#
.SYNOPSIS
Install Albert's local CPU speech servers. Run as the user who will run Albert.
.DESCRIPTION
Requires the Python launcher (py) with CPython 3.12 x64, the Microsoft Visual
C++ 2015-2022 x64 runtime, and internet access to PyPI, PyTorch and Hugging Face.
Install eSpeak NG x64 for Kokoro's phoneme fallback. For a custom install set
PHONEMIZER_ESPEAK_LIBRARY to the full path of libespeak-ng.dll before starting.
Only the two service venvs under the Windows profile are modified. Install the
main application and its voice client dependencies separately.
.EXAMPLE
pwsh -NoProfile -File .\windows\Setup-Voice.ps1
pwsh -NoProfile -File .\windows\Start-Voice.ps1 -Fast
#>
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
if (-not $IsWindows) { throw 'For Linux use voice/setup_voice.sh.' }

$check = "import platform, sys; sys.exit(0 if sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32 and platform.machine().lower() == 'amd64' else 1)"
& py -3.12 -c $check
if ($LASTEXITCODE) { throw 'Install Python 3.12 x64 with the py launcher.' }
$root = Join-Path $env:USERPROFILE 'voice'
$kokoro = Join-Path $root 'models\kokoro'
foreach ($dir in 'venvs', 'models\whisper', 'models\kokoro', 'logs') {
    [void][IO.Directory]::CreateDirectory((Join-Path $root $dir))
}

function Install-PackageSet([string]$Python, [string[]]$Packages) {
    & $Python -m pip install @Packages
    if ($LASTEXITCODE) { throw "pip failed in $Python installing $Packages" }
}
foreach ($name in 'stt', 'tts') {
    $venv = Join-Path $root "venvs\$name"
    $python = Join-Path $venv 'Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        & py -3.12 -m venv $venv
        if ($LASTEXITCODE) { throw "Could not create $venv" }
    }
    & $python -c $check
    if ($LASTEXITCODE) { throw "Move the incompatible $venv aside and re-run setup (requires Python 3.12 x64)." }
    Install-PackageSet $python @('--upgrade', 'pip')
    if ($name -eq 'stt') {
        Install-PackageSet $python @('wyoming-faster-whisper')
    } else {
        # Torch 2.16 removed torch.jit.script, which Kokoro's spaCy loader needs.
        # Pin 2.15.0+cpu, the newest version that still has it, and put it back
        # after Kokoro in case that install replaces it.
        Install-PackageSet $python @('torch==2.15.0+cpu', '--index-url', 'https://download.pytorch.org/whl/cpu')
        Install-PackageSet $python @('wyoming-kokoro-torch')
        Install-PackageSet $python @('torch==2.15.0+cpu', '--index-url', 'https://download.pytorch.org/whl/cpu')
    }
}

# The server fetches individual voices but needs these two files up front.
foreach ($name in 'kokoro-v1_0.pth', 'config.json') {
    $file = Join-Path $kokoro $name
    if ((Test-Path -LiteralPath $file -PathType Leaf) -and (Get-Item -LiteralPath $file).Length) { continue }
    $temp = "$file.$PID.part"
    try {
        Invoke-WebRequest "https://huggingface.co/hexgrad/Kokoro-82M/resolve/main/$name" -OutFile $temp
        if (-not (Get-Item -LiteralPath $temp).Length) { throw "Empty download for $name" }
        Move-Item -LiteralPath $temp -Destination $file -Force
    } finally {
        Remove-Item -LiteralPath $temp -ErrorAction SilentlyContinue
    }
}
Write-Host "Speech installed in $root. Start with pwsh -NoProfile -File .\windows\Start-Voice.ps1"
Write-Host 'First use downloads Whisper model(s), the Kokoro voice and spaCy language data.'
