"""Single Gateway Docker backend for the DeerFlow remote sandbox API."""

import hmac
import os
import secrets
import ipaddress
import json
import re
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

IMAGE = (
    "enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:1.11.0"
)
LABEL = "deerflow.aio.dcu2"
ROOT = Path.cwd() / "storage"
NETWORK = "deerflow-dev-aio"
BASE = "https://aio.dcu2.internal:18110"
KEY = Path("api-key").read_text().strip()
if len(KEY) < 32:
    raise ValueError("Missing provisioner key")


def docker(*args):
    return subprocess.check_output(
        ["docker", *args], text=True, timeout=25, stderr=subprocess.PIPE
    ).strip()


def inventory():
    ids = docker("ps", "-aq", "--no-trunc", "--filter", f"label={LABEL}").split()
    result = {}
    if ids:
        for item in json.loads(docker("inspect", *ids)):
            labels = item["Config"]["Labels"]
            sid = labels[LABEL]
            address = item["NetworkSettings"]["Networks"][NETWORK]["IPAddress"]
            result[sid] = dict(
                sandbox_id=sid,
                container_id=item["Id"],
                sandbox_url=f"{BASE}/instances/{item['Id']}",
                sandbox_token=labels["aio.token"],
                address=address,
                status="Running" if item["State"]["Running"] else "Failed",
                lark_cli_broker=False,
                max_shell_sessions=int(labels["aio.shell"]),
                max_bash_sessions=int(labels["aio.bash"]),
            )
    return result


def mounts(data):
    user, thread = data["user_id"], data["thread_id"]
    if not all(
        isinstance(x, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,200}", x)
        for x in (user, thread)
    ):
        raise ValueError("invalid scope")
    home = ROOT / "users" / user
    base = (
        home
        / "threads"
        / (thread if thread == thread.lower() else "~" + thread.encode().hex())
    )
    args = []

    def bind(src, dest, readonly):
        if not src.is_dir() or src.resolve() != src:
            raise ValueError("invalid mount")
        args.extend(
            [
                "--mount",
                f"type=bind,src={src},dst={dest}" + (",readonly" if readonly else ""),
            ]
        )

    for name in ("workspace", "uploads", "outputs"):
        bind(base / "user-data" / name, "/mnt/user-data/" + name, False)
    bind(base / "acp-workspace", "/mnt/acp-workspace", True)
    supplied = {
        m["container_path"]: Path(m["host_path"]) for m in data.get("extra_mounts", [])
    }
    for name in ("public", "custom", "integrations", "legacy"):
        dest = "/mnt/skills/" + name
        src = supplied[dest]
        allowed = (ROOT if name == "public" else home) / "skills_view" / name
        if src not in (allowed, base / "skills_view" / name):
            if (
                src.parent.parent != base / "subagent_skills_views"
                or src.name != name
                or not re.fullmatch("[A-Za-z0-9_-]+", src.parent.name)
            ):
                raise ValueError("invalid projection")
        bind(src, dest, True)
    return args


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, **payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_api(self):
        if self.command == "GET" and self.path == "/health":
            docker("version", "--format", "{{.Server.Version}}")
            return self.reply(200, status="healthy")
        if self.path == "/authorize":
            generation = self.headers.get("X-Original-URI", "").split("/")[2:3]
            token = self.headers.get("X-Sandbox-Token", "").encode()
            for item in inventory().values():
                if (
                    generation == [item["container_id"]]
                    and item["status"] == "Running"
                    and hmac.compare_digest(token, item["sandbox_token"].encode())
                ):
                    self.send_response(204)
                    self.send_header(
                        "X-Target", str(ipaddress.IPv4Address(item["address"]))
                    )
                    self.end_headers()
                    return
            return self.reply(403)
        if not hmac.compare_digest(
            self.headers.get("X-API-Key", "").encode(), KEY.encode()
        ):
            return self.reply(401)
        url = urlsplit(self.path)
        match = re.fullmatch(
            r"/api/sandboxes(?:/([a-zA-Z0-9_-]{1,80})(?:/(presence|recovery))?)?",
            url.path,
        )
        if not match:
            return self.reply(404)
        sid, action = match.groups()
        items = inventory()
        item = items.get(sid)
        if self.command == "GET":
            if not sid:
                return self.reply(200, sandboxes=list(items.values()))
            if action == "presence":
                return self.reply(
                    200,
                    sandbox_id=sid,
                    exists=bool(item),
                    container_id=item and item["container_id"],
                )
            return self.reply(200, **item) if item else self.reply(404)
        if self.command == "DELETE" and sid and action != "presence":
            if (
                action == "recovery"
                and item
                and parse_qs(url.query).get("pod_uid") != [item["container_id"]]
            ):
                return self.reply(409)
            if item:
                docker("rm", "-f", item["container_id"])
            return self.reply(200)
        if self.command != "POST" or sid:
            return self.reply(405)
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= 65536:
            return self.reply(400)
        data = json.loads(self.rfile.read(size))
        sid = data["sandbox_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", sid):
            return self.reply(400)
        if any(
            data.get(k)
            for k in (
                "environment",
                "provision_lark_cli_broker",
                "provision_lark_cli_runtime",
            )
        ):
            return self.reply(422)
        if sid in items:
            return self.reply(409)
        if len(items) >= 8:
            return self.reply(503)
        volumes = mounts(data)
        shell, bash = (
            int(data.get("max_shell_sessions", 10)),
            int(data.get("max_bash_sessions", 10)),
        )
        if not 1 <= shell <= 128 or not 1 <= bash <= 128:
            return self.reply(400)
        # Gateway paths are local to WSL. Never bind them on the Docker host.
        cid = docker(
            "run",
            "-d",
            "--rm",
            "--pull=never",
            "--name",
            f"deerflow-aio-{sid}",
            "--label",
            f"{LABEL}={sid}",
            "--label",
            f"aio.token={secrets.token_hex(32)}",
            "--label",
            f"aio.shell={shell}",
            "--label",
            f"aio.bash={bash}",
            "--memory=4g",
            "--cpus=2",
            "--pids-limit=1024",
            "--network",
            NETWORK,
            "--security-opt=no-new-privileges",
            "--cap-drop=ALL",
            "--cap-add=CHOWN",
            "--cap-add=FOWNER",
            "--cap-add=SETUID",
            "--cap-add=SETGID",
            "--cap-add=DAC_OVERRIDE",
            "--log-opt",
            "max-size=10m",
            "--log-opt",
            "max-file=2",
            "-e",
            f"USER_UID={os.getuid()}",
            "-e",
            f"USER_GID={os.getgid()}",
            *volumes,
            "-e",
            f"MAX_SHELL_SESSIONS={shell}",
            "-e",
            f"AIO_BASH_MAX_SESSIONS={bash}",
            "--entrypoint",
            "/bin/bash",
            IMAGE,
            "-ec",
            f"chmod 755 /mnt /mnt/user-data /mnt/skills; install -o {os.getuid()} -m 600 /dev/null /opt/gem/mcp-hub.json; exec /opt/gem/run.sh",
        )
        try:
            created = inventory()[sid]
        except (KeyError, subprocess.SubprocessError):
            docker("rm", "-f", cid)
            raise
        return self.reply(201, **created)

    def do_GET(self):
        try:
            self.handle_api()
        except (ValueError, TypeError, KeyError):
            self.reply(400)
        except subprocess.SubprocessError as exc:
            self.log_error("Docker operation failed %s", type(exc).__name__)
            self.reply(503)

    do_POST = do_DELETE = do_GET

    def setup(self):
        super().setup()
        self.connection.settimeout(30)


if __name__ == "__main__":
    # Serialize allocation and deletion so two creates cannot claim one port.
    HTTPServer(("127.0.0.1", 18100), Handler).serve_forever()
