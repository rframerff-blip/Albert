#requires -Version 7
# Optional live checks after /Core in a disposable Windows account. The
# prompts are synthetic and no model-selected tool is ever executed.
param([switch]$Provision)
$ErrorActionPreference = 'Stop'
$root = "$env:LOCALAPPDATA\Albert"
$app = "$root\app"
if (Test-Path -LiteralPath "$HOME\.config\hippocampus\secrets.env") {
    throw 'Use a disposable account without integrations.'
}
. "$app\windows\Environment.ps1"
. "$app\windows\installer\Packages.ps1"
. "$app\windows\installer\Database.ps1"
. "$app\windows\installer\Models.ps1"
Set-ModelDefaults
$env:OLLAMA_URL = 'http://127.0.0.1:11434'
$env:HF_HUB_OFFLINE = '1'
$env:OLLAMA_NO_CLOUD = '1'
if ($env:ALBERT_MODEL -ne $primaryModel -or $env:VISION_MODEL -ne $primaryModel -or
    $env:ALBERT_INTENT_MODEL -ne $edition.helper) { throw 'Remove custom model overrides before testing.' }
if ($Provision) {
    Install-Ollama
    foreach ($name in $installModels) { Install-Model $name }
} else {
    Start-LocalOllama
}
Start-Database
Check-Database
@'
import os
import time
import traceback
from pathlib import Path
import albert_windows
import psutil

print("Windows memory:", round(psutil.virtual_memory().total / 2**30, 1), "GiB")

albert_windows.prepare_profile()
import sentence_transformers
import hippocampus_ui
import phrasing
import vision_fallback as vision
from blueprints import voice
from PIL import Image, ImageDraw, ImageFont
from ollama import Client

voice.headless().warm()
voice.note_store.load_model()
client = Client(host="http://127.0.0.1:11434", timeout=300)
primary = voice.CFG["model"]
print("Installed app with embeddings resident:", primary, phrasing.MODEL)

def intent():
    result = phrasing.classify("Open the receipts screen please")
    parsed, reason = phrasing.validate(result["obj"])
    print("Intent:", result["error"] or reason or parsed["canonical"])
    assert not result["error"] and parsed and parsed["canonical"] == "Go to Receipts"
    assert result["ms"] <= phrasing.TIMEOUT_S * 1000, "Exceeded configured intent timeout"

def chat():
    # Match Albert's production request: this tag may consume an output
    # budget before emitting the final answer, even with think=False.
    reply = client.chat(model=primary, think=False, messages=[
        {"role":"user", "content":"What is 19 plus 23? Reply only with the number."}],
        options={"temperature":0})
    print("Answer:", reply.message.content, "tokens:", reply.eval_count, "stop:", reply.done_reason)
    assert reply.message.content.strip().rstrip(".") == "42"

def tool_selection():
    reply = client.chat(model=primary, think=False, tools=voice.TOOLS, messages=[
        {"role":"system", "content":voice.system_prompt()},
        {"role":"user", "content":"Create a note titled Test Garden with the body Water the roses."}],
        options={"temperature":0})
    calls = reply.message.tool_calls or []
    print("Tool choices (not executed):", [call.function.name for call in calls],
          "tokens:", reply.eval_count, "stop:", reply.done_reason)
    assert len(calls) == 1 and calls[0].function.name == "create_note"
    assert "roses" in str(calls[0].function.arguments.get("body", "")).lower()

def image_reading():
    image = Image.new("RGB", (1280,1024), "white")
    font = ImageFont.truetype(str(Path(os.environ["WINDIR"]) / "Fonts/arial.ttf"), 104)
    ImageDraw.Draw(image).text((140, 410), "CODE: 5729", fill="black", font=font)
    result = vision.vision_json('Read the number. Return JSON with just the key "code".',
                                [vision.image_to_b64(image)], url=os.environ["OLLAMA_URL"])
    print("Image code:", result.get("code"))
    assert str(result.get("code")) == "5729"

failures = []
for test in (intent, chat, tool_selection, image_reading):
    start = time.monotonic()
    try:
        test()
    except Exception:
        traceback.print_exc()
        failures.append(test.__name__)
    print(test.__name__, "FAIL" if test.__name__ in failures else "PASS",
          round(time.monotonic() - start, 1), "seconds;",
          round(psutil.virtual_memory().available / 2**20), "MiB available")
if failures:
    raise SystemExit("Failed: " + ", ".join(failures))
'@ | & $env:ALBERT_PYTHON -B -u -
if ($LASTEXITCODE) { throw "Live model tests failed: $LASTEXITCODE" }
Write-Host 'Live model tests passed.'
