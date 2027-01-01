#requires -Version 7
param([string]$Kit = $PSScriptRoot)
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $Kit
try {
    # Name the output from the embedded selection, never the kit folder name.
    $zip = [IO.Compression.ZipFile]::OpenRead((Resolve-Path .\user.zip).Path)
    try {
        $reader = [IO.StreamReader]::new($zip.GetEntry('app/windows/installer/edition.json').Open())
        try { $edition = ($reader.ReadToEnd() | ConvertFrom-Json).edition }
        finally { $reader.Dispose() }
    } finally { $zip.Dispose() }
    if ($edition -cnotin '35B','V1-8','VL-4B') { throw 'Invalid installer edition' }
    $filename = "AlbertSetup$edition.exe"
    $compiler = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    & $compiler /nologo /target:exe /platform:x64 /optimize+ "/out:$filename" `
        /reference:System.IO.Compression.dll /reference:System.IO.Compression.FileSystem.dll `
        /resource:machine.zip,machine /resource:user.zip,user Setup.cs
    if ($LASTEXITCODE) { throw "Could not compile $filename" }
    & ".\$filename" /Check
    if ($LASTEXITCODE) { throw 'Embedded package check failed' }
    $hash = (Get-FileHash -LiteralPath $filename).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText("$PWD\$filename.sha256", "$hash  $filename`n")
    Write-Host "$hash  $filename"
} finally {
    Pop-Location
}
