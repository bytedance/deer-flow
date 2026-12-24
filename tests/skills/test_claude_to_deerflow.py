"""Offline regressions for the claude-to-deerflow helper scripts.

A fake ``curl`` on PATH stands in for the Gateway. Like the real one, it
rejects API calls that carry no credential (403 CSRF for POST, 401 for GET)
and answers calls that carry the expected Bearer token.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "skills/public/claude-to-deerflow/scripts"
TOKEN = "dfp_test-token"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The scripts and the curl double require Bash")

FAKE_CURL = r"""#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
url = next(a for a in args if a.startswith("http"))
method = args[args.index("-X") + 1] if "-X" in args else "GET"
headers = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-H"]
auth = next((h for h in headers if h.lower().startswith("authorization:")), None)
with open(os.environ["CURL_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"method": method, "url": url, "auth": auth}) + "\n")

if url.endswith("/health"):
    print("200" if "-w" in args else '{"status":"healthy"}', end="")
elif auth is None:
    if method == "POST":
        print('{"detail":"CSRF token missing. Include X-CSRF-Token header."}', end="")
    else:
        print('{"detail":{"code":"not_authenticated","message":"Authentication required"}}', end="")
elif auth != "Authorization: Bearer " + os.environ["EXPECTED_TOKEN"]:
    print('{"detail":"Invalid token"}', end="")
elif url.endswith("/runs/stream"):
    data = {"messages": [{"type": "human", "content": "hi"}, {"type": "ai", "content": "answer from deerflow"}]}
    print("event: values\ndata: " + json.dumps(data) + "\n")
elif url.endswith("/threads/search"):
    print('[{"thread_id": "thread-1", "updated_at": "now", "values": {"title": "Hi"}}]')
elif url.endswith("/threads"):
    print('{"thread_id": "thread-1"}', end="")
else:
    print("{}", end="")
"""


def _run(tmp_path: Path, script: str, *args: str, token: str | None = None) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL, encoding="utf-8", newline="\n")
    curl.chmod(0o755)
    log = tmp_path / "curl.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("DEERFLOW_")}
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        CURL_LOG=str(log),
        EXPECTED_TOKEN=TOKEN,
        DEERFLOW_URL="http://deerflow.invalid:2026",
    )
    if token is not None:
        env["DEERFLOW_TOKEN"] = token
    result = subprocess.run(
        ["bash", str(SCRIPTS / script), *args],
        check=False,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    return result, calls


def test_chat_sends_the_token_on_every_api_call(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "chat.sh", "hi", "", "flash", token=TOKEN)

    assert result.returncode == 0, result.stderr
    assert "answer from deerflow" in result.stdout
    api_calls = [c for c in calls if not c["url"].endswith("/health")]
    assert [c["url"].rsplit("/", 1)[-1] for c in api_calls] == ["threads", "stream"]
    assert all(c["auth"] == f"Authorization: Bearer {TOKEN}" for c in api_calls)


def test_status_sends_the_token(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "status.sh", "threads", token=TOKEN)

    assert result.returncode == 0, result.stderr
    assert "thread-1" in result.stdout
    assert [c["auth"] for c in calls] == [f"Authorization: Bearer {TOKEN}"]


def test_chat_without_token_sends_no_header_and_names_the_variable(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "chat.sh", "hi")

    assert result.returncode == 1
    assert all(c["auth"] is None for c in calls)
    assert "CSRF token missing" in result.stderr
    assert "DEERFLOW_TOKEN" in result.stderr
