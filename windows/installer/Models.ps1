# Run only as the desktop user. Both Ollama and llama.cpp use the same
# local model bytes. Never start a second inference server on the same port.
$edition = Get-Content -LiteralPath "$PSScriptRoot\edition.json" -Raw | ConvertFrom-Json
$primaryModel = $edition.model
$installModels = @($edition.helper, $primaryModel)

function Set-ModelDefaults {
    Invoke-GpuSwitch
    # Called after Environment.ps1, so explicit per-user settings still win.
    if (!$env:ALBERT_MODEL) { $env:ALBERT_MODEL = $primaryModel }
    if (!$env:VISION_MODEL) { $env:VISION_MODEL = $primaryModel }
    if (!$env:ALBERT_INTENT_MODEL) { $env:ALBERT_INTENT_MODEL = $edition.helper }
    if (!$env:ALBERT_EXTRACTION_MODEL) { $env:ALBERT_EXTRACTION_MODEL = $edition.helper }
    if ($edition.edition -eq 'VL-4B') {
        # Allow a cold CPU load instead of pinning the helper alongside the VLM.
        if (!$env:ALBERT_INTENT_KEEP_ALIVE) { $env:ALBERT_INTENT_KEEP_ALIVE = '0s' }
        if (!$env:ALBERT_INTENT_TIMEOUT) { $env:ALBERT_INTENT_TIMEOUT = '120' }   # was 60; raised 2026-12-19
    }
}

$env:OLLAMA_HOST = '127.0.0.1:11434'
$env:OLLAMA_MAX_LOADED_MODELS = '1'
$env:OLLAMA_NUM_PARALLEL = '1'
if ($edition.edition -eq 'VL-4B') {
    if (!$env:OLLAMA_CONTEXT_LENGTH) { $env:OLLAMA_CONTEXT_LENGTH = '4096' }
    if (!$env:OLLAMA_KEEP_ALIVE) { $env:OLLAMA_KEEP_ALIVE = '60s' }
}
$env:ALBERT_LLAMA_BIN = "$root\llama\llama-server.exe"
$env:ALBERT_MODELS_DIR = "$root\models"
$env:PHONEMIZER_ESPEAK_LIBRARY = "$env:ProgramFiles\eSpeak NG\libespeak-ng.dll"
$ollama = "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe"
if (!(Test-Path -LiteralPath $ollama)) {
    $found = Get-Command ollama.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) { $ollama = $found.Source }
}
$env:ALBERT_OLLAMA_BIN = $ollama

if (!$env:OLLAMA_IGPU_ENABLE) { $env:OLLAMA_IGPU_ENABLE = '1' }

function Invoke-GpuSwitch {
    # Detect GPU (iGPU vs discrete/eGPU), pick profile, and persist Ollama settings
    # to the Windows User environment so Ollama's tray app reads them on every login.
    $appRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
    $script = Join-Path $appRoot 'gpu_switch.py'
    $py = $null
    if ($env:ALBERT_PYTHON -and (Test-Path -LiteralPath $env:ALBERT_PYTHON -PathType Leaf)) {
        $py = $env:ALBERT_PYTHON
    } elseif (Test-Path -LiteralPath (Join-Path $appRoot '.venv-win\Scripts\python.exe') -PathType Leaf) {
        $py = Join-Path $appRoot '.venv-win\Scripts\python.exe'
    } else {
        $cmd = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { $py = $cmd.Source }
    }
    if ($py -and (Test-Path -LiteralPath $script -PathType Leaf)) {
        try {
            $raw = & $py -B $script --apply --edition $edition.edition --json 2>$null
            if ($LASTEXITCODE -eq 0 -and $raw) {
                $res = ($raw -join [Environment]::NewLine) | ConvertFrom-Json
                if ($res.profile -and $res.profile.ollama_env) {
                    foreach ($prop in $res.profile.ollama_env.PSObject.Properties) {
                        if ($null -eq $prop.Value) {
                            Remove-Item -Path ("Env:" + $prop.Name) -ErrorAction SilentlyContinue
                        } else {
                            Set-Item -Path ("Env:" + $prop.Name) -Value ([string]$prop.Value)
                        }
                    }
                }
                if ($res.summary) { Write-Host $res.summary }
                return
            }
        } catch {
            Write-Warning "GPU switch check fell back to defaults: $_"
        }
    }
    # Fallback before Python is installed: ensure Vulkan/iGPU settings persist for Ollama tray app.
    if (!$env:OLLAMA_VULKAN) { $env:OLLAMA_VULKAN = '1' }
    if (!$env:OLLAMA_IGPU_ENABLE) { $env:OLLAMA_IGPU_ENABLE = '1' }
    if ($IsWindows) {
        try {
            if (![Environment]::GetEnvironmentVariable('OLLAMA_VULKAN', 'User')) {
                [Environment]::SetEnvironmentVariable('OLLAMA_VULKAN', $env:OLLAMA_VULKAN, 'User')
            }
            if (![Environment]::GetEnvironmentVariable('OLLAMA_IGPU_ENABLE', 'User')) {
                [Environment]::SetEnvironmentVariable('OLLAMA_IGPU_ENABLE', $env:OLLAMA_IGPU_ENABLE, 'User')
            }
        } catch { }
    }
}


function Wait-LocalOllama([int]$Seconds) {
    $deadline = [datetime]::UtcNow.AddSeconds($Seconds)
    while ($true) {
        try { if ((Invoke-RestMethod "http://$env:OLLAMA_HOST/api/version" -TimeoutSec 3).version) { return $true } } catch { }
        if ([datetime]::UtcNow -ge $deadline) { return $false }
        Start-Sleep -Seconds 1
    }
}

function Start-LocalOllama {
    param([switch]$JustInstalled)

    Invoke-GpuSwitch
    $running = $false
    try {
        $response = Invoke-RestMethod 'http://127.0.0.1:11434/api/version' -Method Get -TimeoutSec 3 -ErrorAction Stop
        $running = [bool]($response -and $response.version)
    } catch { }

    if (!$running) {
        # The Ollama tray app may still be starting its server, particularly
        # right after installation. Give it time to answer before starting one.
        $pending = [bool]$JustInstalled
        if (!$pending) {
            foreach ($proc in @(Get-Process -Name 'ollama app', 'ollama' -ErrorAction SilentlyContinue)) {
                try {
                    if (([datetime]::Now - $proc.StartTime).TotalSeconds -lt 60) {
                        $pending = $true
                        break
                    }
                } catch { }
            }
        }
        if ($pending) { $running = Wait-LocalOllama 30 }
    }
    if ($running) {
        Write-Host 'Ollama is already running.'
        return
    }

    # Ollama's installer also starts its own server. When that one takes the
    # port first, the server started here exits at once, so its exit is not a
    # failure: keep waiting for whichever server answers.
    $null = Start-Process -FilePath $ollama -ArgumentList 'serve' -WindowStyle Minimized -PassThru `
        -RedirectStandardError "$root\ollama.log"
    if (!(Wait-LocalOllama 120)) { throw "Local Ollama did not start. See $root\ollama.log" }
}

function Install-Ollama {
    $justInstalled = $false
    if (!(Test-Path -LiteralPath $ollama)) {
        $setup = Get-PackageFile 'https://github.com/ollama/ollama/releases/download/v0.40.22/OllamaSetup.exe' `
            '540e14f8a23d49aa0af3fdcd558e920834482b0c8dfcb8d61ae6356a923dd988' "$root\downloads"
        $process = Start-Process $setup -ArgumentList '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-' -PassThru
        $process.WaitForExit()
        if ($process.ExitCode -or !(Test-Path -LiteralPath $ollama)) { throw 'Ollama installation failed.' }
        $justInstalled = $true
    }
    Write-Host 'If a Welcome to Ollama screen appears, click Continue, then close that screen with the X. Setup keeps going.'
    Start-LocalOllama -JustInstalled:$justInstalled
}

function Install-Llama {
    if (Test-Path -LiteralPath $env:ALBERT_LLAMA_BIN) { return }
    $zip = Get-PackageFile 'https://github.com/ggml-org/llama.cpp/releases/download/b13335/llama-b13335-bin-win-vulkan-x64.zip' `
        'fa8d292503cb37e6962828649550eeef45418c5ebb31a8503a1fef11199174cf' "$root\downloads"
    $folder = Join-Path $root ("llama-" + [guid]::NewGuid())
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $folder)
    $server = Get-ChildItem -LiteralPath $folder -Recurse -File -Filter llama-server.exe | Select-Object -First 1
    if (!$server) { throw 'The llama.cpp archive did not include llama-server.exe.' }
    [IO.Directory]::Move($server.DirectoryName, "$root\llama")
    & $env:ALBERT_LLAMA_BIN --version
    if ($LASTEXITCODE) { throw 'llama-server.exe failed to load. Check the graphics driver and Vulkan runtime.' }
}

function Install-Model([string]$Name) {
    if (!(Wait-LocalOllama 120)) { throw "Ollama is not answering, so $Name was not installed." }
    $tags = (Invoke-RestMethod "http://$env:OLLAMA_HOST/api/tags" -TimeoutSec 60).models
    if ($Name -notin $tags.name) {
        Write-Host "Downloading $Name. This can take several minutes. Setup is still working. Please wait."
        $proc = Start-Process -FilePath $ollama -ArgumentList @('pull', $Name) -NoNewWindow -PassThru
        $null = $proc.Handle
        while (!$proc.HasExited) {
            Start-Sleep -Seconds 10
            if (!$proc.HasExited) {
                Write-Host "Still downloading $Name. Setup is still working."
            }
        }
        $proc.WaitForExit()
        if ($proc.ExitCode) { throw "Ollama could not pull $Name" }
    }
    $info = Invoke-RestMethod "http://$env:OLLAMA_HOST/api/show" -Method Post -ContentType 'application/json' `
        -Body (@{model=$Name} | ConvertTo-Json) -TimeoutSec 60
    if ($Name -eq $primaryModel -and ('tools' -notin $info.capabilities -or 'vision' -notin $info.capabilities)) {
        throw "The installed $Name tag does not advertise tools and vision. Check the model before replacing it."
    }
    $store = if ($env:OLLAMA_MODELS) { $env:OLLAMA_MODELS } else { "$HOME\.ollama\models" }
    $model, $tag = $Name.Split(':')
    $manifest = Get-Content -LiteralPath "$store\manifests\registry.ollama.ai\library\$model\$tag" -Raw | ConvertFrom-Json
    [void][IO.Directory]::CreateDirectory($env:ALBERT_MODELS_DIR)
    $linked = $false
    foreach ($layer in $manifest.layers) {
        $prefix = switch ($layer.mediaType) {
            'application/vnd.ollama.image.model' { '' }
            'application/vnd.ollama.image.projector' { 'mmproj-' }
            default { $null }
        }
        if ($null -eq $prefix) { continue }
        if ($layer.digest -notmatch '^sha256:[a-f0-9]{64}$') { throw 'Invalid model digest.' }
        $blob = "$store\blobs\$($layer.digest.Replace(':','-'))"
        $stream = [IO.File]::OpenRead($blob)
        try { $magic = [byte[]]::new(4); [void]$stream.Read($magic,0,4) } finally { $stream.Dispose() }
        if ([Text.Encoding]::ASCII.GetString($magic) -ne 'GGUF') { throw "$Name is not GGUF; cannot share with llama.cpp." }
        $dest = "$env:ALBERT_MODELS_DIR\$prefix$model-$tag.gguf"
        if (!(Test-Path -LiteralPath $dest)) {
            New-Item -ItemType HardLink -Path $dest -Target $blob | Out-Null
        } elseif ((Get-FileHash -LiteralPath $dest).Hash -ne $layer.digest.Substring(7)) {
            throw "$dest differs from Ollama; refusing to replace it."
        }
        if (!$prefix) { $linked = $true }
    }
    if (!$linked) { throw "No shared model weights found for $Name" }
}

function Install-Speaker {
    $target = "$HOME\voice\models\wespeaker_voxceleb_resnet34_LM.onnx"
    if (!(Test-Path -LiteralPath $target)) {
        $file = Get-PackageFile 'https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/f0c48c298fd835726c27956a5d617bad7115627e/voxceleb_resnet34_LM.onnx' `
            '7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068' "$root\downloads"
        [void][IO.Directory]::CreateDirectory((Split-Path $target))
        [IO.File]::Copy($file, $target)
    }
}
