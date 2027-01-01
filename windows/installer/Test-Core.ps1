#requires -Version 7
# Run under a clean non-admin test account after AlbertSetup.exe /Core.
# No desktop, microphone, model server, cloud account, or writes to app tables.
param([ValidateSet('qwen3.6:35b','qwen3-vl:8b','qwen3-vl:4b')][string]$ExpectedModel)
$ErrorActionPreference = 'Stop'
$root = "$env:LOCALAPPDATA\Albert"
$app = "$root\app"
Set-Location -LiteralPath $app
if (Test-Path -LiteralPath "$HOME\.config\hippocampus\secrets.env") {
    throw 'Use a disposable account without configured integrations.'
}
. "$app\windows\Environment.ps1"
. "$app\windows\installer\Database.ps1"
. "$app\windows\installer\Models.ps1"
Set-ModelDefaults
if (!$ExpectedModel) { $ExpectedModel = $primaryModel }
$helper = if ($ExpectedModel -eq 'qwen3-vl:4b') { 'qwen2.5:1.5b' } else { 'qwen2.5:latest' }
if (($installModels -join ',') -cne "$helper,$ExpectedModel") { throw 'Unexpected model list' }
$env:ALBERT_TEST_EXPECTED = $ExpectedModel
$env:ALBERT_TEST_HELPER = $helper
if ($ExpectedModel -ne 'qwen3.6:35b' -and
    !(Get-Content -LiteralPath "$root\Next steps.txt" -Raw).Contains('performance notice')) {
    throw 'Missing performance disclaimer'
}
Start-Database
Check-Database
$wsh = New-Object -ComObject WScript.Shell
foreach ($folder in @([Environment]::GetFolderPath('DesktopDirectory'), "$([Environment]::GetFolderPath('Programs'))\Albert")) {
    $link = $wsh.CreateShortcut("$folder\Albert.lnk")
    if (!(Test-Path -LiteralPath $link.TargetPath) -or !$link.Arguments.Contains("$app\windows\installer\Launch.ps1")) {
        throw "Invalid Albert shortcut in $folder"
    }
}
Write-Host 'Desktop and Start menu shortcuts verified.'
if ($ExpectedModel -eq 'qwen3-vl:4b') {
    $voiceLink = $wsh.CreateShortcut("$([Environment]::GetFolderPath('Programs'))\Albert\Start Albert Voice.lnk")
    $stopLink = $wsh.CreateShortcut("$([Environment]::GetFolderPath('DesktopDirectory'))\Stop Albert Voice.lnk")
    if ($edition.speechOnDemand -or !$voiceLink.Arguments.EndsWith(' -SpeechOnly') -or !$stopLink.Arguments.EndsWith(' -StopSpeech')) {
        throw 'Missing VL-4B voice start or stop shortcut'
    }
    Write-Host 'VL-4B voice start and stop shortcuts verified.'
}

# Exercise the Ollama-to-llama.cpp handoff with tiny synthetic files. Never
# contact an existing Ollama server, change its model store or load weights.
& {
    $root = Join-Path $env:TEMP ("AlbertModelTest-" + [guid]::NewGuid())
    $previous = $env:OLLAMA_MODELS
    try {
        . "$app\windows\installer\Models.ps1"
        $env:OLLAMA_MODELS = "$root\store"
        $family, $variant = $ExpectedModel.Split(':')
        $manifest = "$env:OLLAMA_MODELS\manifests\registry.ollama.ai\library\$family"
        $blobs = "$env:OLLAMA_MODELS\blobs"
        [void][IO.Directory]::CreateDirectory($manifest)
        [void][IO.Directory]::CreateDirectory($blobs)
        function Invoke-RestMethod {
            @{models=@(@{name=$ExpectedModel}); capabilities=@('tools','vision')}
        }
        $layers = foreach ($type in 'model','projector','template') {
            Set-Content -LiteralPath "$root\data" -Value "GGUF-$type" -Encoding ascii
            $digest = (Get-FileHash -LiteralPath "$root\data").Hash.ToLowerInvariant()
            Move-Item -LiteralPath "$root\data" -Destination "$blobs\sha256-$digest"
            @{mediaType="application/vnd.ollama.image.$type"; digest="sha256:$digest"}
        }
        @{layers=$layers} | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath "$manifest\$variant"
        Install-Model $ExpectedModel
        Install-Model $ExpectedModel
        foreach ($prefix in '', 'mmproj-') {
            $file = Get-Item -LiteralPath "$root\models\${prefix}$family-$variant.gguf"
            if ($file.LinkType -ne 'HardLink') { throw "Expected a hard link: $file" }
        }
        Write-Host 'Synthetic model and projector hard links verified.'
    } finally {
        $env:OLLAMA_MODELS = $previous
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
}
$env:HF_HUB_OFFLINE = '1'
@'
import os
import sys
import threading
from urllib.request import urlopen
from unittest.mock import patch
from werkzeug.serving import make_server
import albert_windows

# Run the Windows entry point, but intercept Flask's listen so this works
# while another Albert is using 5001. Let the actual warm-up run to completion.
def smoke(server, **options):
    assert options["host"] == "127.0.0.1" and options["port"] == 5001
    from blueprints import voice, receipts
    import phrasing, purchasing_ingest, vision_fallback, lab_intake
    expected = os.environ["ALBERT_TEST_EXPECTED"]
    assert voice.CFG["model"] == vision_fallback.VISION_MODEL == purchasing_ingest.MODEL == expected
    assert phrasing.MODEL == lab_intake.CFG["model"] == receipts.CFG["model"] == os.environ["ALBERT_TEST_HELPER"]
    if expected == "qwen3-vl:4b":
        assert phrasing.TIMEOUT_S == 60 and os.environ["ALBERT_INTENT_KEEP_ALIVE"] == "0s"
    print("Chat, vision and purchasing:", expected, "Intent, labs and receipts:", phrasing.MODEL)
    for thread in threading.enumerate():
        if thread.name == "albert-warm":
            thread.join(timeout=120)
            assert not thread.is_alive(), "warm-up timed out"
    # Let Windows choose a free local port, leaving the original Albert alone.
    with make_server(options["host"], 0, server) as http:
        worker = threading.Thread(target=http.serve_forever, daemon=True)
        worker.start()
        try:
            with urlopen(f"http://127.0.0.1:{http.server_port}/", timeout=15) as page:
                assert page.status == 200 and b"<title>Hippocampus</title>" in page.read()
        finally:
            http.shutdown()
            worker.join()
    with server.test_client() as client:
        for path in ("/", "/notes/", "/patients", "/llm/", "/money/rules", "/voice", "/calendar/"):
            response = client.get(path)
            assert response.status_code == 200, (path, response.status_code)
            print(path, response.status_code)
        assert client.get("/api/voice/health").get_json()["headless_warm"]
        import note_store
        assert len(note_store.load_model().encode("Installer smoke test")) == 384

sys.argv = ["albert_windows.py"]
with patch("albert_windows.listening", return_value=False), patch("flask.Flask.run", smoke):
    albert_windows.main()
'@ | & $env:ALBERT_PYTHON -B -X faulthandler -
if ($LASTEXITCODE) { throw "Installed application smoke test failed: $LASTEXITCODE" }
Write-Host 'Installed application smoke test passed.'
