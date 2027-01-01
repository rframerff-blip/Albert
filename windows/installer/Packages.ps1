# Used by both Windows PowerShell 5.1 and PowerShell 7. The cache is local
# to the caller; the machine stage uses a fresh administrator-only folder.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# Returns $true when the file passes the caller's integrity check.
function Test-PackageFile([string]$Path, [string]$Hash, [string]$Publisher) {
    if (!(Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    if ($Publisher) {
        # Rolling downloads (no fixed bytes): require a valid Authenticode
        # signature from the expected publisher instead of a pinned SHA-256.
        $signature = Get-AuthenticodeSignature -LiteralPath $Path
        return ($signature.Status -eq 'Valid' -and $signature.SignerCertificate -and
                $signature.SignerCertificate.GetNameInfo('SimpleName', $false) -eq $Publisher)
    }
    return (Get-FileHash -LiteralPath $Path).Hash -eq $Hash
}

# Start-Process -ArgumentList joins the array with spaces and never quotes an
# element. Windows PowerShell 5.1 and PowerShell 7 both do this. The elevated
# stage is under "C:\Program Files", and a profile path can contain spaces
# too, so an unquoted --output path is split and curl treats the remainder as
# a URL. Quote each argument with the Windows command-line rules and pass one
# string. Arguments without spaces or quotes are left unchanged.
function Format-ProcessArgument([string]$Argument) {
    if ($null -eq $Argument) { $Argument = '' }
    foreach ($char in $Argument.ToCharArray()) {
        if ([char]::IsWhiteSpace($char) -or $char -eq '"') {
            $builder = [Text.StringBuilder]::new('"')
            $chars = $Argument.ToCharArray()
            $index = 0
            while ($index -lt $chars.Length) {
                $char = $chars[$index]
                $index++
                if ($char -eq '\') {
                    $slashes = 1
                    while ($index -lt $chars.Length -and $chars[$index] -eq '\') {
                        $slashes++
                        $index++
                    }
                    if ($index -eq $chars.Length) {
                        [void]$builder.Append('\' * ($slashes * 2))
                    } elseif ($chars[$index] -eq '"') {
                        [void]$builder.Append('\' * (($slashes * 2) + 1))
                        [void]$builder.Append('"')
                        $index++
                    } else {
                        [void]$builder.Append('\' * $slashes)
                    }
                } elseif ($char -eq '"') {
                    [void]$builder.Append('\"')
                } else {
                    [void]$builder.Append($char)
                }
            }
            [void]$builder.Append('"')
            return $builder.ToString()
        }
    }
    return $Argument
}

function Format-ProcessArguments([string[]]$Argument) {
    $builder = [Text.StringBuilder]::new()
    foreach ($item in $Argument) {
        if ($builder.Length) { [void]$builder.Append(' ') }
        [void]$builder.Append((Format-ProcessArgument $item))
    }
    return $builder.ToString()
}

# Downloads $Url to $Directory\$FileName with resume support. Pass either a
# SHA-256 $Hash (versioned files) or $Publisher (rolling files).
function Receive-PackageFile([string]$Url, [string]$Hash, [string]$Publisher,
                             [string]$Directory, [string]$FileName) {
    [void][IO.Directory]::CreateDirectory($Directory)
    $file = Join-Path $Directory $FileName
    $part = "$file.part"
    # A builder can pre-stage large archives next to the EXE. Only use
    # these in the ordinary-user stage, and still check the local copy.
    if ($env:ALBERT_SETUP_EXE -and $Directory -eq "$env:LOCALAPPDATA\Albert\downloads") {
        $seed = Join-Path (Split-Path $env:ALBERT_SETUP_EXE) "downloads\$FileName"
        if (!(Test-Path -LiteralPath $file) -and (Test-Path -LiteralPath $seed -PathType Leaf)) {
            [IO.File]::Copy($seed, $file)
        }
    }
    if (Test-PackageFile $file $Hash $Publisher) { return $file }
    # A previous run may have finished the download but stopped before the rename.
    if (Test-PackageFile $part $Hash $Publisher) {
        Move-Item -LiteralPath $part -Destination $file -Force
        return $file
    }
    $downloadName = [IO.Path]::GetFileName($Url)
    if ($downloadName -eq 'OllamaSetup.exe') {
        Write-Host "Downloading Ollama. This is a large download and can take several minutes. Setup is still working. Please wait."
    } else {
        Write-Host "Downloading $downloadName. Setup is still working. Please wait."
    }
    $curl = "$env:SystemRoot\System32\curl.exe"
    $attempts = 5
    $fresh = $false
    $verified = $false
    $attempt = 0
    while ($attempt -lt $attempts) {
        $attempt++
        $resume = @()
        if ((Test-Path -LiteralPath $part -PathType Leaf) -and (Get-Item -LiteralPath $part).Length -gt 0) {
            $resume = @('--continue-at', '-')
            Write-Host "Resuming $FileName from $((Get-Item -LiteralPath $part).Length) bytes (attempt $attempt of $attempts)"
        }
        $curlArgs = @(
            '--disable', '--fail', '--location', '--proto', '=https',
            '--connect-timeout', '30', '--speed-limit', '512', '--speed-time', '120',
            '--progress-bar'
        ) + $resume + @('--output', $part, $Url)
        $proc = Start-Process -FilePath $curl -ArgumentList (Format-ProcessArguments $curlArgs) -NoNewWindow -PassThru
        $null = $proc.Handle
        $lastBytes = -1
        $lastReport = [datetime]::MinValue
        while (!$proc.HasExited) {
            Start-Sleep -Seconds 5
            $bytes = 0
            if (Test-Path -LiteralPath $part -PathType Leaf) {
                $bytes = (Get-Item -LiteralPath $part).Length
            }
            if ($bytes -ne $lastBytes -or ((Get-Date) - $lastReport).TotalSeconds -ge 15) {
                $mb = [math]::Round($bytes / 1MB, 1)
                if ($downloadName -eq 'OllamaSetup.exe') {
                    Write-Host "Still downloading Ollama: $mb MB so far. Setup is still working."
                } else {
                    Write-Host "Still downloading ${downloadName}: $mb MB so far. Setup is still working."
                }
                $lastBytes = $bytes
                $lastReport = Get-Date
            }
        }
        $proc.WaitForExit()
        $code = $proc.ExitCode
        if ($code -eq 0) {
            if (Test-PackageFile $part $Hash $Publisher) { $verified = $true; break }
            # The finished file failed verification: discard it and try one clean download.
            Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue
            if ($fresh) { break }
            $fresh = $true
            $attempt = 0
            Write-Warning "$FileName failed verification; downloading it again from the start."
            continue
        }
        if ($code -eq 33) {
            # Range not satisfiable or ranges unsupported: the partial file cannot be resumed.
            Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue
            if ($fresh) { break }
            $fresh = $true
            $attempt = 0
            Write-Warning "Could not resume $FileName; downloading it again from the start."
            continue
        }
        # Other errors (stall, timeout, dropped connection) keep $part for the next resume.
        if ($attempt -lt $attempts) {
            Write-Warning "Download of $FileName failed (curl exit $code); retrying."
            Start-Sleep -Seconds (5 * $attempt)
        }
    }
    if (!$verified) {
        if ($code -eq 0) { throw "Checksum or signature mismatch; refusing to install $Url" }
        throw "Download failed: $Url"
    }
    Move-Item -LiteralPath $part -Destination $file -Force
    return $file
}

function Get-PackageFile([string]$Url, [ValidatePattern('^[a-fA-F0-9]{64}$')][string]$Hash,
                         [string]$Directory, [string]$FileName = [IO.Path]::GetFileName($Url)) {
    return Receive-PackageFile $Url $Hash '' $Directory $FileName
}

# For downloads whose URL always serves the latest release, so no SHA-256 can be pinned.
function Get-SignedPackageFile([string]$Url, [string]$Publisher, [string]$Directory,
                               [string]$FileName = [IO.Path]::GetFileName($Url)) {
    return Receive-PackageFile $Url '' $Publisher $Directory $FileName
}

function Missing-Software([bool]$Complete) {
    $vc = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64' -ErrorAction SilentlyContinue
    if (!$vc.Installed -or [version]$vc.Version.TrimStart('v') -lt [version]'14.44.35211.0') { 'VC' }
    $python = Get-ItemProperty 'HKLM:\SOFTWARE\Python\PythonCore\3.12\InstallPath' -ErrorAction SilentlyContinue
    if (!$python.ExecutablePath -or !(Test-Path -LiteralPath $python.ExecutablePath) -or
        !(Test-Path -LiteralPath "$env:WINDIR\py.exe")) { 'Python' }
    if ($Complete) {
        if (!(Test-Path -LiteralPath "$env:ProgramFiles\eSpeak NG\libespeak-ng.dll")) { 'Speech' }
        if (!(Get-Service Tailscale -ErrorAction SilentlyContinue)) { 'Tailscale' }
    }
}
