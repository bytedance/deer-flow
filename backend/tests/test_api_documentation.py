"""Keep the rate-limiting example in backend/docs/API.md usable with the shipped nginx.

The example recommended ``rate=10r/s`` with ``burst=20``. Opening a workspace
sends a burst of parallel ``/api/*`` requests, so those values answered part of
the first page load with 429 and left the UI partially rendered until reload.
The snippet also proxied to ``http://backend``, a name the bundled nginx configs
do not define, and did not show that ``limit_req_zone`` belongs in ``http {}``.

The documented example is the only rate-limiting guidance the repository
ships, so these checks keep it sized for the web UI's start-up burst and
aligned with the bundled nginx upstream names.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
API_DOC = REPO_ROOT / "backend" / "docs" / "API.md"
LOCAL_NGINX_CONF = REPO_ROOT / "docker" / "nginx" / "nginx.local.conf"
DOCKER_NGINX_CONF = REPO_ROOT / "docker" / "nginx" / "nginx.conf"

# Smallest documented values verified against the web UI first load: a
# workspace's start-up issues a burst of parallel /api/* requests, and the old
# 10r/s + burst=20 answered part of it with 429.
MIN_UI_RATE_PER_SECOND = 30
MIN_UI_BURST = 60


def _rate_limiting_snippet() -> str:
    text = API_DOC.read_text(encoding="utf-8")
    section = re.search(r"^## Rate Limiting\s*$(.*?)^## ", text, re.MULTILINE | re.DOTALL)
    assert section, "backend/docs/API.md has no Rate Limiting section"
    snippet = re.search(r"```nginx\n(.*?)\n```", section.group(1), re.DOTALL)
    assert snippet, "Rate Limiting section has no ```nginx example"
    return snippet.group(1)


def _bundled_upstream_names() -> set[str]:
    """Names bundled nginx configs resolve through ``proxy_pass http://<name>``."""
    local = LOCAL_NGINX_CONF.read_text(encoding="utf-8")
    names = {match.group(1) for match in re.finditer(r"^\s*upstream\s+(\S+)\s*\{", local, re.MULTILINE)}
    docker = DOCKER_NGINX_CONF.read_text(encoding="utf-8")
    names.update(match.group(1) for match in re.finditer(r"set\s+\$\w+_upstream\s+([\w.-]+):\d+\s*;", docker))
    assert names, "could not parse the bundled nginx upstream names"
    return names


def test_rate_limit_example_is_sized_for_a_workspace_startup_burst() -> None:
    snippet = _rate_limiting_snippet()
    rate = re.search(r"rate=(\d+)r/s;", snippet)
    burst = re.search(r"\bburst=(\d+)\b", snippet)
    assert rate and burst, "rate-limiting example lacks a rate= or burst= value"
    assert int(rate.group(1)) >= MIN_UI_RATE_PER_SECOND, "documented rate would throttle the web UI first load"
    assert int(burst.group(1)) >= MIN_UI_BURST, "documented burst would throttle the web UI first load"


def test_rate_limit_example_puts_the_zone_directive_in_the_http_context() -> None:
    snippet = _rate_limiting_snippet()
    zone = snippet.find("limit_req_zone")
    location = snippet.find("location ")
    assert zone != -1 and location != -1, "rate-limiting example must show the zone and the location"
    assert zone < location, "limit_req_zone is only valid in the http {} block, outside location"


def test_rate_limit_example_returns_429_for_limited_requests() -> None:
    assert "limit_req_status 429;" in _rate_limiting_snippet(), "limited requests should document 429, nginx's default is 503"


def test_rate_limit_example_proxies_to_an_upstream_the_bundled_nginx_defines() -> None:
    snippet = _rate_limiting_snippet()
    proxy_pass = re.search(r"^\s*proxy_pass\s+http://([\w.-]+)\s*;", snippet, re.MULTILINE)
    assert proxy_pass, "rate-limiting example has no proxy_pass"
    assert proxy_pass.group(1) in _bundled_upstream_names(), f"proxy_pass host {proxy_pass.group(1)!r} is not defined by the bundled nginx"
