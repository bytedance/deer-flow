"""Keep the rate-limiting example in backend/docs/API.md usable with the shipped nginx.

The example recommended ``rate=10r/s`` with ``burst=20``. Opening a workspace
sends a burst of parallel ``/api/*`` requests, so those values answered part of
the first page load with 429 and left the UI partially rendered until reload.
The snippet also proxied to ``http://backend``, a name the bundled nginx configs
do not define, and did not show that ``limit_req_zone`` belongs in ``http {}``.

The documented example is the only rate-limiting guidance the repository
ships, so these checks parse it the way nginx would (ignoring comments and
tracking the enclosing blocks), keep it sized for the web UI's start-up burst,
and align it with the bundled nginx configs: the zone at ``http`` scope, an
active ``limit_req`` in every shown API location and none shared from
``server {}`` (the bundled listener also serves the frontend under
``location /``, whose chunks would otherwise consume the API burst),
``limit_req_status 429`` inherited by all of the API locations,
``proxy_pass`` pointing at the same gateway upstream the bundled
``location /api/`` uses, and the bundled ``location /api/langgraph/``
rewrite that maps ``/api/langgraph/*`` to the Gateway's native ``/api/*``
routes before ``proxy_pass``. Without that rewrite ``POST
/api/langgraph/runs/stream`` reaches Gateway unchanged and 404s, so the
streaming examples later in the document would stop working.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
API_DOC = REPO_ROOT / "backend" / "docs" / "API.md"
LOCAL_NGINX_CONF = REPO_ROOT / "docker" / "nginx" / "nginx.local.conf"
DOCKER_NGINX_CONF = REPO_ROOT / "docker" / "nginx" / "nginx.conf"
HELM_NGINX_CONFIGMAP = REPO_ROOT / "deploy" / "helm" / "deer-flow" / "templates" / "configmap-nginx.yaml"

# Smallest documented values verified against the web UI first load: a
# workspace's start-up issues a burst of parallel /api/* requests, and the old
# 10r/s + burst=20 answered part of it with 429.
MIN_UI_RATE_PER_SECOND = 30
MIN_UI_BURST = 60

# The API locations the example must show limited: the /api/ catch-all plus the
# longer-prefix and regex siblings in the bundled configs that match before
# location /api/ and would otherwise bypass its limit.
EXPECTED_RATE_LIMITED_LOCATIONS = (
    "/api/langgraph/",
    "/api/models",
    "~ ^/api/threads",
    "/api/",
)

# nginx answers throttled requests with 503 unless limit_req_status says otherwise.
LIMITED_REQUEST_STATUS = "429"

# The bundled configs rewrite the public LangGraph prefix to Gateway's native
# /api/* routes inside this location; Gateway registers /api/runs/stream, not
# /api/langgraph/runs/stream.
LANGGRAPH_LOCATION = "/api/langgraph/"
LANGGRAPH_STREAM_PATH = "/api/langgraph/runs/stream"
GATEWAY_RUNS_STREAM_PATH = "/api/runs/stream"


@dataclass
class _Directive:
    name: str
    args: str


@dataclass
class _Block:
    header: str
    parent: _Block | None = field(default=None, repr=False)
    directives: list[_Directive] = field(default_factory=list)
    children: list[_Block] = field(default_factory=list)


def _rate_limiting_snippet() -> str:
    text = API_DOC.read_text(encoding="utf-8")
    section = re.search(r"^## Rate Limiting\s*$(.*?)^## ", text, re.MULTILINE | re.DOTALL)
    assert section, "backend/docs/API.md has no Rate Limiting section"
    snippet = re.search(r"```nginx\n(.*?)\n```", section.group(1), re.DOTALL)
    assert snippet, "Rate Limiting section has no ```nginx example"
    return snippet.group(1)


def _strip_nginx_comments(text: str) -> str:
    """Drop ``# ...`` comments outside quoted strings, keeping line breaks."""
    out: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(text):
        char = text[index]
        if quote is not None:
            out.append(char)
            if char == "\\" and index + 1 < len(text):
                out.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in {"'", '"'}:
            quote = char
            out.append(char)
        elif char == "#":
            while index < len(text) and text[index] != "\n":
                index += 1
            continue
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _parse_nginx(text: str) -> _Block:
    """Parse nginx config text into blocks and directives, ignoring comments.

    Directive text is only split on ``;`` and ``{``/``}`` outside quotes, which
    is enough to tell which block encloses each directive: the property these
    tests depend on for nginx's context and inheritance rules.
    """
    source = _strip_nginx_comments(text)
    root = _Block(header="")
    current = root
    buffer: list[str] = []
    quote: str | None = None
    index = 0

    while index < len(source):
        char = source[index]
        if quote is not None:
            buffer.append(char)
            if char == "\\" and index + 1 < len(source):
                buffer.append(source[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in {"'", '"'}:
            quote = char
            buffer.append(char)
        elif char == ";":
            statement = " ".join("".join(buffer).split())
            buffer.clear()
            if statement:
                name, _, args = statement.partition(" ")
                current.directives.append(_Directive(name=name, args=args))
        elif char == "{":
            header = " ".join("".join(buffer).split())
            buffer.clear()
            assert header, "block without a header"
            child = _Block(header=header, parent=current)
            current.children.append(child)
            current = child
        elif char == "}":
            trailing = "".join(buffer).strip()
            assert not trailing, f"unexpected text before '}}': {trailing!r}"
            buffer.clear()
            assert current.parent is not None, "unbalanced closing brace"
            current = current.parent
        else:
            buffer.append(char)
        index += 1

    assert quote is None, "unterminated quoted string in nginx example"
    assert not "".join(buffer).strip(), "unterminated directive (missing ';') in nginx example"
    assert current is root, "unbalanced braces in nginx example"
    return root


def _walk(block: _Block):
    yield block
    for child in block.children:
        yield from _walk(child)


def _directives(block: _Block, name: str) -> list[_Directive]:
    return [directive for directive in block.directives if directive.name == name]


def _ancestors(block: _Block):
    node = block.parent
    while node is not None:
        yield node
        node = node.parent


def _location_blocks(root: _Block) -> dict[str, _Block]:
    locations: dict[str, _Block] = {}
    for block in _walk(root):
        if block.header == "location" or block.header.startswith("location "):
            selector = block.header[len("location") :].strip()
            assert selector, "location block without a selector"
            assert selector not in locations, f"duplicate location {selector!r}"
            locations[selector] = block
    return locations


def _parse_zone(directive: _Directive) -> tuple[str, int]:
    """Return ``(zone name, rate per second)`` from a ``limit_req_zone``."""
    zone = re.search(r"\bzone=([\w.-]+):\d+[kmgKMG]?\b", directive.args)
    rate = re.search(r"\b(?:rate=)?(\d+)r/s\b", directive.args)
    assert zone and rate, f"limit_req_zone has no parsable zone= or rate=Nr/s: {directive.args!r}"
    return zone.group(1), int(rate.group(1))


def _limit_req_zone_name(directive: _Directive) -> str | None:
    match = re.search(r"\bzone=([\w.-]+)\b", directive.args)
    return match.group(1) if match else None


def _limit_req_burst(directive: _Directive) -> int | None:
    match = re.search(r"\bburst=(\d+)\b", directive.args)
    return int(match.group(1)) if match else None


def _proxy_upstream_host(block: _Block, description: str) -> str:
    """The named upstream of the single active ``proxy_pass http://<name>`` in *block*."""
    proxies = _directives(block, "proxy_pass")
    assert len(proxies) == 1, f"{description} must have exactly one active proxy_pass, found {len(proxies)}"
    match = re.fullmatch(r"http://([\w.-]+)(?::\d+)?(?:/[^\s]*)?", proxies[0].args)
    assert match, f"{description} proxy_pass is not a named http upstream: {proxies[0].args!r}"
    return match.group(1)


def _active_zone_directives(root: _Block) -> list[tuple[_Block, _Directive]]:
    return [(block, directive) for block in _walk(root) for directive in _directives(block, "limit_req_zone")]


def _check_sizing(snippet: str) -> None:
    root = _parse_nginx(snippet)
    zones = _active_zone_directives(root)
    assert len(zones) == 1, f"the example must define exactly one active limit_req_zone, found {len(zones)}"
    _, rate = _parse_zone(zones[0][1])
    assert rate >= MIN_UI_RATE_PER_SECOND, f"documented rate {rate}r/s would throttle the web UI first load (need >= {MIN_UI_RATE_PER_SECOND}r/s)"

    limits = [directive for block in _walk(root) for directive in _directives(block, "limit_req")]
    assert limits, "the example has no active limit_req directive"
    for limit in limits:
        burst = _limit_req_burst(limit)
        assert burst is not None, f"limit_req has no burst= value: {limit.args!r}"
        assert burst >= MIN_UI_BURST, f"documented burst={burst} would throttle the web UI first load (need >= {MIN_UI_BURST})"


def _check_zone_in_http_context(snippet: str) -> None:
    """``limit_req_zone`` is only valid directly in ``http {}``, outside server/location.

    The snippet is a fragment of the ``http {}`` block (the zone line is shown
    under a ``# http {}`` comment), so its top level stands for http scope.
    """
    root = _parse_nginx(snippet)
    nested = [(block.header, directive) for block, directive in _active_zone_directives(root) if block is not root]
    assert not nested, f"limit_req_zone is only valid in the http {{}} block, not inside {[header for header, _ in nested]}: {[directive.args for _, directive in nested]}"
    top_level = _directives(root, "limit_req_zone")
    assert top_level, "the example has no active limit_req_zone at http scope"


def _effective_limit_req_status(location: _Block) -> str | None:
    """The ``limit_req_status`` nginx applies in *location*.

    nginx inherits ``limit_req_status`` from the nearest enclosing block that
    defines one (location, then server, then http), so a status set only inside
    a sibling location does not reach the other locations.
    """
    node: _Block | None = location
    while node is not None:
        statuses = _directives(node, "limit_req_status")
        if statuses:
            assert len(statuses) == 1, f"duplicate limit_req_status in {node.header or 'http'} block"
            return statuses[0].args
        node = node.parent
    return None


def _check_api_locations_are_limited_and_inherit_429(snippet: str) -> None:
    root = _parse_nginx(snippet)
    servers = [child for child in root.children if child.header == "server" or child.header.startswith("server ")]
    assert len(servers) == 1, f"the example must show one shared server {{}} block, found {len(servers)}"
    server = servers[0]

    zone_names = {_parse_zone(directive)[0] for _, directive in _active_zone_directives(root)}
    assert zone_names, "the example defines no active limit_req_zone"

    locations = _location_blocks(root)
    missing = [selector for selector in EXPECTED_RATE_LIMITED_LOCATIONS if selector not in locations]
    assert not missing, f"the example no longer shows the API locations {missing}; keep each one with its own limit_req"
    extra = [selector for selector in locations if selector not in EXPECTED_RATE_LIMITED_LOCATIONS]
    assert not extra, f"the example shows locations outside the expected limited API set: {extra}"

    # The bundled listener also serves the frontend under location /, so a
    # server-wide limit_req would let JS chunks consume the API burst allowance.
    # Only limit_req_status 429; may be shared from server {}; every limit_req
    # belongs in an API location.
    shared_limits = _directives(server, "limit_req")
    assert not shared_limits, f"limit_req must stay in each API location, not in the shared server {{}} block (it would also limit the frontend served by the same listener): {[limit.args for limit in shared_limits]}"
    http_limits = _directives(root, "limit_req")
    assert not http_limits, f"limit_req must stay in each API location, not at http scope: {[limit.args for limit in http_limits]}"

    for selector, block in locations.items():
        assert block.parent is server, f"location {selector!r} must be a direct child of the shared server {{}} block"
        limits = _directives(block, "limit_req")
        assert limits, f"location {selector!r} has no active limit_req directive; add limit_req inside it so it shares the limit"
        assert len(limits) == 1, f"location {selector!r} must have exactly one active limit_req, found {len(limits)}"
        zone_name = _limit_req_zone_name(limits[0])
        assert zone_name in zone_names, f"location {selector!r} limit_req references zone {zone_name!r}, but the example defines {sorted(zone_names)}"
        status = _effective_limit_req_status(block)
        assert status == LIMITED_REQUEST_STATUS, f"location {selector!r} inherits limit_req_status {status!r}, expected {LIMITED_REQUEST_STATUS}; put limit_req_status 429; in the shared server {{}} block so all limited locations inherit it"


def _bundled_api_gateway_target() -> str:
    """The upstream name the bundled local nginx's ``location /api/`` proxies to."""
    root = _parse_nginx(LOCAL_NGINX_CONF.read_text(encoding="utf-8"))
    locations = _location_blocks(root)
    assert "/api/" in locations, "bundled local nginx has no location /api/"
    assert "/" in locations, "bundled local nginx has no frontend location /"
    gateway = _proxy_upstream_host(locations["/api/"], "bundled location /api/")
    frontend = _proxy_upstream_host(locations["/"], "bundled location /")
    assert gateway != frontend, "bundled /api/ and / unexpectedly proxy to the same upstream"
    return gateway


def _check_proxy_targets(snippet: str) -> None:
    gateway = _bundled_api_gateway_target()
    root = _parse_nginx(snippet)
    locations = _location_blocks(root)
    assert locations, "the example shows no location blocks"
    for selector, block in locations.items():
        host = _proxy_upstream_host(block, f"location {selector!r}")
        assert host == gateway, f"location {selector!r} proxies to {host!r}, but the bundled /api/ location proxies to the gateway upstream {gateway!r}"


def _helm_nginx_conf_text() -> str:
    """The ``nginx.conf`` scalar inside the Helm ConfigMap template.

    The template carries Helm expressions only in its YAML header; the config
    itself is a plain ``nginx.conf: |`` block indented by four spaces.
    """
    lines = HELM_NGINX_CONFIGMAP.read_text(encoding="utf-8").splitlines()
    start = next((index for index, line in enumerate(lines) if line.strip() == "nginx.conf: |"), None)
    assert start is not None, "Helm nginx ConfigMap has no nginx.conf block"
    body: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    "):
            break
        body.append(line[4:] if line.startswith("    ") else line)
    assert body, "Helm nginx ConfigMap nginx.conf block is empty"
    return "\n".join(body)


def _bundled_langgraph_rewrite() -> str:
    """The ``rewrite`` arguments that all three bundled nginx configs use in ``location /api/langgraph/``."""
    configs = {
        str(LOCAL_NGINX_CONF.relative_to(REPO_ROOT)): LOCAL_NGINX_CONF.read_text(encoding="utf-8"),
        str(DOCKER_NGINX_CONF.relative_to(REPO_ROOT)): DOCKER_NGINX_CONF.read_text(encoding="utf-8"),
        str(HELM_NGINX_CONFIGMAP.relative_to(REPO_ROOT)): _helm_nginx_conf_text(),
    }
    found: dict[str, str] = {}
    for name, text in configs.items():
        block = _location_blocks(_parse_nginx(text)).get(LANGGRAPH_LOCATION)
        assert block is not None, f"{name} has no location {LANGGRAPH_LOCATION}"
        rewrites = _directives(block, "rewrite")
        assert len(rewrites) == 1, f"{name} location {LANGGRAPH_LOCATION} must have exactly one active rewrite, found {[directive.args for directive in rewrites]}"
        found[name] = rewrites[0].args
    distinct = set(found.values())
    assert len(distinct) == 1, f"the bundled nginx configs disagree on the LangGraph rewrite: {found}"
    return next(iter(distinct))


def _apply_rewrite(args: str, path: str) -> str:
    """The URI nginx forwards after a ``rewrite`` directive of the bundled config's shape.

    Supports the subset the bundled config uses: an optional ``^`` anchor, a
    literal path prefix followed by ``(.*)``, and a replacement using ``$1``.
    """
    parts = args.split()
    assert len(parts) in {2, 3}, f"rewrite is not <pattern> <replacement> [flag]: {args!r}"
    pattern, replacement = parts[0], parts[1]
    match = re.fullmatch(r"\^?([^\s()^]+?)\(\.\*\)", pattern)
    assert match, f"unsupported rewrite pattern in the bundled config: {pattern!r}"
    prefix = match.group(1)
    assert path.startswith(prefix), f"rewrite {pattern!r} does not match the sample path {path!r}"
    assert "$1" in replacement, f"rewrite replacement does not use the capture group: {replacement!r}"
    return replacement.replace("$1", path[len(prefix) :])


def _check_langgraph_rewrite_matches_bundled(snippet: str) -> None:
    """The example's ``location /api/langgraph/`` must keep the bundled LangGraph rewrite.

    Gateway registers the native ``/api/*`` routes (``runs.router`` has
    ``/api/runs/stream``), so the public ``/api/langgraph/*`` prefix only works
    through nginx's rewrite. The bundled configs all rewrite
    ``^/api/langgraph/(.*)`` to ``/api/$1`` with ``break`` inside this
    location; the example must carry that active directive (not merely mention
    it in prose or a comment) and it must map the streaming path the later
    examples send through nginx to the native Gateway route.
    """
    bundled_rewrite = _bundled_langgraph_rewrite()
    root = _parse_nginx(snippet)
    locations = _location_blocks(root)
    block = locations.get(LANGGRAPH_LOCATION)
    assert block is not None, f"the example no longer shows location {LANGGRAPH_LOCATION}"
    stray = {selector: [directive.args for directive in _directives(other, "rewrite")] for selector, other in locations.items() if selector != LANGGRAPH_LOCATION and _directives(other, "rewrite")}
    assert not stray, f"the bundled configs only rewrite inside location {LANGGRAPH_LOCATION}; move these rewrites there: {stray}"
    rewrites = _directives(block, "rewrite")
    assert len(rewrites) == 1, f"location {LANGGRAPH_LOCATION} must keep exactly one active rewrite directive (the bundled LangGraph rewrite), found {[directive.args for directive in rewrites]}"
    documented_rewrite = rewrites[0]
    assert documented_rewrite.args == bundled_rewrite, f"location {LANGGRAPH_LOCATION} rewrites with {documented_rewrite.args!r}, but the bundled configs rewrite {bundled_rewrite!r}"
    rewritten = _apply_rewrite(documented_rewrite.args, LANGGRAPH_STREAM_PATH)
    assert rewritten == GATEWAY_RUNS_STREAM_PATH, f"rewrite {documented_rewrite.args!r} maps {LANGGRAPH_STREAM_PATH!r} to {rewritten!r}, expected {GATEWAY_RUNS_STREAM_PATH!r}"


def _check_langgraph_rewrite_precedes_proxy_pass(snippet: str) -> None:
    """The example must show the rewrite before ``proxy_pass``, as the bundled configs do.

    nginx evaluates the rewrite module in the rewrite phase, before the
    content phase that runs ``proxy_pass``, so both orders rewrite the
    proxied URI at runtime; the bundled configs and the maintainer's request
    place the rewrite directly above ``proxy_pass``, and copying a location
    only works as documented if the rewrite stays with it.
    """
    root = _parse_nginx(snippet)
    block = _location_blocks(root).get(LANGGRAPH_LOCATION)
    assert block is not None, f"the example no longer shows location {LANGGRAPH_LOCATION}"
    names = [directive.name for directive in block.directives]
    assert "proxy_pass" in names, f"location {LANGGRAPH_LOCATION} has no active proxy_pass"
    assert "rewrite" in names, f"location {LANGGRAPH_LOCATION} has no active rewrite directive"
    assert names.index("rewrite") < names.index("proxy_pass"), f"location {LANGGRAPH_LOCATION} has proxy_pass before rewrite; show the bundled rewrite above proxy_pass"


def _rate_limiting_prose() -> str:
    """The Rate Limiting section with its fenced nginx example removed."""
    text = API_DOC.read_text(encoding="utf-8")
    section = re.search(r"^## Rate Limiting\s*$(.*?)^## ", text, re.MULTILINE | re.DOTALL)
    assert section, "backend/docs/API.md has no Rate Limiting section"
    return re.sub(r"```.*?```", "", section.group(1), flags=re.DOTALL)


def test_rate_limit_example_keeps_the_bundled_langgraph_rewrite() -> None:
    _check_langgraph_rewrite_matches_bundled(_rate_limiting_snippet())


def test_rate_limit_example_shows_the_rewrite_before_proxy_pass() -> None:
    _check_langgraph_rewrite_precedes_proxy_pass(_rate_limiting_snippet())


def test_rate_limit_prose_explains_the_langgraph_rewrite() -> None:
    """The prose, not just the snippet, must say why /api/langgraph/ keeps its rewrite."""
    prose = _rate_limiting_prose()
    bundled_rewrite = _bundled_langgraph_rewrite()
    assert f"`rewrite {bundled_rewrite};`" in prose, "the Rate Limiting prose must name the LangGraph rewrite the /api/langgraph/ location keeps"
    assert "`POST /api/langgraph/runs/stream`" in prose, "the Rate Limiting prose must name the public streaming path the rewrite serves"
    assert f"`{GATEWAY_RUNS_STREAM_PATH}`" in prose, "the Rate Limiting prose must name the native Gateway route the rewrite targets"


def test_rate_limit_example_is_sized_for_a_workspace_startup_burst() -> None:
    _check_sizing(_rate_limiting_snippet())


def test_rate_limit_example_defines_the_zone_in_the_http_context() -> None:
    _check_zone_in_http_context(_rate_limiting_snippet())


def test_rate_limit_example_limits_every_api_location_and_inherits_429() -> None:
    _check_api_locations_are_limited_and_inherit_429(_rate_limiting_snippet())


def test_rate_limit_example_proxies_to_the_bundled_api_gateway_upstream() -> None:
    _check_proxy_targets(_rate_limiting_snippet())


# --- Mutation checks: each hardened check must reject a plausible bad copy of
# --- the documented example, including edits that comment a directive out.


def _move_zone_into_server(snippet: str) -> str:
    """``zone < location`` still held, but the zone sits in ``server {}`` where nginx rejects it."""
    match = re.search(r"(?m)^limit_req_zone[^\n]*$", snippet)
    assert match, "no top-level limit_req_zone to move"
    zone = match.group(0).strip()
    without = snippet[: match.start()] + snippet[match.end() :]
    return re.sub(r"(?m)^([ \t]*server\s*\{\s*\n)", lambda m: f"{m.group(1)}    {zone}\n", without, count=1)


def _comment_directive_in_location(selector: str, directive: str):
    def mutate(snippet: str) -> str:
        lines = snippet.splitlines()
        marker = f"location {selector} {{"
        start = next((index for index, line in enumerate(lines) if line.strip() == marker), None)
        assert start is not None, f"no location {selector} in the example"
        depth = 0
        changed = False
        for index in range(start, len(lines)):
            line = lines[index]
            if index > start and line.strip().startswith(directive + " "):
                indent = line[: len(line) - len(line.lstrip())]
                lines[index] = f"{indent}# {line.strip()}"
                changed = True
            depth += line.count("{") - line.count("}")
            if depth == 0:
                break
        assert changed, f"no active {directive} inside location {selector}"
        return "\n".join(lines)

    return mutate


def _comment_out_limit_req_status(snippet: str) -> str:
    mutated, count = re.subn(r"(?m)^([ \t]*)limit_req_status[^\n]*$", r"\1# limit_req_status 429;", snippet, count=1)
    assert count == 1, "no active limit_req_status to comment out"
    return mutated


def _move_limit_req_status_into_catchall(snippet: str) -> str:
    """The reviewed bug: 429 only inside location /api/, siblings fall back to nginx's 503."""
    mutated, count = re.subn(r"(?m)^[ \t]*limit_req_status[^\n]*\n", "", snippet, count=1)
    assert count == 1, "no active limit_req_status to move"
    return mutated.replace("location /api/ {\n", "location /api/ {\n        limit_req_status 429;\n", 1)


def _override_limit_req_status_in_one_location(snippet: str) -> str:
    return snippet.replace("location /api/models {\n", "location /api/models {\n        limit_req_status 503;\n", 1)


def _add_limit_req_to_server(snippet: str) -> str:
    """The P3 wording pitfall: limit_req directly in server {} also limits the frontend location /."""
    return snippet.replace(
        "    limit_req_status 429;\n",
        "    limit_req_status 429;\n    limit_req zone=api burst=60 nodelay;\n",
        1,
    )


def _point_first_proxy_pass_at_frontend(snippet: str) -> str:
    mutated, count = re.subn(r"proxy_pass\s+http://[\w.-]+(?::\d+)?\s*;", "proxy_pass http://frontend;", snippet, count=1)
    assert count == 1, "no proxy_pass to redirect"
    return mutated


def _remove_langgraph_rewrite(snippet: str) -> str:
    """The reviewed bug: /api/langgraph/ without its rewrite (round-2 example)."""
    mutated, count = re.subn(r"(?m)^[ \t]*rewrite\s+\^/api/langgraph/\(\.\*\)\s+\S+\s+\S+;\s*\n", "", snippet, count=1)
    assert count == 1, "no active LangGraph rewrite to remove"
    return mutated


def _comment_out_langgraph_rewrite(snippet: str) -> str:
    mutated, count = re.subn(r"(?m)^([ \t]*)(rewrite\s+\^/api/langgraph/[^\n]*)$", r"\1# \2", snippet, count=1)
    assert count == 1, "no active LangGraph rewrite to comment out"
    return mutated


def _move_langgraph_rewrite_below_proxy_pass(snippet: str) -> str:
    match = re.search(r"(?m)^([ \t]*)(rewrite\s+\^/api/langgraph/[^\n]*)\n([ \t]*)(proxy_pass [^\n]*)\n", snippet)
    assert match, "no LangGraph rewrite directly above proxy_pass to swap"
    return snippet[: match.start()] + f"{match.group(3)}{match.group(4)}\n{match.group(1)}{match.group(2)}\n" + snippet[match.end() :]


def _rewrite_langgraph_to_plain_api(snippet: str) -> str:
    """A rewrite that looks plausible but does not map the prefix to /api/$1."""
    mutated, count = re.subn(r"rewrite\s+\^/api/langgraph/\(\.\*\)\s+\S+\s+break;", "rewrite ^/api/langgraph/(.*) /api/langgraph/$1 break;", snippet, count=1)
    assert count == 1, "no LangGraph rewrite to alter"
    return mutated


def _rewrite_langgraph_without_break(snippet: str) -> str:
    mutated, count = re.subn(r"rewrite\s+\^/api/langgraph/\(\.\*\)\s+(\S+)\s+break;", r"rewrite ^/api/langgraph/(.*) \1 last;", snippet, count=1)
    assert count == 1, "no LangGraph rewrite to alter"
    return mutated


def _duplicate_rewrite_in_catchall(snippet: str) -> str:
    """Keep the LangGraph rewrite but also paste a copy into the /api/ catch-all."""
    match = re.search(r"(?m)^[ \t]*(rewrite\s+\^/api/langgraph/[^\n]*)\n", snippet)
    assert match, "no active LangGraph rewrite to copy"
    return snippet.replace("location /api/ {\n", f"location /api/ {{\n        {match.group(1)}\n", 1)


_LANGGRAPH_MUTATIONS = [
    pytest.param(_remove_langgraph_rewrite, _check_langgraph_rewrite_matches_bundled, r"must keep exactly one active rewrite directive", id="langgraph-rewrite-removed"),
    pytest.param(_comment_out_langgraph_rewrite, _check_langgraph_rewrite_matches_bundled, r"must keep exactly one active rewrite directive", id="langgraph-rewrite-commented"),
    pytest.param(_rewrite_langgraph_to_plain_api, _check_langgraph_rewrite_matches_bundled, r"but the bundled configs rewrite", id="langgraph-rewrite-wrong-target-1"),
    pytest.param(_rewrite_langgraph_without_break, _check_langgraph_rewrite_matches_bundled, r"but the bundled configs rewrite", id="langgraph-rewrite-wrong-flag"),
    pytest.param(_duplicate_rewrite_in_catchall, _check_langgraph_rewrite_matches_bundled, r"only rewrite inside location /api/langgraph/", id="langgraph-rewrite-copied-into-catchall"),
    pytest.param(_move_langgraph_rewrite_below_proxy_pass, _check_langgraph_rewrite_precedes_proxy_pass, r"has proxy_pass before rewrite", id="langgraph-rewrite-after-proxy-pass"),
    pytest.param(_remove_langgraph_rewrite, _check_langgraph_rewrite_precedes_proxy_pass, r"has no active rewrite directive", id="langgraph-rewrite-removed-before-proxy-check"),
]


@pytest.mark.parametrize(("mutate", "check", "expected_failure"), _LANGGRAPH_MUTATIONS)
def test_langgraph_rewrite_checks_reject_mutated_examples(mutate, check, expected_failure: str) -> None:
    snippet = _rate_limiting_snippet()
    check(snippet)  # the real example satisfies the check
    with pytest.raises(AssertionError, match=expected_failure):
        check(mutate(snippet))


_COMMENT_LIMIT_REQ_MUTATIONS = [
    pytest.param(_comment_directive_in_location(selector, "limit_req"), selector, id=f"limit-req-commented-{slug}")
    for selector, slug in (
        ("/api/langgraph/", "langgraph"),
        ("/api/models", "models"),
        ("~ ^/api/threads", "threads"),
        ("/api/", "catchall"),
    )
]

_OTHER_MUTATIONS = [
    pytest.param(_move_zone_into_server, _check_zone_in_http_context, "limit_req_zone is only valid in the http", id="zone-inside-server"),
    pytest.param(_comment_out_limit_req_status, _check_api_locations_are_limited_and_inherit_429, r"inherits limit_req_status None", id="limit-req-status-commented"),
    pytest.param(_move_limit_req_status_into_catchall, _check_api_locations_are_limited_and_inherit_429, r"inherits limit_req_status None", id="limit-req-status-only-in-catchall"),
    pytest.param(_override_limit_req_status_in_one_location, _check_api_locations_are_limited_and_inherit_429, r"inherits limit_req_status '503'", id="limit-req-status-overridden-503"),
    pytest.param(_point_first_proxy_pass_at_frontend, _check_proxy_targets, r"bundled /api/ location proxies to the gateway upstream", id="proxy-pass-to-frontend"),
    pytest.param(_add_limit_req_to_server, _check_api_locations_are_limited_and_inherit_429, r"limit_req must stay in each API location, not in the shared server", id="limit-req-in-server-block"),
]


@pytest.mark.parametrize(("mutate", "check", "expected_failure"), _OTHER_MUTATIONS)
def test_hardened_checks_reject_mutated_examples(mutate, check, expected_failure: str) -> None:
    snippet = _rate_limiting_snippet()
    check(snippet)  # the real example satisfies the check
    with pytest.raises(AssertionError, match=expected_failure):
        check(mutate(snippet))


@pytest.mark.parametrize(("mutate", "selector"), _COMMENT_LIMIT_REQ_MUTATIONS)
def test_commented_out_limit_req_in_any_location_is_rejected(mutate, selector: str) -> None:
    snippet = _rate_limiting_snippet()
    _check_api_locations_are_limited_and_inherit_429(snippet)
    with pytest.raises(AssertionError, match=re.escape(f"location {selector!r} has no active limit_req")):
        _check_api_locations_are_limited_and_inherit_429(mutate(snippet))
