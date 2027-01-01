"""Start Kokoro speech on Windows.

wyoming_kokoro_torch registers asyncio signal handlers, and Windows raises
NotImplementedError for that. Ignore those handlers here so the server can run.
The parent process still stops speech.
"""
import asyncio
import runpy
import sys


if sys.platform == "win32":
    def _add_signal_handler(self, sig, callback, *args):
        return None

    asyncio.AbstractEventLoop.add_signal_handler = _add_signal_handler

sys.argv[0] = "wyoming_kokoro_torch"
runpy.run_module("wyoming_kokoro_torch", run_name="__main__", alter_sys=True)
