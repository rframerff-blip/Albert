#Requires -Version 7.0
<#
.SYNOPSIS
Creates a fresh local PostgreSQL 18 test database. See DATABASE.md first.
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidateNotNullOrEmpty()]
    [string] $AdminUser,
    # Optional private bootstrap passfile for the bundled PostgreSQL cluster.
    [string] $AdminPassFile
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($env:PGHOST -ne '127.0.0.1') {
    throw 'Set PGHOST to 127.0.0.1 for the dedicated local test server.'
}
$port = if ($env:PGPORT) { $env:PGPORT } else { '5432' }
if ($port -notmatch '^[1-9][0-9]{0,4}$' -or [int]$port -gt 65535) {
    throw 'PGPORT must be a single TCP port (1-65535).'
}
$owner = $env:PGUSER
if (!$owner -or $owner -cnotmatch '^[a-z][a-z0-9_]{0,62}$' -or
    $owner -match '^(pg_|mm_|ask_readonly$|public$|none$)' -or $owner -eq $AdminUser) {
    throw 'Set PGUSER to a new, lowercase application role, e.g. albert_app (not the administrator).'
}

# The root migrations have their own BEGIN/COMMIT. A nested COMMIT would
# silently end the outer transaction. Inline only these reviewed wrappers;
# leave the plain schemas to psql's relative includes. Never glob migrations.
$scriptPath = Join-Path $PSScriptRoot 'initialize.sql'
$inputLines = foreach ($line in Get-Content -LiteralPath $scriptPath -Encoding utf8) {
    if (!$line.StartsWith('\ir ')) {
        $line
        continue
    }
    if ($line -cnotmatch '^\\ir \.\./((?:money_machine/)?[a-z_0-9]+\.sql)$') {
        throw "Unexpected SQL include: $line"
    }
    $name = $Matches[1]
    $path = Join-Path $PSScriptRoot "../$name"
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing $name" }
    $sql = Get-Content -LiteralPath $path -Encoding utf8
    $wrapper = '^\s*(BEGIN|COMMIT|ROLLBACK)\s*;'
    $boundaries = ($sql -match $wrapper) -join ' '
    if (!$boundaries) {
        $line
        continue
    }
    if ($boundaries -cne 'BEGIN; COMMIT;') {
        throw "Unexpected transaction boundaries in $name; review before initializing."
    }
    "\echo Applying $name"
    $sql -notmatch $wrapper
}

if (!$env:HIPPO_DB) { $env:HIPPO_DB = 'albert' }
if ($env:HIPPO_DB -cnotmatch '^[a-z][a-z0-9_]{0,62}$') {
    throw 'HIPPO_DB must be a lowercase database name.'
}
if (!$PSCmdlet.ShouldProcess("127.0.0.1:$port", "Create $($env:HIPPO_DB) and new test roles for $owner")) {
    return
}

$psql = (Get-Command psql.exe -CommandType Application | Select-Object -First 1).Source
$start = [System.Diagnostics.ProcessStartInfo]::new($psql)
$start.WorkingDirectory = $PSScriptRoot
$start.UseShellExecute = $false
$start.RedirectStandardInput = $true
$start.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
$start.Arguments = '-X --no-password --set=ON_ERROR_STOP=1 --dbname=postgres --file=-'

# Keep libpq defaults for the passfile. Don't inherit a service, hostaddr,
# connection options or password, and don't change the caller's environment.
foreach ($key in @($start.Environment.Keys)) {
    if ($key -like 'PG*') { [void]$start.Environment.Remove($key) }
}
$start.Environment['PGHOST'] = '127.0.0.1'
$start.Environment['PGPORT'] = $port
$start.Environment['PGUSER'] = $AdminUser
$start.Environment['PGCLIENTENCODING'] = 'UTF8'
if ($AdminPassFile) {
    $start.Environment['PGPASSFILE'] = (Get-Item -LiteralPath $AdminPassFile -ErrorAction Stop).FullName
}
$start.Environment['ALBERT_NEW_OWNER'] = $owner
$start.Environment['HIPPO_DB'] = $env:HIPPO_DB

$process = [System.Diagnostics.Process]::Start($start)
try {
    try {
        $process.StandardInput.WriteLine(($inputLines -join "`n"))
    } finally {
        $process.StandardInput.Close()
        $process.WaitForExit()
    }
    if ($process.ExitCode -ne 0) {
        throw "psql failed (exit $($process.ExitCode)). See DATABASE.md before retrying."
    }
} finally {
    $process.Dispose()
}
if ($AdminPassFile) {
    Write-Host 'Database created. Continuing automatic role setup.'
} else {
    Write-Host "Database created. Set passwords for $owner and ask_readonly as described in DATABASE.md."
}
