# Entry point under the built-in Windows PowerShell 5.1.
param([switch]$Core, [switch]$Full, [switch]$Check)
. "$PSScriptRoot\Packages.ps1"
Add-Type -AssemblyName System.IO.Compression.FileSystem
$root = Join-Path $env:LOCALAPPDATA 'Albert'
$cache = Join-Path $root 'downloads'
$shell = "$env:ProgramFiles\PowerShell\7\pwsh.exe"
if (!(Test-Path -LiteralPath $shell)) { $shell = "$root\pwsh\pwsh.exe" }
$edition = Get-Content -LiteralPath "$PSScriptRoot\app\windows\installer\edition.json" -Raw | ConvertFrom-Json
Write-Host "Albert $($edition.edition) - primary: $($edition.model); intent: $($edition.helper)"
if ($edition.warning) { Write-Warning $edition.warning }
$started = "$root\full-started-$($edition.edition)"

# Show the GNU GPL before anything is installed. Albert is licensed
# GPL-3.0-or-later; the full text is installed as app\LICENSE.
$licenseFile = "$PSScriptRoot\app\LICENSE"
if (!(Test-Path -LiteralPath $licenseFile)) { throw 'Missing app\LICENSE' }
if (!$Check) {
    Write-Host ''
    Write-Host 'Albert - Copyright (C) 2026 Randal Frame'
    Write-Host 'Licensed under the GNU General Public License v3.0 or later (GPL-3.0-or-later).'
    Write-Host '----- LICENSE -----'
    Get-Content -LiteralPath $licenseFile | ForEach-Object { Write-Host $_ }
    Write-Host '----- END OF LICENSE -----'
    Write-Host 'Note on example data: A fresh install includes two clearly fictional [Example] records per'
    Write-Host 'area and two [Example] playlists for demonstration only. They are not real people or real'
    Write-Host 'medical/financial data and are safe to delete.'
    if ([Environment]::UserInteractive -and ![Console]::IsInputRedirected) {
        $answer = Read-Host 'Press Enter to accept the license and continue, or type N to cancel'
        if ($answer -match '^\s*[Nn]') { throw 'License not accepted. Nothing was installed.' }
    }
    Write-Host ''
}

if ($Check) {
    foreach ($name in @('albert_windows.py','windows\Setup-Albert.ps1','windows\initialize.sql',
            'windows\installer\Database.ps1','windows\installer\Launch.ps1','windows\installer\Install.ps1',
            'windows\installer\Models.ps1','windows\installer\Tailscale.ps1','windows\installer\vector\vector.dll',
            'windows\seed_examples.py','LICENSE')) {
        if (!(Test-Path -LiteralPath "$PSScriptRoot\app\$name")) { throw "Missing $name" }
    }
    Write-Host "Package OK. Installation target: $root"
    Write-Host "Machine prerequisites missing: $((Missing-Software $true) -join ', ')"
    if (Test-Path -LiteralPath $shell) {
        & $shell -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "$PSScriptRoot\app\windows\installer\Install.ps1" -Check
        exit $LASTEXITCODE
    }
    Write-Host 'PowerShell 7 will be downloaded during installation.'
    exit 0
}

$marker = "$root\installer-v1"
if (Test-Path -LiteralPath $root) {
    if (!(Test-Path -LiteralPath $marker -PathType Leaf)) {
        throw "Existing folder is not managed by Albert Setup: $root. Nothing was replaced."
    }
} else {
    [void][IO.Directory]::CreateDirectory($root)
    New-Item -ItemType File -Path $marker | Out-Null
}
Start-Transcript -LiteralPath "$root\setup.log" -Append | Out-Null
try {
    Write-Host 'Albert for Windows - 1/2: system software'
    if ($Full) {
        Add-Type -AssemblyName Microsoft.VisualBasic
        $ram = [Microsoft.VisualBasic.Devices.ComputerInfo]::new().TotalPhysicalMemory
        if ($ram -lt ($edition.ramGB * 0.94 * 1GB)) {
            Write-Warning "For $($edition.model), plan for $($edition.ramGB) GB RAM or sufficient dedicated GPU memory."
        }
    }
    $free = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($root)).AvailableFreeSpace
    if ($free -lt 6GB) { throw 'Free at least 6 GiB for core setup.' }
    if ($Full -and $free -lt ($edition.freeGiB * 1GB) -and !(Test-Path -LiteralPath $started)) {
        throw "Full setup needs $($edition.freeGiB) GiB free for both models, OCR and speech. Free space or use /Core."
    }
    $missing = @(Missing-Software $Full)
    if ($missing.Count) {
        Write-Host "Windows approval required for: $($missing -join ', ')"
        $arg = if ($Core) { '/MachineCore' } else { '/Machine' }
        $p = Start-Process -FilePath $env:ALBERT_SETUP_EXE -Verb RunAs -ArgumentList $arg -Wait -PassThru
        if ($p.ExitCode -eq 3010) { throw 'Windows needs a restart. Reboot and run AlbertSetup.exe again.' }
        $left = @(Missing-Software $Full)
        if ($p.ExitCode -or $left.Count) { throw "Prerequisites failed (exit $($p.ExitCode)). Still needed: $left" }
    }
    if (!(Test-Path -LiteralPath $shell)) {
        $url = 'https://github.com/PowerShell/PowerShell/releases/download/v7.7.1/PowerShell-7.7.1-win-x64.zip'
        $zip = Get-PackageFile $url '8f4c3878c8da9a5a599c23294fd585ab3c4269a4ec140cf18b7904cdca132a48' $cache
        $stage = Join-Path $root ("pwsh-" + [guid]::NewGuid())
        [IO.Compression.ZipFile]::ExtractToDirectory($zip, $stage)
        [IO.Directory]::Move($stage, "$root\pwsh")
    }
    $mode = if ($Core) { '-Core' } else { '-Full' }
    if ($Full) { New-Item -ItemType File -Path $started -Force | Out-Null }
    Write-Host 'Albert for Windows - 2/2: application and local services'
    & $shell -NoProfile -ExecutionPolicy RemoteSigned -File "$PSScriptRoot\app\windows\installer\Install.ps1" $mode
    $code = $LASTEXITCODE
} finally {
    Stop-Transcript | Out-Null
}
exit $code
