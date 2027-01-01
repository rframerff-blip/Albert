#requires -Version 7.0
<#
.SYNOPSIS
Run Albert's loopback Wyoming servers in this terminal. Ctrl+C stops them.
.DESCRIPTION
Run Setup-Voice.ps1 once first. The first start downloads Whisper (~1.5 GB);
the first synthesis may also download voice and spaCy data. Leave this open
and run the main Albert application separately. Check /api/voice/health and
open /voice on http://127.0.0.1:5001. Loopback clients need no token.
Defaults: STT 10300, TTS 10200, optional fast STT 10301. Change ports with
ALBERT_STT_PORT, ALBERT_TTS_PORT and ALBERT_STT_FAST_PORT respectively.

Alternatively run `python .\voice_client.py` from the main app environment
with wyoming, sounddevice, numpy, pysilero-vad and httpx. Enable microphone
access for desktop apps in Windows Settings. A wake model is optional
(openwakeword and onnxruntime, --wake-model <path-to-onnx>). Speaker enrollment
requires the WeSpeaker VoxCeleb ResNet34-LM ONNX model at ALBERT_SPK_MODEL
or ~/voice/models/wespeaker_voxceleb_resnet34_LM.onnx. Neither is installed here.

Optional: in the main app's Python environment (with psycopg and the database
configured), run `python .\voice\vocab_bias.py` and restart this script.
Keep ~/voice/vocab.env private: it contains database-derived words, which
also appear in Whisper's local process arguments. Set ALBERT_STT_PROMPT
to override the file. ALBERT_VOICE and ALBERT_TTS_SPEED override bm_george
and 1.15. Set the same voice and ports for the main app.
.PARAMETER Fast
Also start the small base.en "do it" detector for the browser's /api/voice/peek.
.EXAMPLE
pwsh -NoProfile -File .\windows\Start-Voice.ps1 -Fast
#>
[CmdletBinding()]
param([switch]$Fast)
$ErrorActionPreference = 'Stop'
if (-not $IsWindows) { throw 'For Linux use the units in voice/systemd.' }
$python = Join-Path $env:USERPROFILE 'voice\venvs\stt\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Run windows\Setup-Voice.ps1 first.' }
$options = @()
if ($Fast) { $options += '--fast' }
$log = Join-Path $env:LOCALAPPDATA 'Albert\voice-start.log'
$status = Join-Path $env:LOCALAPPDATA 'Albert\voice-start.status'
Set-Content -LiteralPath $status -Value 'starting'
"$(Get-Date -Format o) voice start" | Set-Content -LiteralPath $log
try {
    & $python -B (Join-Path $PSScriptRoot '..\voice\windows_services.py') @options 2>&1 | ForEach-Object {
        $line = "$_"
        Add-Content -LiteralPath $log -Value $line
        $line
    }
    if ($LASTEXITCODE) { throw "Voice servers stopped with exit code $LASTEXITCODE." }
    Set-Content -LiteralPath $status -Value 'stopped'
} catch {
    Add-Content -LiteralPath $log -Value $_.Exception.Message
    Set-Content -LiteralPath $status -Value 'failed'
    throw
}
