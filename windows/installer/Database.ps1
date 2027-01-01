# Dot-sourced by setup and the installed launcher. No Windows service, no
# changes to the user's PostgreSQL client configuration or an existing server.
$dbRoot = Join-Path $root 'database'
$bin = Join-Path (Join-Path (Join-Path $root 'postgres') 'pgsql') 'bin'
$data = Join-Path $dbRoot 'data'
$admin = Join-Path $dbRoot 'admin.conf'
$ready = Join-Path $dbRoot 'initialized'
foreach ($key in @(Get-ChildItem Env:PG*)) { Remove-Item "Env:$($key.Name)" }
$env:PGHOST = '127.0.0.1'
$env:PGPORT = '55432'
$env:PGUSER = 'albert_app'
$settingsFile = Join-Path $HOME '.config\hippocampus\secrets.env'
if (!$env:HIPPO_DB -and (Test-Path -LiteralPath $settingsFile -PathType Leaf)) {
    foreach ($line in Get-Content -LiteralPath $settingsFile -Encoding utf8) {
        $entry = $line.Trim()
        if ($entry -cmatch '^(?:export )?HIPPO_DB=(.*)$') {
            $value = $Matches[1].Trim()
            if ($value.Length -ge 2 -and $value[0] -in '"', "'" -and $value[0] -eq $value[-1]) {
                $value = $value.Substring(1, $value.Length - 2)
            }
            if ($value) { $env:HIPPO_DB = $value }
        }
    }
}
$script:HippoDbFromEnv = [bool]$env:HIPPO_DB
if (!$env:HIPPO_DB) { $env:HIPPO_DB = 'albert' }
$env:PGDATABASE = $env:ASK_DB = $env:MM_DB = $env:HIPPO_DB
$env:PGPASSFILE = Join-Path $dbRoot 'pgpass.conf'
$env:PGCONNECT_TIMEOUT = '6'
$env:Path = "$bin;$env:Path"

function Set-AlbertDatabaseName([string]$Name) {
    $env:PGDATABASE = $env:HIPPO_DB = $env:ASK_DB = $env:MM_DB = $Name
}

function Save-AlbertDatabaseSetting {
    if (!$env:HIPPO_DB) { return }
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $settingsFile))
    $lines = if (Test-Path -LiteralPath $settingsFile -PathType Leaf) {
        @(Get-Content -LiteralPath $settingsFile -Encoding utf8)
    } else { @() }
    $written = $false
    $out = foreach ($line in $lines) {
        if ($line -cmatch '^(?:export )?HIPPO_DB=') {
            $written = $true
            "HIPPO_DB=$($env:HIPPO_DB)"
        } else { $line }
    }
    if (!$written) { $out = @($out) + "HIPPO_DB=$($env:HIPPO_DB)" }
    Set-Content -LiteralPath $settingsFile -Value $out -Encoding utf8
}

function Get-AlbertUserDatabases {
    if (!(Test-Path -LiteralPath $admin -PathType Leaf)) {
        throw 'Missing private cluster credentials. Existing data was not reset.'
    }
    $previous = $env:PGPASSFILE
    try {
        # pgpass.conf only has application roles for the app database. The
        # catalog lookup must use the bootstrap admin file.
        $env:PGPASSFILE = $admin
        $names = & (Join-Path $bin 'psql.exe') -X -w -At -v ON_ERROR_STOP=1 -U postgres -d postgres -c `
            "SELECT datname FROM pg_database WHERE datistemplate = false AND datname <> 'postgres' ORDER BY datname"
        if ($LASTEXITCODE) {
            throw 'Could not list databases in the private cluster. Existing data was not reset.'
        }
        return @($names | Where-Object { $_ })
    } finally {
        $env:PGPASSFILE = $previous
    }
}

function Resolve-AlbertDatabase {
    if ($script:HippoDbFromEnv) {
        Save-AlbertDatabaseSetting
        return
    }
    if (!(Test-Path -LiteralPath $admin -PathType Leaf)) { return }
    $names = @(Get-AlbertUserDatabases)
    if ($env:HIPPO_DB -in $names) {
        Save-AlbertDatabaseSetting
        return
    }
    if ($names.Count -eq 0) { return }
    if ($names.Count -eq 1) {
        Set-AlbertDatabaseName $names[0]
        Save-AlbertDatabaseSetting
        return
    }
    throw 'More than one database exists in the private cluster. Set HIPPO_DB. Existing data was not reset.'
}

function Start-Database {
    if (!(Test-Path -LiteralPath "$data\PG_VERSION") -or
        (Get-Content -LiteralPath "$data\PG_VERSION" -Raw).Trim() -ne '18') {
        throw 'Albert PostgreSQL 18 data directory missing or incompatible. Restore it before starting.'
    }
    & "$bin\pg_ctl.exe" status -D $data *> $null
    if ($LASTEXITCODE -eq 3) {
        & "$bin\pg_ctl.exe" start -w -t 90 -D $data -l "$dbRoot\postgres.log"
        if ($LASTEXITCODE) { throw "Cannot start the private database. See $dbRoot\postgres.log" }
    } elseif ($LASTEXITCODE) { throw "Cannot determine PostgreSQL status in $data" }
    $pidFile = Get-Content -LiteralPath "$data\postmaster.pid"
    if ($pidFile[3] -ne $env:PGPORT -or $pidFile[5] -ne $env:PGHOST) {
        throw 'Unexpected database listener. Refusing to use it.'
    }
    Resolve-AlbertDatabase
}

function Check-Database {
    foreach ($test in @(
        @{User='albert_app'; Sql='SELECT count(*) FROM memories; SET ROLE mm_ui; SELECT count(*) FROM mm.instruments;'},
        @{User='ask_readonly'; Sql='SHOW transaction_read_only; SELECT count(*) FROM lab_results_flat;'}
    )) {
        $result = & "$bin\psql.exe" -X -w -At -v ON_ERROR_STOP=1 -U $test.User -c $test.Sql
        if ($LASTEXITCODE -or ($test.User -eq 'ask_readonly' -and 'on' -notin $result)) {
            throw "Database check failed for $($test.User). Existing data was not reset."
        }
    }
}

function Install-Database {
    if (!(Test-Path -LiteralPath "$bin\postgres.exe")) {
        $archive = Get-PackageFile 'https://get.enterprisedb.com/postgresql/postgresql-18.7-4-windows-x64-binaries.zip' `
            'c9bf7cec5fc3943bd89a3212db22d23394b1b14fa021432395bd1cbd05e77347' "$root\downloads"
        $stage = Join-Path $root ("pg-" + [guid]::NewGuid())
        [IO.Compression.ZipFile]::ExtractToDirectory($archive, $stage)
        Copy-Item -LiteralPath "$PSScriptRoot\vector\vector.dll" -Destination "$stage\pgsql\lib"
        Copy-Item -LiteralPath "$PSScriptRoot\vector\vector.control","$PSScriptRoot\vector\vector--1.0.0.sql" `
            -Destination "$stage\pgsql\share\extension"
        [IO.Directory]::Move($stage, "$root\postgres")
    }
    if (!(Test-Path -LiteralPath $dbRoot)) {
        [void][IO.Directory]::CreateDirectory($dbRoot)
        $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        & "$env:WINDIR\System32\icacls.exe" $dbRoot /inheritance:r /grant:r "*${sid}:(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' | Out-Null
        if ($LASTEXITCODE) { throw 'Could not restrict database access to this Windows account.' }
        New-Item -ItemType File -Path "$dbRoot\private" | Out-Null
    }
    if (!(Test-Path -LiteralPath "$dbRoot\private")) { throw 'Unrecognized database folder; refusing to modify it.' }
    if (!(Test-Path -LiteralPath $data)) {
        if ((Test-Path -LiteralPath $ready) -or (Test-Path -LiteralPath $env:PGPASSFILE)) {
            throw 'Database files are missing. Restore the existing installation instead of reinitializing.'
        }
        $password = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
        $temp = "$dbRoot\init.pw"
        try {
            Set-Content -LiteralPath $temp -Value $password -Encoding ascii
            & "$bin\initdb.exe" -D $data -U postgres --encoding=UTF8 --locale=C --auth=scram-sha-256 "--pwfile=$temp"
            if ($LASTEXITCODE) { throw 'Could not initialize PostgreSQL 18.' }
            Add-Content -LiteralPath "$data\postgresql.conf" -Encoding ascii -Value @(
                "listen_addresses = '127.0.0.1'", "port = $env:PGPORT", "password_encryption = 'scram-sha-256'")
            Set-Content -LiteralPath $admin -Encoding ascii -Value "127.0.0.1:$($env:PGPORT):*:postgres:$password"
        } finally {
            Remove-Item -LiteralPath $temp -ErrorAction SilentlyContinue
        }
    }
    Start-Database
    if (!(Test-Path -LiteralPath $ready)) {
        if (!(Test-Path -LiteralPath $admin)) { throw 'Missing private cluster credentials. No roles were changed.' }
        if (!(Test-Path -LiteralPath "$dbRoot\schema")) {
            & "$app\windows\Initialize-Database.ps1" -AdminUser postgres -AdminPassFile $admin -Confirm:$false
            New-Item -ItemType File -Path "$dbRoot\schema" | Out-Null
        }
        & "$app\.venv-win\Scripts\python.exe" -B "$PSScriptRoot\roles.py"
        if ($LASTEXITCODE) { throw 'Could not finish database login setup.' }
        Check-Database
        New-Item -ItemType File -Path $ready | Out-Null
        Save-AlbertDatabaseSetting
    } else {
        Check-Database
        Save-AlbertDatabaseSetting
    }
    Write-Host 'PostgreSQL: app, read-only and Money roles verified.'
}
