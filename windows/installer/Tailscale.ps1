#requires -Version 7
# Tailscale phone access for Albert. Publishes the local Albert
# (http://127.0.0.1:5001) on this edition's own tailnet-only HTTPS port using
# Tailscale Serve. Never enables Funnel and never resets other Serve entries.

$script:AlbertTarget = 'http://127.0.0.1:5001'
$script:AlbertServePorts = [ordered]@{ '35B' = 443; 'V1-8' = 8443; 'VL-4B' = 10000 }

function Get-AlbertServePort([string]$Edition) {
    if (!$script:AlbertServePorts.Contains($Edition)) { throw "No Tailscale port is defined for edition '$Edition'." }
    return [int]$script:AlbertServePorts[$Edition]
}

function Find-Tailscale {
    $x86 = [Environment]::GetEnvironmentVariable('ProgramFiles(x86)')
    foreach ($candidate in @("$env:ProgramFiles\Tailscale\tailscale.exe", "$x86\Tailscale\tailscale.exe")) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $candidate }
    }
    $command = Get-Command tailscale.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    return $null
}

# Runs tailscale.exe with a hard time limit so setup cannot hang on it.
function Invoke-Tailscale([string]$Exe, [string[]]$Arguments, [int]$TimeoutSec = 60) {
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $Exe
    foreach ($argument in $Arguments) { $info.ArgumentList.Add($argument) }
    $info.UseShellExecute = $false
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.CreateNoWindow = $true
    $process = [Diagnostics.Process]::Start($info)
    $stdout = $process.StandardOutput.ReadToEndAsync()
    $stderr = $process.StandardError.ReadToEndAsync()
    if (!$process.WaitForExit($TimeoutSec * 1000)) {
        try { $process.Kill($true) } catch { }
        return [pscustomobject]@{ ExitCode = -1; Output = "tailscale $($Arguments -join ' ') did not finish within $TimeoutSec seconds."; TimedOut = $true }
    }
    $process.WaitForExit()
    $text = (($stdout.Result, $stderr.Result) | Where-Object { $_ }) -join [char]10
    return [pscustomobject]@{ ExitCode = $process.ExitCode; Output = $text.Trim(); TimedOut = $false }
}

function Get-TailscaleState([string]$Exe) {
    $result = Invoke-Tailscale $Exe @('status', '--json') 30
    try { return $result.Output | ConvertFrom-Json } catch { return $null }
}

# Returns the Serve configuration, or $null when it cannot be read.
function Get-ServeConfig([string]$Exe) {
    $result = Invoke-Tailscale $Exe @('serve', 'status', '--json') 30
    if ($result.ExitCode -ne 0) { return $null }
    if (!$result.Output) { return [pscustomobject]@{} }
    try { return $result.Output | ConvertFrom-Json } catch { return $null }
}

function Get-JsonProperty($Object, [string]$Name) {
    if ($null -eq $Object) { return $null }
    $property = $Object.PSObject.Properties[$Name]
    if ($property) { return $property.Value }
    return $null
}

# Describes what a Serve port currently does: 'free', 'albert', or 'other'.
function Get-ServePortUse($Config, [int]$Port) {
    $tcp = Get-JsonProperty $Config.TCP "$Port"
    $web = $null
    if ($Config.Web) {
        foreach ($property in $Config.Web.PSObject.Properties) {
            if ($property.Name -match ":$Port`$") { $web = $property.Value }
        }
    }
    $funnel = $false
    if ($Config.AllowFunnel) {
        foreach ($property in $Config.AllowFunnel.PSObject.Properties) {
            if ($property.Name -match ":$Port`$" -and $property.Value) { $funnel = $true }
        }
    }
    if (!$tcp -and !$web) { return [pscustomobject]@{ Use = 'free'; Funnel = $funnel; Detail = '' } }
    $handlers = Get-JsonProperty $web 'Handlers'
    $root = Get-JsonProperty $handlers '/'
    $proxy = Get-JsonProperty $root 'Proxy'
    $others = @()
    if ($handlers) { $others = @($handlers.PSObject.Properties | Where-Object Name -ne '/') }
    $https = [bool](Get-JsonProperty $tcp 'HTTPS')
    if ($proxy -and $https -and !$others.Count -and ($proxy.TrimEnd('/') -eq $script:AlbertTarget)) {
        return [pscustomobject]@{ Use = 'albert'; Funnel = $funnel; Detail = $proxy }
    }
    $detail = if ($proxy) { "proxy $proxy" } elseif ($web) { 'another web configuration' } else { 'a TCP forwarder' }
    return [pscustomobject]@{ Use = 'other'; Funnel = $funnel; Detail = $detail }
}

# Snapshot of every Serve entry except the edition port, to confirm nothing else changed.
function Get-ServePortSnapshot($Config, [int]$ExceptPort) {
    $snapshot = [ordered]@{}
    if ($Config.TCP) {
        foreach ($property in $Config.TCP.PSObject.Properties) {
            if ($property.Name -ne "$ExceptPort") { $snapshot["TCP:$($property.Name)"] = $property.Value | ConvertTo-Json -Compress -Depth 10 }
        }
    }
    if ($Config.Web) {
        foreach ($property in $Config.Web.PSObject.Properties) {
            if ($property.Name -notmatch ":$ExceptPort`$") { $snapshot["Web:$($property.Name)"] = $property.Value | ConvertTo-Json -Compress -Depth 10 }
        }
    }
    return ($snapshot | ConvertTo-Json -Compress)
}

function Format-AlbertPhoneUrl([string]$DnsName, [int]$Port) {
    $name = $DnsName.TrimEnd('.')
    if ($Port -eq 443) { return "https://$name" }
    return "https://$($name):$Port"
}

# Configures Tailscale Serve for this edition. Returns Ok, Url, Port, Message.
function Set-AlbertPhoneAccess([string]$Edition, [string]$Exe = (Find-Tailscale), [int]$SignInWaitSec = 180) {
    $port = Get-AlbertServePort $Edition
    $setup = "AlbertSetup$Edition.exe"
    $fail = { param($Message) [pscustomobject]@{ Ok = $false; Url = $null; Port = $port; Message = $Message } }
    if (!$Exe) {
        return & $fail "Tailscale is not installed. Run $setup again to install it and set up phone access."
    }
    $state = Get-TailscaleState $Exe
    if (!$state) { return & $fail 'Tailscale did not answer. Check that the Tailscale service is running, then rerun setup.' }

    if ($state.BackendState -eq 'Stopped') {
        Write-Host 'Tailscale is switched off; turning it on.'
        $null = Invoke-Tailscale $Exe @('up', '--timeout=60s') 75
        $state = Get-TailscaleState $Exe
    }
    if (!$state -or $state.BackendState -ne 'Running') {
        # Not signed in (NeedsLogin / NoState) or still starting. Start sign-in
        # without waiting forever; tailscale up prints and opens the login page.
        $now = if ($state) { $state.BackendState } else { 'unknown' }
        Write-Host "Tailscale is not connected (state: $now). Starting Tailscale sign-in."
        Write-Host "Tailscale needs you to sign in. Setup waits up to $SignInWaitSec seconds."
        $upInfo = [Diagnostics.ProcessStartInfo]::new()
        $upInfo.FileName = $Exe
        $upInfo.ArgumentList.Add('up')
        $upInfo.ArgumentList.Add("--timeout=$($SignInWaitSec)s")
        $upInfo.UseShellExecute = $false
        $upInfo.RedirectStandardOutput = $true
        $upInfo.RedirectStandardError = $true
        $upInfo.CreateNoWindow = $true
        $upProc = [Diagnostics.Process]::Start($upInfo)
        $upOut = $upProc.StandardOutput.ReadToEndAsync()
        $upErr = $upProc.StandardError.ReadToEndAsync()
        $loginUrl = $null
        for ($i = 0; $i -lt 20 -and !$loginUrl; $i++) {
            $waiting = Get-TailscaleState $Exe
            if ($waiting -and $waiting.AuthURL) { $loginUrl = [string]$waiting.AuthURL }
            elseif ($upProc.HasExited) { break }
            else { Start-Sleep -Seconds 1 }
        }
        if (!$loginUrl) {
            $printed = (($upOut.Result, $upErr.Result) | Where-Object { $_ }) -join [char]10
            if ($printed -match 'https://login\.tailscale\.com/\S+') { $loginUrl = $Matches[0] }
        }
        if ($loginUrl) {
            Write-Host "Opening the Tailscale sign-in page: $loginUrl"
            Write-Host 'Sign in there. If the browser does not open, copy that address into your browser.'
            try { Start-Process $loginUrl } catch {
                Write-Host "Could not open the browser. Open this address yourself: $loginUrl"
            }
        } else {
            Write-Host 'Tailscale did not give a sign-in page. Open Tailscale from the tray and sign in.'
        }
        if (!$upProc.WaitForExit(($SignInWaitSec + 15) * 1000)) {
            try { $upProc.Kill($true) } catch { }
        }
        $state = Get-TailscaleState $Exe
        if (!$state -or $state.BackendState -ne 'Running') {
            $now = if ($state) { $state.BackendState } else { 'unknown' }
            $url = if ($state -and $state.AuthURL) { " Sign-in page: $($state.AuthURL)" } else { '' }
            return & $fail ("Tailscale sign-in is not finished (state: $now).$url Sign in to Tailscale " +
                "(Tailscale icon in the tray, or run tailscale up), then run $setup again. " +
                "The rerun sets up phone access on port $port automatically.")
        }
    }

    $dns = $state.Self.DNSName
    if (!$dns) { return & $fail "Tailscale did not report this computer's name. Rerun setup later." }
    if ($state.CertDomains -and ($dns.TrimEnd('.') -notin @($state.CertDomains))) {
        Write-Warning 'HTTPS certificates may not be enabled for this tailnet (admin console, DNS, HTTPS Certificates).'
    }

    $before = Get-ServeConfig $Exe
    if ($null -eq $before) { return & $fail 'Could not read the Tailscale Serve configuration. Rerun setup later.' }
    $use = Get-ServePortUse $before $port
    $url = Format-AlbertPhoneUrl $dns $port
    if ($use.Use -eq 'other') {
        return & $fail ("Tailscale port $port is already used by $($use.Detail). Setup left it unchanged. " +
            "Free that port or change the existing Serve entry, then run $setup again.")
    }
    if ($use.Funnel) {
        return & $fail ("Tailscale port $port is shared publicly with Funnel. Setup left it unchanged. " +
            "Turn Funnel off for port $port, then run $setup again.")
    }
    if ($use.Use -eq 'albert') {
        Write-Host "Tailscale Serve already shares Albert on port $port."
        return [pscustomobject]@{ Ok = $true; Url = $url; Port = $port; Message = "Phone access from your tailnet (tailnet only): $url" }
    }

    Write-Host "Setting up Tailscale Serve: port $port -> $script:AlbertTarget (tailnet only)"
    $serve = Invoke-Tailscale $Exe @('serve', '--bg', '--yes', "--https=$port", $script:AlbertTarget) 120
    $after = Get-ServeConfig $Exe
    if ($null -eq $after) { return & $fail 'Could not read the Tailscale Serve configuration after setup.' }
    if ((Get-ServePortSnapshot $before $port) -ne (Get-ServePortSnapshot $after $port)) {
        Write-Warning 'Other Tailscale Serve entries changed during setup. Check with: tailscale serve status'
    }
    $check = Get-ServePortUse $after $port
    if ($check.Use -ne 'albert') {
        $reason = if ($serve.Output) { $serve.Output -replace '\s+', ' ' } else { "exit $($serve.ExitCode)" }
        if ($reason -match 'HTTPS|certificate') {
            $reason += ' Enable HTTPS certificates in the Tailscale admin console (DNS, HTTPS Certificates).'
        }
        return & $fail "Tailscale Serve did not start on port $($port): $reason. Run $setup again to retry."
    }
    if ($check.Funnel) {
        return & $fail "Tailscale port $port is exposed with Funnel. Turn Funnel off: tailscale funnel --https=$port off"
    }
    return [pscustomobject]@{ Ok = $true; Url = $url; Port = $port; Message = "Phone access from your tailnet (tailnet only): $url" }
}

# llama.cpp phone access. Windows keeps llama.cpp on 127.0.0.1:8080. Tailscale
# Serve forwards tailnet TCP port 8080 to it, so a phone on the tailnet can open
# http://<this PC's tailnet name>:8080. Tailnet only: never enables Funnel, never
# resets other Serve entries, and never replaces a different entry on TCP 8080.
$script:LlamaPort = 8080
$script:LlamaTarget = 'tcp://127.0.0.1:8080'

# Returns 'shared', 'other', 'missing', or 'unknown'.
function Get-AlbertLlamaRouteState([string]$Exe) {
    $config = Get-ServeConfig $Exe
    if ($null -eq $config) { return 'unknown' }
    $tcp = Get-JsonProperty $config 'TCP'
    $entry = Get-JsonProperty $tcp "$script:LlamaPort"
    if ($null -eq $entry) { return 'missing' }
    $forward = [string](Get-JsonProperty $entry 'TCPForward')
    if ($forward -in @('127.0.0.1:8080', 'localhost:8080')) { return 'shared' }
    return 'other'
}

# Adds the forward when it is missing. Returns Ok and Message; never throws.
function Set-AlbertLlamaPhoneAccess([string]$Exe = (Find-Tailscale)) {
    try {
        if (!$Exe) { return [pscustomobject]@{ Ok = $false; Message = 'Tailscale is not installed; llama.cpp phone access was not set up.' } }
        $state = Get-AlbertLlamaRouteState $Exe
        if ($state -eq 'missing') {
            $null = Invoke-Tailscale $Exe @('serve', '--bg', '--yes', "--tcp=$script:LlamaPort", $script:LlamaTarget) 60
            $state = Get-AlbertLlamaRouteState $Exe
        }
        switch ($state) {
            'shared' { return [pscustomobject]@{ Ok = $true; Message = 'llama.cpp chat is shared with your phone on tailnet TCP port 8080 (tailnet only).' } }
            'other' { return [pscustomobject]@{ Ok = $false; Message = 'Tailscale TCP port 8080 is used by another Serve entry; it was left unchanged.' } }
            default { return [pscustomobject]@{ Ok = $false; Message = 'Could not confirm the Tailscale route for llama.cpp phone access.' } }
        }
    } catch {
        return [pscustomobject]@{ Ok = $false; Message = "llama.cpp phone access was not set up: $_" }
    }
}
