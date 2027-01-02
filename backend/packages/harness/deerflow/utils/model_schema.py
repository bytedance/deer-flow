"""Isolated JSON Schema validation shared by extension calls and run results."""

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path


async def validate_model_schema(schema_json: str, content: str | None = None) -> bool:
    """Run CPU-bound JSON Schema work outside the Gateway process/GIL.

    A dedicated pipe-I/O thread also works with Windows' selector loop and cannot
    be starved by sync providers occupying asyncio's default executor. Admission
    bounds both these threads and child processes. Cancellation kills and reaps
    the child before this call releases its slot.
    """
    loop = asyncio.get_running_loop()
    finished = loop.create_future()
    cancelled = threading.Event()
    payload = schema_json + "\n"
    if content is not None:
        payload += json.dumps(content) + "\n"

    def work():
        status = b""
        try:
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
            with subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).with_name("model_schema_worker.py"))],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                **options,
            ) as process:
                try:
                    data = payload.encode("utf-8")
                    while not cancelled.is_set():
                        try:
                            status, _ = process.communicate(data, timeout=0.05)
                            break
                        except subprocess.TimeoutExpired:
                            data = None  # communicate retains pending input for the next poll.
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate()
        except Exception:
            pass  # Only fixed validation status crosses the public error boundary.
        finally:
            loop.call_soon_threadsafe(finished.set_result, status.split())

    threading.Thread(target=work, name="model-schema-validation", daemon=True).start()
    interrupted = False
    while not finished.done():
        try:
            await asyncio.shield(finished)
        except asyncio.CancelledError:
            interrupted = True
            cancelled.set()
    if interrupted:
        raise asyncio.CancelledError
    status = finished.result()
    if content is None and status in ([b"ready"], [b"invalid_schema"]):
        return status == [b"ready"]
    if content is not None and status in ([b"ready", b"valid"], [b"ready", b"invalid_output"]):
        return status == [b"ready", b"valid"]
    raise RuntimeError("Schema validator unavailable")
