#requires -Version 7.0
# Dot-source from a launcher, never from the task preview or installer.
if (-not $IsWindows) { throw 'Use the native Linux launchers on Linux.' }
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
$settings = Join-Path $HOME '.config\hippocampus\secrets.env'
if (Test-Path -LiteralPath $settings -PathType Leaf) {
    # Same literal format as albert_windows.load_settings (direct EXE launch).
    foreach ($line in Get-Content -LiteralPath $settings -Encoding utf8) {
        $entry = $line.Trim()
        if (!$entry -or $entry.StartsWith('#')) { continue }
        if ($entry -cnotmatch '^(?:export )?([A-Za-z_][A-Za-z_0-9]*)\s*=(.*)$') {
            throw "Invalid setting in $settings. Expected KEY=value."
        }
        $key = $Matches[1]
        $value = $Matches[2].Trim()
        if ($value.Length -ge 2 -and $value[0] -in '"', "'" -and $value[0] -eq $value[-1]) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        if ($null -eq [Environment]::GetEnvironmentVariable($key)) {
            [Environment]::SetEnvironmentVariable($key, $value, 'Process')
        }
    }
}
$env:PYTHONUTF8 = '1'
if (!$env:PGHOST) { $env:PGHOST = '127.0.0.1' }
if (!$env:PGUSER) { $env:PGUSER = 'albert_app' }
if (!$env:ALBERT_PYTHON) { $env:ALBERT_PYTHON = Join-Path $PWD '.venv-win\Scripts\python.exe' }
if (!(Test-Path -LiteralPath $env:ALBERT_PYTHON -PathType Leaf)) {
    throw 'Windows Python environment missing. Run .\windows\Setup-Albert.ps1 first.'
}
