"""Offline regressions for the claude-to-deerflow helper scripts.

A fake ``curl`` on PATH stands in for the Gateway. Like the real one, it
rejects API calls that carry no credential (403 CSRF for POST, 401 for GET),
checks a Bearer token before any session and refuses it on routes outside
the PAT policy, and only serves thread history to POST with a JSON body.
It reads ``-H @-`` headers from stdin and logs its argv, so the tests can
check that the token never appears on the command line.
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
import json, os, re, sys

args = sys.argv[1:]
url = next(a for a in args if a.startswith("http"))
path = re.sub(r"^https?://[^/]+", "", url)
method = args[args.index("-X") + 1] if "-X" in args else "GET"
headers = []
for i, a in enumerate(args[:-1]):
    if a != "-H":
        continue
    value = args[i + 1]
    if value.startswith("@"):
        source = sys.stdin if value == "@-" else open(value[1:], encoding="utf-8")
        headers.extend(line.strip() for line in source if line.strip())
    else:
        headers.append(value)
auth = next((h for h in headers if h.lower().startswith("authorization:")), None)
data = args[args.index("-d") + 1] if "-d" in args else None
with open(os.environ["CURL_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"method": method, "path": path, "auth": auth, "data": data, "headers": headers, "argv": args}) + "\n")

PAT_ROUTES = [
    ("POST", r"/api/langgraph/threads"),
    ("POST", r"/api/langgraph/threads/search"),
    ("POST", r"/api/langgraph/threads/[^/]+/history"),
    ("POST", r"/api/langgraph/threads/[^/]+/runs/stream"),
    ("GET", r"/api/agents"),
]


def respond():
    if path == "/health":
        return 200, '{"status":"healthy"}'
    if auth is not None:
        if auth != "Authorization: Bearer " + os.environ["EXPECTED_TOKEN"]:
            return 401, '{"detail":"Invalid token"}'
        if not any(method == m and re.fullmatch(p, path) for m, p in PAT_ROUTES):
            return 403, '{"detail":"PAT credentials are not permitted on this route"}'
    elif not os.environ.get("SESSION"):
        if method == "POST":
            return 403, '{"detail":"CSRF token missing. Include X-CSRF-Token header."}'
        return 401, '{"detail":{"code":"not_authenticated","message":"Authentication required"}}'
    if path.endswith("/history"):
        if method != "POST":
            return 405, '{"detail":"Method Not Allowed"}'
        if data is None or "Content-Type: application/json" not in headers:
            return 422, '{"detail":"Field required"}'
        state = {"values": {"messages": [{"type": "ai", "content": "history answer"}]}}
        return 200, json.dumps([state])
    if path.endswith("/runs/stream"):
        values = {"messages": [{"type": "human", "content": "hi"}, {"type": "ai", "content": "answer from deerflow"}]}
        return 200, "event: values\ndata: " + json.dumps(values) + "\n"
    if path.endswith("/threads/search"):
        return 200, '[{"thread_id": "thread-1", "updated_at": "now", "values": {"title": "Hi"}}]'
    if path.endswith("/threads"):
        return 200, '{"thread_id": "thread-1"}'
    return 200, json.dumps({path.rsplit("/", 1)[-1]: []})


status, body = respond()
if "-o" in args:
    with open(args[args.index("-o") + 1], "w", encoding="utf-8") as out:
        out.write(body)
else:
    sys.stdout.write(body)
if "-w" in args:
    sys.stdout.write(str(status))
"""


def _run(
    tmp_path: Path,
    script: str,
    *args: str,
    token: str | None = None,
    session: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL, encoding="utf-8", newline="\n")
    curl.chmod(0o755)
    log = tmp_path / "curl.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("DEERFLOW_")}
    env.pop("SESSION", None)
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        CURL_LOG=str(log),
        EXPECTED_TOKEN=TOKEN,
        DEERFLOW_URL="http://deerflow.invalid:2026",
    )
    if token is not None:
        env["DEERFLOW_TOKEN"] = token
    if session:
        # Stands in for a valid session cookie or DEER_FLOW_AUTH_DISABLED=1.
        env["SESSION"] = "1"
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
    api_calls = [c for c in calls if c["path"] != "/health"]
    assert [c["path"].rsplit("/", 1)[-1] for c in api_calls] == ["threads", "stream"]
    assert all(c["auth"] == f"Authorization: Bearer {TOKEN}" for c in api_calls)
    assert not any(TOKEN in arg for c in calls for arg in c["argv"])


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("threads",), "thread-1"),
        (("agents",), "agents"),
        (("thread", "thread-1"), "history answer"),
    ],
)
def test_status_sends_the_token_on_pat_routes(tmp_path: Path, args: tuple[str, ...], expected: str) -> None:
    result, calls = _run(tmp_path, "status.sh", *args, token=TOKEN)

    assert result.returncode == 0, result.stderr
    assert expected in result.stdout
    assert [c["auth"] for c in calls] == [f"Authorization: Bearer {TOKEN}"]
    assert not any(TOKEN in arg for arg in calls[0]["argv"])


@pytest.mark.parametrize("command", ["models", "skills", "memory"])
def test_status_keeps_the_token_off_session_only_routes(tmp_path: Path, command: str) -> None:
    result, calls = _run(tmp_path, "status.sh", command, token=TOKEN, session=True)

    assert result.returncode == 0, result.stderr
    assert f'"{command}"' in result.stdout
    assert [c["auth"] for c in calls] == [None]


def test_status_thread_posts_a_history_request(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "status.sh", "thread", "thread-1", token=TOKEN)

    assert result.returncode == 0, result.stderr
    assert "[ai] history answer" in result.stdout
    [call] = calls
    assert call["method"] == "POST"
    assert call["path"] == "/api/langgraph/threads/thread-1/history"
    assert json.loads(call["data"]) == {}
    assert "Content-Type: application/json" in call["headers"]


def test_status_fails_on_an_http_error(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, "status.sh", "models")

    assert result.returncode == 1
    assert result.stdout == ""
    assert "HTTP 401" in result.stderr


def test_chat_without_token_sends_no_header_and_names_the_variable(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "chat.sh", "hi")

    assert result.returncode == 1
    assert all(c["auth"] is None for c in calls)
    assert "CSRF token missing" in result.stderr
    assert "DEERFLOW_TOKEN" in result.stderr
