#requires -Version 7
param([switch]$AfterInstall, [switch]$SpeechOnly, [switch]$StopSpeech)
$ErrorActionPreference = 'Stop'
$root = "$env:LOCALAPPDATA\Albert"
$app = "$root\app"
Set-Location -LiteralPath $app
. "$app\windows\Environment.ps1"
. "$PSScriptRoot\Database.ps1"
. "$PSScriptRoot\Models.ps1"
Set-ModelDefaults

function Listening([int]$Port) {
    $client = [Net.Sockets.TcpClient]::new()
    try { return $client.ConnectAsync('127.0.0.1', $Port).Wait(300) -and $client.Connected }
    catch { return $false }
    finally { $client.Dispose() }
}

function Start-Window($Name, $Flags) {
    $arguments = "-NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File `"$app\windows\$Name.ps1`" $Flags"
    Start-Process -FilePath "$PSHOME\pwsh.exe" -ArgumentList $arguments -WorkingDirectory $app -PassThru
}

function Voice-HeldOff {
    $edition.edition -eq 'VL-4B' -and (Test-Path -LiteralPath "$root\voice-stopped")
}

function Start-Speech {
    if ($edition.speechOnDemand) { return }
    if (!(Test-Path -LiteralPath "$root\speech-installed")) { return }
    if (Voice-HeldOff) { return }
    if ((Listening 10300) -or (Listening 10200)) { return }
    Start-Window 'Start-Voice' '-Fast' | Out-Null
}

function Stop-SpeechServers {
    $needles = @('windows_services.py', 'wyoming_faster_whisper', 'wyoming_kokoro', 'windows_kokoro', 'Start-Voice.ps1')
    $voice = @(Get-CimInstance Win32_Process | Where-Object {
        $cmd = $_.CommandLine
        $cmd -and ($needles | Where-Object { $cmd.Contains($_) })
    })
    foreach ($proc in $voice) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 1
}

if ($StopSpeech) {
    Stop-SpeechServers
    if ($edition.edition -eq 'VL-4B') {
        New-Item -ItemType File -Path "$root\voice-stopped" -Force | Out-Null
    }
    return
}

if ($SpeechOnly) {
    if (!(Test-Path -LiteralPath "$root\speech-installed")) {
        Write-Warning 'Voice is not installed. Complete full setup first.'
        Read-Host 'Press Enter to close'
        return
    }
    Remove-Item -LiteralPath "$root\voice-stopped" -Force -ErrorAction SilentlyContinue
    if (!(Listening 10300) -and !(Listening 10200)) {
        & "$app\windows\Start-Voice.ps1" -Fast
    }
    return
}
if (Listening 5001) {
    # A full-setup rerun can find the Albert started by the previous run.
    # Do not start a second copy. Still start voice when speech is installed
    # and voice is not already running, then finish setup successfully.
    if (!$AfterInstall) {
        throw 'Port 5001 is occupied. Check the running instance before starting another Albert.'
    }
    $url = 'http://127.0.0.1:5001/'
    try { $response = Invoke-WebRequest $url -TimeoutSec 15 }
    catch { throw 'Port 5001 is occupied. Check the running instance before starting another Albert.' }
    if ($response.Content -notmatch '<title>Hippocampus</title>') {
        throw 'Unexpected response on port 5001.'
    }
    Start-Speech
    Start-Process $url
    Start-Process "$env:WINDIR\System32\notepad.exe" -ArgumentList "`"$root\Next steps.txt`""
    return
}
if (!(Test-Path -LiteralPath $ready)) { throw "Database setup incomplete. Run AlbertSetup$($edition.edition).exe again." }
Start-Database
Check-Database
if (Test-Path -LiteralPath $ollama) {
    try { Start-LocalOllama } catch { Write-Warning $_ }
}
$deferSpeech = $AfterInstall -and $edition.edition -eq 'VL-4B'
if (!$deferSpeech) { Start-Speech }
$server = Start-Window 'Start-Albert' '-NoBrowser'
$url = 'http://127.0.0.1:5001/'
for ($i = 0; $i -lt 120; $i++) {
    Start-Sleep -Seconds 1
    if ($server.HasExited) { throw 'Albert exited before startup completed. Check the server console.' }
    if (Listening 5001) {
        $response = Invoke-WebRequest $url -TimeoutSec 15
        if ($response.Content -notmatch '<title>Hippocampus</title>') { throw 'Unexpected response on port 5001.' }
        Start-Process $url
        if ($deferSpeech) {
            try { Start-Speech } catch { Write-Warning "Voice did not start: $($_.Exception.Message)" }
        }
        if ($AfterInstall) {
            Start-Process "$env:WINDIR\System32\notepad.exe" -ArgumentList "`"$root\Next steps.txt`""
        }
        return
    }
}
throw 'Albert did not answer within two minutes. Check the server window before retrying.'
