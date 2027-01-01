param([switch]$Core, [switch]$Full)
. "$PSScriptRoot\Packages.ps1"

function Install-Binary($File, $Options) {
    if ($File.EndsWith('.msi')) {
        $Options = "/i `"$File`" /qn /norestart"
        $File = "$env:WINDIR\System32\msiexec.exe"
    }
    $result = Start-Process -FilePath $File -ArgumentList $Options -PassThru -Wait
    if ($result.ExitCode -eq 3010) { $script:reboot = $true }
    elseif ($result.ExitCode -ne 0) { throw "$File failed: $($result.ExitCode)" }
}

$reboot = $false
foreach ($item in (Missing-Software $Full)) {
    Write-Host "Installing $item"
    switch ($item) {
        VC {
            $file = Get-PackageFile 'https://download.visualstudio.microsoft.com/download/pr/ced55bd0-7b56-4221-832d-ba87f2f40e8c/CC0FF0EB1DC3F5188AE6300FAEF32BF5BEEBA4BDD6E8E445A9184072096B713B/VC_redist.x64.exe' `
                'cc0ff0eb1dc3f5188ae6300faef32bf5beeba4bdd6e8e445a9184072096b713b' $PSScriptRoot
            Install-Binary $file '/install /quiet /norestart'
        }
        Python {
            $file = Get-PackageFile 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe' `
                '67b5635e80ea51072b87941312d00ec8927c4db9ba18938f7ad2d27b328b95fb' $PSScriptRoot
            Install-Binary $file '/quiet InstallAllUsers=1 Include_launcher=1 InstallLauncherAllUsers=1 Include_test=0'
        }
        Speech {
            $file = Get-PackageFile 'https://github.com/espeak-ng/espeak-ng/releases/download/1.52.0/espeak-ng.msi' `
                '7f673c709ea5dd579d3b5ebb98688cc575328a6ab7438d2bc405b88cedaeafb9' $PSScriptRoot
            Install-Binary $file
        }
        Tailscale {
            $file = Get-PackageFile 'https://pkgs.tailscale.com/stable/tailscale-setup-1.106.6-amd64.msi' `
                '9b7bef47bc3b6eb717118fc591413321eb0737c59b801c5347ec71dd25cab38b' $PSScriptRoot
            Install-Binary $file
        }
    }
}
if ($reboot) { exit 3010 }
