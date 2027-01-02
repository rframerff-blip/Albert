#requires -Version 7
param([switch]$Core, [switch]$Full, [switch]$Check)
$ErrorActionPreference = 'Stop'
$source = (Get-Item -LiteralPath "$PSScriptRoot\..\..").FullName
$root = "$env:LOCALAPPDATA\Albert"
$app = "$root\app"
if ($Check) {
    . "$PSScriptRoot\Models.ps1"
    $expected = @{'35B'='qwen3.6:35b'; 'V1-8'='qwen3-vl:8b'; 'VL-4B'='qwen3-vl:4b'}[$edition.edition]
    $helper = if ($edition.edition -eq 'VL-4B') { 'qwen2.5:1.5b' } else { 'qwen2.5:latest' }
    if (!$expected -or ($installModels -join ',') -cne "$helper,$expected") {
        throw 'Unexpected model selection in installer.'
    }
    if ($edition.edition -ne '35B' -and !$edition.warning) { throw 'Missing performance warning.' }
    $env:ALBERT_MODEL = $env:VISION_MODEL = $null
    $env:ALBERT_INTENT_MODEL = $env:ALBERT_EXTRACTION_MODEL = $null
    Set-ModelDefaults
    if ($env:ALBERT_MODEL -cne $expected -or $env:VISION_MODEL -cne $expected -or
        $env:ALBERT_INTENT_MODEL -cne $helper -or $env:ALBERT_EXTRACTION_MODEL -cne $helper) {
        throw 'Model defaults do not match this edition.'
    }
    Write-Host "Verified chat and vision: $expected; intent and extraction: $helper"
    foreach ($script in Get-ChildItem -LiteralPath $source -Recurse -Filter '*.ps1') {
        $errors = $null
        $null = [Management.Automation.Language.Parser]::ParseFile($script.FullName, [ref]$null, [ref]$errors)
        if ($errors) { throw "$($script.Name): $errors" }
    }
    foreach ($line in Get-Content -LiteralPath "$source\windows\initialize.sql") {
        if ($line -match '^\\ir (.*)$' -and !(Test-Path -LiteralPath "$source\windows\$($Matches[1])")) {
            throw "Missing database input: $line"
        }
    }
    . "$PSScriptRoot\Tailscale.ps1"
    $expectedPort = @{'35B'=443; 'V1-8'=8443; 'VL-4B'=10000}[$edition.edition]
    if ((Get-AlbertServePort $edition.edition) -ne $expectedPort) { throw 'Unexpected Tailscale port for this edition.' }
    Write-Host "Verified Tailscale phone port: $expectedPort"
    Write-Host 'PowerShell parsing and database input checks passed.'
    exit 0
}

$warnings = [Collections.Generic.List[string]]::new()
function Add-Component([string]$Name, [scriptblock]$Install) {
    Write-Host "Setting up $Name"
    try { & $Install } catch {
        $warnings.Add("${Name}: $($_.Exception.Message)")
        Write-Warning $warnings[-1]
    }
}

function New-Shortcuts {
    $wsh = New-Object -ComObject WScript.Shell
    $programs = [Environment]::GetFolderPath('Programs')
    $menu = Join-Path $programs 'Albert'
    [void][IO.Directory]::CreateDirectory($menu)
    foreach ($folder in @($menu, [Environment]::GetFolderPath('DesktopDirectory'))) {
        if (!$folder) { continue }
        $link = $wsh.CreateShortcut("$folder\Albert.lnk")
        $link.TargetPath = "$PSHOME\pwsh.exe"
        $link.Arguments = "-NoProfile -ExecutionPolicy RemoteSigned -File `"$app\windows\installer\Launch.ps1`""
        $link.WorkingDirectory = $app
        $link.Save()
    }
    Set-Content -LiteralPath "$menu\Grok web.url" -Value "[InternetShortcut]`r`nURL=https://grok.com/" -Encoding ascii
    if ($edition.edition -eq 'VL-4B') {
        foreach ($folder in @($menu, [Environment]::GetFolderPath('DesktopDirectory'))) {
            if (!$folder) { continue }
            $speech = $wsh.CreateShortcut("$folder\Start Albert Voice.lnk")
            $speech.TargetPath = "$PSHOME\pwsh.exe"
            $speech.Arguments = "-NoProfile -ExecutionPolicy RemoteSigned -File `"$app\windows\installer\Launch.ps1`" -SpeechOnly"
            $speech.WorkingDirectory = $app
            $speech.Save()
            $stop = $wsh.CreateShortcut("$folder\Stop Albert Voice.lnk")
            $stop.TargetPath = "$PSHOME\pwsh.exe"
            $stop.Arguments = "-NoProfile -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File `"$app\windows\installer\Launch.ps1`" -StopSpeech"
            $stop.WorkingDirectory = $app
            $stop.Save()
        }
        $legacy = "$menu\Albert Voice.lnk"
        if (Test-Path -LiteralPath $legacy) {
            $old = $wsh.CreateShortcut($legacy)
            if ($old.Arguments.Contains("$app\windows\installer\Launch.ps1") -and $old.Arguments.EndsWith(' -SpeechOnly')) {
                Remove-Item -LiteralPath $legacy
            }
        }
    } elseif (Test-Path -LiteralPath "$menu\Albert Voice.lnk") {
        $old = $wsh.CreateShortcut("$menu\Albert Voice.lnk")
        if ($old.Arguments.Contains("$app\windows\installer\Launch.ps1") -and $old.Arguments.EndsWith(' -SpeechOnly')) {
            Remove-Item -LiteralPath "$menu\Albert Voice.lnk"
        }
    }
}

if (!(Test-Path -LiteralPath "$root\installer-v1")) { throw 'Run the Albert installer first.' }
[void][IO.Directory]::CreateDirectory($app)
# Only replace files in the distribution, not inboxes, corrections, persona
# learning, settings, model caches, database files or virtual environments.
$keepRules = Join-Path $app 'config\the_rules.txt'
$savedRules = if (Test-Path -LiteralPath $keepRules) { Get-Content -LiteralPath $keepRules -Raw } else { $null }
foreach ($item in Get-ChildItem -LiteralPath $source) {
    Copy-Item -LiteralPath $item.FullName -Destination $app -Recurse -Force
}
if ($null -ne $savedRules) {
    [void][IO.Directory]::CreateDirectory((Join-Path $app 'config'))
    Set-Content -LiteralPath $keepRules -Value $savedRules -Encoding utf8
}
Set-Location -LiteralPath $app
. "$app\windows\installer\Packages.ps1"
. "$app\windows\installer\Database.ps1"
. "$app\windows\installer\Models.ps1"
. "$app\windows\installer\Tailscale.ps1"
$env:PIP_NO_INPUT = '1'
$env:PYTHONUTF8 = '1'
$env:Path = "$env:WINDIR;$env:Path"
$python = "$app\.venv-win\Scripts\python.exe"
Write-Host 'Installing Albert and its Python dependencies'
& "$app\windows\Setup-Albert.ps1"
Install-Database
Write-Host 'Checking the 384-dimensional MiniLM model'
& $python -B -c 'import recall; assert recall.load_model().encode(["Albert"]).shape == (1,384)'
if ($LASTEXITCODE) { throw 'MiniLM failed to load. Check connectivity to Hugging Face and retry.' }
$seededMarker = Join-Path (Join-Path $root 'database') 'examples-seeded'
if (!(Test-Path -LiteralPath $seededMarker -PathType Leaf)) {
    Write-Host 'Seeding fictional [Example] records into fresh database (if empty)'
    & $python -B "$app\windows\seed_examples.py"
    if ($LASTEXITCODE) {
        Write-Warning 'Could not seed optional example records; continuing setup.'
    } else {
        New-Item -ItemType File -Path $seededMarker -Force | Out-Null
    }
}
New-Shortcuts
if ($Full) {
    Add-Component 'Grok Bot' {
        $keys = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
                'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
                'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
        $installed = Get-ItemProperty $keys -ErrorAction SilentlyContinue |
            Where-Object DisplayName -Like 'Grok Bot*'
        $programs = @("$env:LOCALAPPDATA\Programs", $env:ProgramFiles, ${env:ProgramFiles(x86)}) |
            Where-Object { $_ }
        $present = $programs | Where-Object {
            (Test-Path -LiteralPath "$_\Grok Bot\Grok Bot.exe") -or (Test-Path -LiteralPath "$_\sand\Grok Bot.exe")
        }
        if ($installed -or $present -or (Get-Process -Name 'Grok Bot' -ErrorAction SilentlyContinue)) {
            Write-Host 'Grok Bot is already installed; skipping its download.'
            return
        }
        # Windows x64 NSIS installer linked by https://grok.com/product/download.
        # This "stable" URL always serves the newest Grok Bot release, so its bytes
        # change with every update. Verify the Authenticode publisher, not a SHA-256.
        $setup = Get-SignedPackageFile 'https://api2.cursor.sh/updates/download/stable/win32-x64/grok-bot-cf55d121b6d17368' `
            'Anysphere, Inc.' "$root\downloads" 'GrokBot.exe'
        $process = Start-Process $setup -ArgumentList '/S' -PassThru
        $process.WaitForExit()
        if ($process.ExitCode) { throw "Grok Bot installer returned $($process.ExitCode). Use Start > Albert > Grok web." }
    }
    Add-Component 'llama.cpp' { Install-Llama }
    Add-Component 'Ollama' { Install-Ollama }
    foreach ($name in $installModels) {
        Add-Component $name { Install-Model $name }
    }
    Add-Component 'PaddleOCR' {
        Write-Host 'Setting up PaddleOCR. This can take several minutes. Setup is still working. Please wait.'
        # Setup-Albert.ps1 requires PowerShell 7. Windows PowerShell 5.1 exits
        # immediately and never creates paddle-env.
        $shell = "$PSHOME\pwsh.exe"
        $ocr = Start-Process -FilePath $shell -ArgumentList @(
            '-NoProfile', '-ExecutionPolicy', 'RemoteSigned', '-File', "`"$app\windows\Setup-Albert.ps1`"", '-WithOCR'
        ) -NoNewWindow -PassThru -WorkingDirectory (Get-Location).Path
        $null = $ocr.Handle
        while (!$ocr.HasExited) {
            Start-Sleep -Seconds 10
            if (!$ocr.HasExited) {
                Write-Host 'Still setting up PaddleOCR. Setup is still working.'
            }
        }
        $ocr.WaitForExit()
        if ($ocr.ExitCode) { throw "PaddleOCR setup failed (exit $($ocr.ExitCode))." }
        $paddle = Start-Process -FilePath "$HOME\paddle-env\Scripts\python.exe" -ArgumentList @(
            '-B', '-c', '"import pp_table; pp_table._pipeline()"'
        ) -NoNewWindow -PassThru -WorkingDirectory (Get-Location).Path
        $null = $paddle.Handle
        while (!$paddle.HasExited) {
            Start-Sleep -Seconds 10
            if (!$paddle.HasExited) {
                Write-Host 'Still setting up PaddleOCR. Setup is still working.'
            }
        }
        $paddle.WaitForExit()
        if ($paddle.ExitCode) { throw 'PaddleOCR pipeline or model download failed.' }
    }
    Add-Component 'Speaker model' { Install-Speaker }
    Add-Component 'Whisper and Kokoro' {
        Write-Host 'Installing Whisper and Kokoro. This can take several minutes. Setup is still working. Please wait.'
        # Setup-Voice.ps1 requires PowerShell 7. Windows PowerShell 5.1 exits
        # immediately, and the marker must not be written unless setup succeeds.
        $shell = "$PSHOME\pwsh.exe"
        $voice = Start-Process -FilePath $shell -ArgumentList @(
            '-NoProfile', '-ExecutionPolicy', 'RemoteSigned', '-File', "`"$app\windows\Setup-Voice.ps1`""
        ) -NoNewWindow -PassThru -WorkingDirectory (Get-Location).Path
        $null = $voice.Handle
        while (!$voice.HasExited) {
            Start-Sleep -Seconds 10
            if (!$voice.HasExited) {
                Write-Host 'Still installing Whisper and Kokoro. Setup is still working.'
            }
        }
        $voice.WaitForExit()
        if ($voice.ExitCode) {
            Remove-Item -LiteralPath "$root\speech-installed" -Force -ErrorAction SilentlyContinue
            throw "Whisper and Kokoro setup failed (exit $($voice.ExitCode))."
        }
        New-Item -ItemType File -Path "$root\speech-installed" -Force | Out-Null
    }
}

# Phone access: publish this Albert on its edition's tailnet-only Tailscale port.
$phone = $null
Add-Component 'Tailscale phone access' {
    $script:phone = Set-AlbertPhoneAccess $edition.edition
    if (!$script:phone.Ok) { throw $script:phone.Message }
    Write-Host $script:phone.Message
    # llama.cpp chat for the phone: tailnet-only TCP 8080 -> 127.0.0.1:8080.
    $llamaPhone = Set-AlbertLlamaPhoneAccess
    if ($llamaPhone.Ok) { Write-Host $llamaPhone.Message } else { Write-Warning $llamaPhone.Message }
}
if (!$phone) { $phone = [pscustomobject]@{ Ok = $false; Url = $null; Port = (Get-AlbertServePort $edition.edition) } }

$next = @("Albert $($edition.edition) - default chat and vision model: $primaryModel",
          "License: GNU General Public License v3.0 or later (GPL-3.0-or-later). See LICENSE in the Albert app folder.",
          "Intent and text extraction: $($edition.helper)",
          'Start Albert from its desktop shortcut. Leave the server windows open.',
          'Sign in to Grok separately if you use it. Grok web is not an API key.',
          'Enable microphone access and enroll your voice if desired.',
          'Set up Calendar and any paid integrations individually. No accounts were linked.',
          'Optional: set ALBERT_USER_NAME, GMAIL_ADDRESS, ALBERT_LOCATION and HIPPO_DB in ~/.config/hippocampus/secrets.env. The home page can also ask for a name once.')
$settings = Join-Path $HOME '.config\hippocampus\secrets.env'
if (Test-Path -LiteralPath $settings -PathType Leaf) {
    foreach ($line in Get-Content -LiteralPath $settings -Encoding utf8) {
        if ($line -cmatch '^(?:export )?(ALBERT_USER_NAME(?:_SKIPPED)?)=(.*)$' -and
            -not [Environment]::GetEnvironmentVariable($Matches[1])) {
            [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2].Trim(), 'Process')
        }
    }
}
if (!$Check -and -not $env:ALBERT_USER_NAME -and $env:ALBERT_USER_NAME_SKIPPED -notin '1','true','yes' -and
    [Environment]::UserInteractive -and ![Console]::IsInputRedirected) {
    $name = Read-Host 'Your name (optional, press Enter to skip)'
    $settings = Join-Path $HOME '.config\hippocampus\secrets.env'
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $settings))
    if ($name) {
        Add-Content -LiteralPath $settings -Value "ALBERT_USER_NAME=$name" -Encoding utf8
        $env:ALBERT_USER_NAME = $name
    } else {
        Add-Content -LiteralPath $settings -Value 'ALBERT_USER_NAME_SKIPPED=1' -Encoding utf8
        $env:ALBERT_USER_NAME_SKIPPED = '1'
    }
}
if ($edition.warning) { $next = @($edition.warning, '') + $next }
if ($phone.Ok) {
    $next += "Phone access (Tailscale, tailnet only, port $($phone.Port)): $($phone.Url)"
    $next += 'On your phone, turn on Tailscale signed in to the same account, then open that address.'
} else {
    $next += "Phone access is not set up yet (Tailscale port $($phone.Port)). See incomplete components below."
}
if ($warnings.Count) {
    $next += "Incomplete components (rerun AlbertSetup$($edition.edition).exe to retry):"
    $next += $warnings
}
if ($edition.edition -eq 'VL-4B') {
    $next += ''
    $next += 'Voice starts with Albert. Setup starts it as the last step, after Albert is running.'
    $next += 'Consequence: this edition is meant for 8 GB of memory. Voice uses extra memory. The first start downloads Whisper, about 1.5 GB. Albert can become slow, or Windows can run out of memory.'
    $next += 'If that happens, open Albert and click Stop Albert Voice, just under the STT, TTS and Qwen status at the top. That one click stops speech only. Albert keeps running.'
    $next += 'To start voice again, click Start Albert Voice in the same place. After Stop Albert Voice, voice stays off the next time Albert starts, until you click Start Albert Voice.'
}
$pdfNote = 'For Tailscale and Albert setup, read Albert-Windows-Setup-Guide.pdf on the download page: https://github.com/rframerff-blip/Albert-Installers/releases/tag/v2026.12.21'
$next += ''
$next += $pdfNote
$next | Set-Content -LiteralPath "$root\Next steps.txt"
$next | Write-Host
if ($Full) {
    & "$app\windows\installer\Launch.ps1" -AfterInstall
}
Write-Host 'Finished.'
if ($Full) {
    Write-Host 'Look for Edge or Chrome. The Albert page should be open there.'
}
Write-Host $pdfNote
if ($warnings.Count) { exit 2 }
exit 0
