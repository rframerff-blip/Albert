# Quoting checks for installer process arguments. Runs on Windows PowerShell
# 5.1 or PowerShell 7, from this folder, with no install and no network:
#   powershell -NoProfile -File .\Test-Packages.ps1
# 35B, V1-8 and VL-4B embed the same Packages.ps1, Machine.ps1 and Setup.cs.
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\Packages.ps1"

function ConvertFrom-WindowsArguments([string]$CommandLine) {
    $result = [Collections.Generic.List[string]]::new()
    $current = [Text.StringBuilder]::new()
    $inQuotes = $false
    $index = 0
    while ($index -lt $CommandLine.Length) {
        $char = $CommandLine[$index]
        if ($char -eq '\') {
            $slashes = 0
            while ($index -lt $CommandLine.Length -and $CommandLine[$index] -eq '\') {
                $slashes++
                $index++
            }
            if ($index -lt $CommandLine.Length -and $CommandLine[$index] -eq '"') {
                $pairs = [int][math]::Floor($slashes / 2)
                if ($pairs) { [void]$current.Append('\' * $pairs) }
                if ($slashes % 2 -eq 1) { [void]$current.Append('"') }
                else { $inQuotes = -not $inQuotes }
                $index++
            } else {
                [void]$current.Append('\' * $slashes)
            }
            continue
        }
        if ($char -eq '"') {
            $inQuotes = -not $inQuotes
            $index++
            continue
        }
        if (!$inQuotes -and ($char -eq ' ' -or $char -eq "`t")) {
            $result.Add($current.ToString())
            [void]$current.Clear()
            while ($index -lt $CommandLine.Length -and ($CommandLine[$index] -eq ' ' -or $CommandLine[$index] -eq "`t")) {
                $index++
            }
            continue
        }
        [void]$current.Append($char)
        $index++
    }
    $result.Add($current.ToString())
    return $result
}

function Assert-Same([string]$Label, [string[]]$Actual, [string[]]$Expected) {
    if ($Actual.Count -ne $Expected.Count) {
        throw "$Label count: expected $($Expected.Count) got $($Actual.Count) [$($Actual -join '] [')]"
    }
    for ($i = 0; $i -lt $Expected.Count; $i++) {
        if ($Actual[$i] -cne $Expected[$i]) {
            throw "$Label argument ${i}: expected [$($Expected[$i])] got [$($Actual[$i])]"
        }
    }
}

function Assert-Parsed([string]$Label, [string]$CommandLine, [string[]]$Expected) {
    Assert-Same $Label ([string[]](ConvertFrom-WindowsArguments $CommandLine)) $Expected
}

function Assert-RoundTrip([string]$Label, [string[]]$Argument) {
    $line = Format-ProcessArguments $Argument
    Assert-Same $Label ([string[]](ConvertFrom-WindowsArguments $line)) $Argument
}

Assert-Parsed 'simple' 'a b c' @('a', 'b', 'c')
Assert-Parsed 'quoted phrase' '"a b c" d e' @('a b c', 'd', 'e')
Assert-Parsed 'literal backslash' 'a\\\b d"e f"g h' @('a\\\b', 'de fg', 'h')
Assert-Parsed 'escaped quote' 'a\\\"b c d' @('a\"b', 'c', 'd')
Assert-Parsed 'even slashes' 'a\\\\"b c" d e' @('a\\b c', 'd', 'e')

foreach ($plain in @('--fail', '--proto', '=https', '--continue-at', '-', 'qwen3.6:35b', 'qwen3-vl:8b', 'qwen3-vl:4b', 'qwen2.5:1.5b', 'qwen2.5:latest')) {
    $encoded = Format-ProcessArgument $plain
    if ($encoded -cne $plain) { throw "Plain argument [$plain] was rewritten as [$encoded]" }
}

$part = 'C:\Program Files\AlbertSetup-guid\python-3.12.10-amd64.exe.part'
$url = 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe'
$curlArgs = @(
    '--disable', '--fail', '--location', '--proto', '=https',
    '--connect-timeout', '30', '--speed-limit', '512', '--speed-time', '120',
    '--progress-bar', '--output', $part, $url
)
Assert-RoundTrip 'Python download' $curlArgs
$head = @($curlArgs[0..($curlArgs.Count - 4)])
$tail = @($curlArgs[($curlArgs.Count - 3)..($curlArgs.Count - 1)])
Assert-RoundTrip 'resumed download' ($head + @('--continue-at', '-') + $tail)

$broken = [string[]](ConvertFrom-WindowsArguments ($curlArgs -join ' '))
if ($broken -cnotcontains 'C:\Program') { throw 'Unquoted stage path did not split before "Files".' }
if (@($broken | Where-Object { $_.StartsWith('Files\') }).Count -lt 1) {
    throw 'Unquoted stage path did not leave a Files\ argument for curl to treat as a URL.'
}
$quoted = Format-ProcessArgument $part
if (!$quoted.StartsWith('"') -or !$quoted.EndsWith('"')) { throw "Spaced path was not quoted: $quoted" }

Assert-RoundTrip 'profile cache' @(
    '--output', 'C:\Users\Alex Example\AppData\Local\Albert\downloads\OllamaSetup.exe.part',
    'https://github.com/ollama/ollama/releases/download/v0.40.22/OllamaSetup.exe'
)
Assert-RoundTrip 'paths' @(
    'C:\Users\Alex Example\AppData\Local\Albert\downloads\PowerShell-7.7.1-win-x64.zip.part',
    'C:\Program Files\AlbertSetup-guid\espeak-ng.msi',
    'C:\Users\Alex Example\AppData\Local\Albert\Next steps.txt',
    'C:\Program Files\trail\',
    'say "hi"'
)

$packages = Get-Content -LiteralPath "$PSScriptRoot\Packages.ps1" -Raw
if (!$packages.Contains('ArgumentList (Format-ProcessArguments $curlArgs)')) {
    throw 'Receive-PackageFile no longer passes a quoted argument string to curl.'
}
$machine = Get-Content -LiteralPath "$PSScriptRoot\Machine.ps1" -Raw
if (!$machine.Contains('/i `"$File`" /qn /norestart')) {
    throw 'msiexec arguments no longer quote the MSI path.'
}
Assert-RoundTrip 'msiexec' @('/i', 'C:\Program Files\AlbertSetup-guid\espeak-ng.msi', '/qn', '/norestart')
$launch = Get-Content -LiteralPath "$PSScriptRoot\Launch.ps1" -Raw
if (!$launch.Contains('-File `"$app\windows\$Name.ps1`"') -or !$launch.Contains('"`"$root\Next steps.txt`""')) {
    throw 'Launcher arguments no longer quote the script path or Next steps.txt.'
}
# A full-setup rerun calls Launch.ps1 -AfterInstall while Albert may already
# be listening on 5001. That path must start voice and return, and a normal
# launch must still refuse to start a second Albert.
$occupied = $launch.IndexOf('if (Listening 5001)')
$afterInstallGuard = $launch.IndexOf('if (!$AfterInstall)')
$rerunSpeech = $launch.IndexOf('Start-Speech', $afterInstallGuard)
$rerunReturn = $launch.IndexOf('return', $rerunSpeech)
$startAlbert = $launch.IndexOf("Start-Window 'Start-Albert'")
if ($occupied -lt 0 -or $afterInstallGuard -lt $occupied -or $rerunSpeech -lt $afterInstallGuard -or
    $rerunReturn -lt $rerunSpeech -or $startAlbert -lt $rerunReturn) {
    throw 'Launch.ps1 -AfterInstall must start voice and return when Albert is already on port 5001.'
}
if (!$launch.Contains("throw 'Port 5001 is occupied. Check the running instance before starting another Albert.'")) {
    throw 'A normal launch must still refuse to start a second Albert.'
}
$speechFn = [regex]::Match($launch, '(?s)function Start-Speech \{.*?\n\}').Value
foreach ($needle in @(
    '$edition.speechOnDemand',
    'speech-installed',
    'Voice-HeldOff',
    'Listening 10300',
    'Listening 10200',
    "Start-Window 'Start-Voice' '-Fast'"
)) {
    if (!$speechFn.Contains($needle)) { throw "Start-Speech no longer checks or starts: $needle" }
}
if (!$launch.Contains('if (!$deferSpeech) { Start-Speech }')) {
    throw 'A fresh launch must still start voice unless VL-4B defers it until Albert is running.'
}
if (!$launch.Contains('$deferSpeech = $AfterInstall -and $edition.edition -eq ''VL-4B''')) {
    throw 'VL-4B full setup must still defer voice until Albert is running.'
}
$install = Get-Content -LiteralPath "$PSScriptRoot\Install.ps1" -Raw
foreach ($needle in @(
    '"`"$app\windows\Setup-Albert.ps1`""',
    '"`"$app\windows\Setup-Voice.ps1`""',
    '-File `"$app\windows\installer\Launch.ps1`"'
)) {
    if (!$install.Contains($needle)) { throw "Install.ps1 no longer quotes: $needle" }
}
# Setup-Albert.ps1 -WithOCR and Setup-Voice.ps1 require PowerShell 7. Windows
# PowerShell 5.1 exits on #requires and never creates paddle-env or voice venvs.
if ($install.Contains('WindowsPowerShell\v1.0\powershell.exe')) {
    throw 'Install.ps1 still starts Windows PowerShell 5.1 for a setup script.'
}
if (([regex]::Matches($install, [regex]::Escape('$shell = "$PSHOME\pwsh.exe"'))).Count -ne 2) {
    throw 'PaddleOCR and Whisper setup must start the PowerShell 7 running Install.ps1.'
}
if (!$install.Contains('if ($ocr.ExitCode)')) {
    throw 'PaddleOCR setup must check the child exit code before starting paddle-env.'
}
$voiceExit = $install.IndexOf('if ($voice.ExitCode)')
$marker = $install.IndexOf('speech-installed')
if ($voiceExit -lt 0 -or $marker -lt $voiceExit) {
    throw 'speech-installed must be written only after the voice setup exit code is checked.'
}
foreach ($script in @('..\Setup-Albert.ps1', '..\Setup-Voice.ps1')) {
    $first = Get-Content -LiteralPath (Join-Path $PSScriptRoot $script) -TotalCount 1
    if ($first -notmatch '^#requires -Version 7') {
        throw "$script must keep requiring PowerShell 7."
    }
}
# Setup.cs starts Windows PowerShell 5.1 for Bootstrap.ps1 and Machine.ps1.
# Those scripts, and Packages.ps1, must stay runnable before PowerShell 7 exists.
foreach ($name in @('Bootstrap.ps1', 'Machine.ps1', 'Packages.ps1')) {
    $text = Get-Content -LiteralPath (Join-Path $PSScriptRoot $name) -Raw
    if ($text -match '(?m)^#requires') { throw "$name must stay runnable under Windows PowerShell 5.1." }
}
$setup = Get-Content -LiteralPath "$PSScriptRoot\Setup.cs" -Raw
if (!$setup.Contains('Path.Combine(stage, script) + "\" -" + mode') -or
    !$setup.Contains('Environment.SpecialFolder.ProgramFiles')) {
    throw 'Setup.cs no longer quotes the stage script or no longer uses Program Files for the machine stage.'
}
$prepare = Get-Content -LiteralPath "$PSScriptRoot\prepare.py" -Raw
foreach ($edition in @('35B', 'V1-8', 'VL-4B')) {
    if (!$prepare.Contains("`"$edition`"")) { throw "prepare.py is missing edition $edition" }
}
if (!$prepare.Contains('for name in ("Packages.ps1", "Machine.ps1" if stage == "machine" else "Bootstrap.ps1")')) {
    throw 'prepare.py no longer embeds the same Packages.ps1 in every edition stage.'
}
$tags = [regex]::Matches($prepare, '"(?:model|helper)": "([^"]+)"')
if ($tags.Count -ne 6) { throw "Expected 6 edition model tags, found $($tags.Count)." }
foreach ($tag in $tags) {
    if ($tag.Groups[1].Value -match '\s') {
        throw "Edition tag [$($tag.Groups[1].Value)] contains whitespace and is passed unquoted to ollama pull."
    }
}

if (!$prepare.Contains('yield "scripts/gmail_auth.py"')) {
    throw 'prepare.py must package scripts/gmail_auth.py, which gmail_reader.py tells the user to run.'
}

# Ollama's installer starts its own server, so the one setup starts can lose
# the port and exit while the other is still loading. Setup must keep waiting.
$tokens = $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseInput(
    (Get-Content -LiteralPath "$PSScriptRoot\Models.ps1" -Raw), [ref]$tokens, [ref]$errors)
if ($errors) { throw "Models.ps1: $errors" }
& {
    foreach ($name in 'Wait-LocalOllama', 'Start-LocalOllama') {
        $definition = $ast.Find({ param($node)
            $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }, $true)
        if (!$definition) { throw "Models.ps1 no longer defines $name." }
        . ([scriptblock]::Create($definition.Extent.Text))
    }
    $state = @{ Calls = 0; Started = 0; ReadyAt = 6; Processes = @() }
    $ollama = 'ollama.exe'
    $root = 'root'
    function Invoke-GpuSwitch { }
    function Get-Process { $state.Processes }
    function Start-Sleep { }
    function Start-Process { $state.Started++; [pscustomobject]@{ HasExited = $true; ExitCode = 1 } }
    function Invoke-RestMethod {
        $state.Calls++
        if ($state.Calls -lt $state.ReadyAt) { throw 'connection timed out' }
        [pscustomobject]@{ version = '0' }
    }
    Start-LocalOllama
    if ($state.Started -ne 1 -or $state.Calls -ne 6) { throw 'Setup did not keep waiting for the Ollama that owns the port.' }
    Start-LocalOllama
    if ($state.Started -ne 1) { throw 'Setup started a second Ollama while one was answering.' }
    # A fresh Ollama installation starts the tray app asynchronously.
    $state.Calls = 0
    $state.Started = 0
    $state.ReadyAt = 6
    Start-LocalOllama -JustInstalled
    if ($state.Started -ne 0 -or $state.Calls -ne 6) { throw 'Setup did not wait for the newly installed Ollama tray app.' }
    $state.Calls = 0
    $state.Processes = @([pscustomobject]@{ StartTime = [datetime]::Now })
    Start-LocalOllama
    if ($state.Started -ne 0 -or $state.Calls -ne 6) { throw 'Launcher did not wait for a recently started Ollama process.' }

    # If the existing process never answers, still start Ollama as a fallback.
    & {
        $state.Calls = 0
        $state.Started = 0
        $state.ReadyAt = 3
        $grace = @{ Done = $false }
        function Wait-LocalOllama([int]$Seconds) {
            if (!$grace.Done) { $grace.Done = $true; return $false }
            return $true
        }
        Start-LocalOllama -JustInstalled
        if ($state.Started -ne 1) { throw 'Setup did not start Ollama after the startup grace period.' }
    }
    $state.Processes = @()
    $state.ReadyAt = [int]::MaxValue
    if (Wait-LocalOllama 1) { throw 'Wait-LocalOllama reported success without an answer.' }
}
Write-Host 'Setup waits for Ollama when the Ollama installer started it first.'

$python = @(
    Get-Command python3 -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    Get-Command python -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
) | Where-Object { $_.Source } | Select-Object -First 1
if ($python) {
    $root = Join-Path ([IO.Path]::GetTempPath()) ('AlbertSetup-' + [guid]::NewGuid().ToString('N'))
    $stage = Join-Path $root 'Program Files'
    try {
        [void][IO.Directory]::CreateDirectory($stage)
        $probe = Join-Path $stage 'probe.py'
        $record = Join-Path $stage 'argv.txt'
        $target = Join-Path $stage 'python-3.12.10-amd64.exe.part'
        @'
import sys
with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as handle:
    handle.write("\n".join(sys.argv[2:]))
'@ | Set-Content -LiteralPath $probe -Encoding ascii
        $expected = @('--output', $target, $url)
        $split = Start-Process -FilePath $python.Source -ArgumentList (@($probe, $record) + $expected) `
            -NoNewWindow -Wait -PassThru -RedirectStandardError (Join-Path $root 'split-err.txt') `
            -RedirectStandardOutput (Join-Path $root 'split-out.txt')
        $kept = $false
        if (Test-Path -LiteralPath $record) {
            $kept = @(Get-Content -LiteralPath $record) -ccontains $target
            Remove-Item -LiteralPath $record -Force
        }
        if ($kept) { throw "Unquoted Start-Process kept a spaced path (exit $($split.ExitCode))." }
        $line = Format-ProcessArguments (@($probe, $record) + $expected)
        $proc = Start-Process -FilePath $python.Source -ArgumentList $line -NoNewWindow -Wait -PassThru
        if ($proc.ExitCode) { throw "Quoted probe exited $($proc.ExitCode)." }
        Assert-Same 'Start-Process probe' ([string[]](Get-Content -LiteralPath $record)) $expected
        Write-Host 'Start-Process kept the spaced stage path as one argument.'
    } finally {
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Host 'python is not on PATH; skipped the Start-Process probe.'
}

$curl = @(
    Get-Command curl.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    Get-Command curl -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
) | Where-Object { $_.Source } | Select-Object -First 1
if ($curl) {
    $root = Join-Path ([IO.Path]::GetTempPath()) ('AlbertSetup-' + [guid]::NewGuid().ToString('N'))
    $stage = Join-Path $root 'Program Files'
    try {
        [void][IO.Directory]::CreateDirectory($stage)
        $payload = Join-Path $root 'payload.bin'
        $dest = Join-Path $stage 'python-3.12.10-amd64.exe.part'
        [IO.File]::WriteAllBytes($payload, [Text.Encoding]::ASCII.GetBytes('albert'))
        $fileUrl = [Uri]::new($payload).AbsoluteUri
        $line = Format-ProcessArguments @('--silent', '--show-error', '--fail', '--output', $dest, $fileUrl)
        $proc = Start-Process -FilePath $curl.Source -ArgumentList $line -NoNewWindow -Wait -PassThru
        if ($proc.ExitCode) { throw "Quoted curl exited $($proc.ExitCode)." }
        $body = [Text.Encoding]::ASCII.GetString([IO.File]::ReadAllBytes($dest))
        if ($body -cne 'albert') { throw "curl wrote [$body] instead of the staged file." }
        Write-Host 'curl wrote the download into a directory whose path contains a space.'
    } finally {
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Host 'curl is not on PATH; skipped the spaced-path download probe.'
}

Write-Host 'Package argument quoting checks passed for AlbertSetup35B, AlbertSetupV1-8 and AlbertSetupVL-4B.'
