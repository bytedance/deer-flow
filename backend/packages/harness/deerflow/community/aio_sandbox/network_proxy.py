"""Trusted HTTP(S) policy proxy used by restricted local AIO sandboxes.

The module is copied into a small sidecar container and executed as a script.
It deliberately supports only HTTP absolute-form requests and HTTPS CONNECT;
all other protocols remain unavailable on the sandbox's internal-only network.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import ipaddress
import json
import os
import re
import socket
import sqlite3
import string
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

MAX_HEADER_BYTES = 65_536
POLICY_DB = Path(os.environ.get("DEERFLOW_POLICY_DB", "/tmp/deerflow-network-policy.sqlite3"))
RELAY_AUTH_HEADER = "X-DeerFlow-Relay-Token"
RELAY_TOKEN_ENV = "DEERFLOW_RELAY_TOKEN"
# The policy database lives on the proxy container's read-only root filesystem,
# whose only writable space is a 16 MiB /tmp tmpfs. Events are kept bounded so a
# sandbox that requests many unique hosts cannot fill that tmpfs and break
# denial recording and approval handling for the rest of its lifetime. At the
# real row size (roughly 140 bytes) this holds the database well under 1 MiB.
MAX_EVENTS = 4000
# The request line has no token-length limit of its own, so a method can be
# nearly MAX_HEADER_BYTES long. Persisting it verbatim would let a few hundred
# rows fill the tmpfs long before MAX_EVENTS is reached. The longest standard
# method is CONNECT (7 characters); anything longer is kept only as a prefix
# for the approval card.
MAX_METHOD_CHARS = 16


class _InvalidHttpRequest(ValueError):
    pass


class _InvalidHttpBody(_InvalidHttpRequest):
    pass


class _InvalidHttpHeader(_InvalidHttpRequest):
    pass


_HTTP_TOKEN_RE = re.compile(r"\A[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
_CTL_EXCEPT_TAB_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_CTL_EXCEPT_TAB_BYTES_RE = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_ASCII_DIGITS_RE = re.compile(r"\A[0-9]+\Z")
_ASCII_HEX_BYTES_RE = re.compile(rb"\A[0-9A-Fa-f]+\Z")
_REQUEST_TARGET_RE = re.compile(r"\A[^\x00-\x20\x7f]+\Z")
_INVALID_HOST_CHARS_RE = re.compile(r"[\x00-\x20\x7f/\\?#@%]")
_INVALID_AUTHORITY_CHARS_RE = re.compile(r"[\x00-\x20\x7f/\\?#@]")
_IDNA_DOT_TRANSLATION = str.maketrans("\u3002\uff0e\uff61", "...")
_IPV4_BASE_DIGITS = {
    8: frozenset(string.octdigits),
    10: frozenset(string.digits),
    16: frozenset(string.hexdigits),
}
_FORBIDDEN_TRAILER_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "host",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def _connect_db() -> sqlite3.Connection:
    db = sqlite3.connect(POLICY_DB, timeout=5)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                request_id TEXT PRIMARY KEY,
                host TEXT NOT NULL,
                port INTEGER NOT NULL,
                method TEXT NOT NULL,
                created_at REAL NOT NULL,
                surfaced INTEGER NOT NULL DEFAULT 0,
                decision TEXT,
                decided_at REAL
            )
            """
        )
        # Databases created before decided_at existed keep their rows; retention
        # falls back to created_at for them.
        if "decided_at" not in {row[1] for row in db.execute("PRAGMA table_info(events)")}:
            db.execute("ALTER TABLE events ADD COLUMN decided_at REAL")
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS grants (
                host TEXT NOT NULL,
                port INTEGER NOT NULL,
                expires_at REAL,
                PRIMARY KEY (host, port)
            )
            """
        )
        db.commit()
    except Exception:
        db.close()
        raise
    return db


def normalize_host(raw: str) -> str | None:
    if not raw or _INVALID_HOST_CHARS_RE.search(raw):
        return None
    host = raw.translate(_IDNA_DOT_TRANSLATION).lower().rstrip(".")
    if not host or len(host) > 253:
        return None
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    if not ascii_host or len(ascii_host) > 253 or _INVALID_HOST_CHARS_RE.search(ascii_host):
        return None
    return ascii_host


def _decode_ipv4_literal(host: str) -> ipaddress.IPv4Address | None:
    """Recognize decimal, octal, hex, and shorthand IPv4 spellings.

    Mirrors ``deerflow.community.url_safety._decode_result_ipv4`` (plus WHATWG
    empty ``0x`` = 0 and leading-zero decimal fallbacks like ``08.0.0.1``)
    without importing ``url_safety`` so this module stays self-contained inside
    the sidecar container.
    """
    parts = host.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    values: list[int] = []
    for part in parts:
        if part.startswith(("0x", "0X")):
            digits = part[2:]
            if any(ch not in _IPV4_BASE_DIGITS[16] for ch in digits):
                return None
            values.append(int(digits, 16) if digits else 0)
        elif part.startswith("0") and len(part) > 1:
            digits = part[1:]
            if all(ch in _IPV4_BASE_DIGITS[8] for ch in digits):
                values.append(int(digits, 8))
            elif all(ch in _IPV4_BASE_DIGITS[10] for ch in digits):
                values.append(int(part, 10))
            else:
                return None
        else:
            if not part or any(ch not in _IPV4_BASE_DIGITS[10] for ch in part):
                return None
            values.append(int(part, 10))
    *leading, last = values
    if any(not 0 <= value <= 255 for value in leading):
        return None
    remaining_bits = 8 * (4 - len(leading))
    if not 0 <= last < 1 << remaining_bits:
        return None
    result = 0
    for value in leading:
        result = result << 8 | value
    return ipaddress.IPv4Address(result << remaining_bits | last)


def _is_ip_literal(host: str) -> bool:
    candidate = host.split("%", 1)[0]
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return _decode_ipv4_literal(candidate) is not None


def domain_matches(host: str, rule: str) -> bool:
    if rule.startswith("*."):
        suffix = rule[2:]
        return host.endswith("." + suffix) and host != suffix
    return host == rule


def _embedded_ipv4(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """Return the IPv4 address an IPv6 spelling carries, if any.

    Mirrors the embedded-IPv4 unwrapping in
    ``deerflow.community.url_safety._is_public_url_host``, plus the
    IPv4-translated prefix that url_safety rejects via is_reserved. The proxy
    module is copied into a sidecar as a single file, so it cannot import
    that module (which pulls pydantic).
    """
    embedded = address.ipv4_mapped or address.sixtofour
    if embedded is None and address in ipaddress.ip_network("64:ff9b::/96"):
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if embedded is None and address in ipaddress.ip_network("::ffff:0:0:0/96"):
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if embedded is None and 1 < int(address) < 1 << 32:
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return embedded


def address_is_public(address: str, *, allow_synthetic_dns: bool = False) -> bool:
    try:
        parsed = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(parsed, ipaddress.IPv6Address):
        # The RFC 8215 local-use translation prefix must never egress. CPython
        # classifies it as non-global only from 3.12.4 (gh-113171), and the
        # sidecar image can pin an older interpreter, so reject it explicitly
        # instead of relying on the interpreter's classification.
        if parsed in ipaddress.ip_network("64:ff9b:1::/48"):
            return False
        embedded = _embedded_ipv4(parsed)
        # NAT64 (64:ff9b::/96) and IPv4-compatible (::a.b.c.d) spellings report
        # is_global, so the flags below cannot catch a loopback, private or
        # metadata address carried inside them. Screen the IPv4 the spelling
        # actually reaches.
        if embedded is not None and not address_is_public(str(embedded), allow_synthetic_dns=allow_synthetic_dns):
            return False
    if parsed.is_global and not parsed.is_multicast and not getattr(parsed, "is_site_local", False):
        return True
    # Docker Desktop's DNS inhibition layer maps public names into the
    # benchmarking-only 198.18.0.0/15 range. Accept it only when the host
    # backend explicitly identifies Desktop; native Linux keeps rejecting it.
    return allow_synthetic_dns and parsed in ipaddress.ip_network("198.18.0.0/15")


def _static_rules() -> tuple[str, ...]:
    try:
        raw = json.loads(os.environ.get("DEERFLOW_ALLOW_DOMAINS_JSON", "[]"))
    except json.JSONDecodeError:
        return ()
    return tuple(value for value in raw if isinstance(value, str))


def _policy_mode() -> str:
    value = os.environ.get("DEERFLOW_NETWORK_MODE", "isolated")
    return value if value in {"isolated", "allowlist"} else "isolated"


def _is_granted(host: str, port: int, now: float) -> bool:
    with contextlib.closing(_connect_db()) as db, db:
        row = db.execute("SELECT expires_at FROM grants WHERE host = ? AND port = ?", (host, port)).fetchone()
        if row is None:
            return False
        expires_at = row[0]
        if expires_at is not None and float(expires_at) <= now:
            db.execute("DELETE FROM grants WHERE host = ? AND port = ?", (host, port))
            return False
        return True


def policy_allows(host: str, port: int, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if _policy_mode() != "allowlist":
        return False
    if any(domain_matches(host, rule) for rule in _static_rules()):
        return True
    return _is_granted(host, port, now)


def _prune_events(db: sqlite3.Connection) -> None:
    """Bound the size of the events table so it cannot fill the /tmp tmpfs.

    Runs inside the caller's write transaction, so it adds no extra lock
    acquisition against the Gateway's CLI reads of the same database.

    Rows fall into three classes, each pruned in its own step:

    * Superseded rows are noise. ``pending_events`` supersedes every unsurfaced
      row it does not surface, so a flood of unique hosts collapses into one
      card plus a batch of superseded rows. ``decide`` already reports ``False``
      for a superseded request, so dropping them up front changes no outcome.
      This is what keeps the flood from crowding out real, still-undecided
      denials.
    * Decided rows are history. The newest ``MAX_EVENTS`` are kept, ordered by
      when the decision was applied (``decided_at``), not when the destination
      was denied: an old card answered just now must survive a resumed run
      re-applying its decision. Pending approvals reserve capacity first, so a
      full history trims itself rather than evicting an unsurfaced denial and
      reversing the oldest-first order ``pending_events`` surfaces cards in.
    * If the table is still over ``MAX_EVENTS`` after trimming history, drop
      unsurfaced undecided rows oldest first. They have no open approval card.

    A row that has been surfaced but not yet decided is the card a user is
    looking at. It is never deleted -- removing it would leave their decision
    pointing at a request_id that no longer resolves, and enough of them to
    matter requires one poll per tool call.

    Pruning runs before the insert so an already-full database recovers instead
    of failing on every subsequent write.
    """
    total = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    if total <= MAX_EVENTS:
        return
    db.execute("DELETE FROM events WHERE decision = 'superseded'")
    # Pending approvals reserve capacity: trim resolved history to the room
    # they leave, so a full history trims itself instead of evicting an
    # unsurfaced denial and reversing the oldest-first order pending_events
    # surfaces cards in.
    pending = db.execute("SELECT COUNT(*) FROM events WHERE decision IS NULL").fetchone()[0]
    keep_decided = max(MAX_EVENTS - pending, 0)
    # History is ordered by when the decision was applied, so an old card
    # answered just now survives a resumed run re-applying its decision. The
    # most recent decision is always kept, even when pending rows alone fill
    # the cap: deleting a just-applied decision would make its replay fail.
    db.execute(
        "DELETE FROM events WHERE decision IS NOT NULL AND request_id NOT IN (SELECT request_id FROM events WHERE decision IS NOT NULL ORDER BY COALESCE(decided_at, created_at) DESC LIMIT ?)",
        (max(keep_decided, 1),),
    )
    overflow = db.execute("SELECT COUNT(*) FROM events").fetchone()[0] - MAX_EVENTS
    if overflow > 0:
        db.execute(
            "DELETE FROM events WHERE request_id IN ( SELECT request_id FROM events WHERE surfaced = 0 AND decision IS NULL ORDER BY created_at LIMIT ?)",
            (overflow,),
        )


def record_denial(host: str, port: int, method: str) -> str:
    now = time.time()
    # Truncate before persisting so the row-count cap also bounds bytes: an
    # oversized method stored verbatim could fill the tmpfs in a few hundred
    # rows. The denial response itself is unaffected.
    method = method[:MAX_METHOD_CHARS]
    with contextlib.closing(_connect_db()) as db, db:
        # Serialize the read-before-insert deduplication so simultaneous proxy
        # requests cannot create multiple approval cards for one destination.
        db.execute("BEGIN IMMEDIATE")
        recent = db.execute(
            "SELECT request_id FROM events WHERE host = ? AND port = ? AND decision IS NULL AND created_at >= ? ORDER BY created_at DESC LIMIT 1",
            (host, port, now - 30),
        ).fetchone()
        if recent is not None:
            return str(recent[0])
        # Prune after the deduplication lookup, before the insert: pruning first
        # could drop the row this request should have matched, and pruning before
        # the insert still lets an already-full database recover.
        _prune_events(db)
        request_id = str(uuid.uuid4())
        db.execute(
            "INSERT INTO events(request_id, host, port, method, created_at) VALUES (?, ?, ?, ?, ?)",
            (request_id, host, port, method, now),
        )
        return request_id


def pending_events() -> list[dict[str, object]]:
    with contextlib.closing(_connect_db()) as db, db:
        # Tool execution timestamps cannot reliably delimit proxy events: a
        # background process may emit a denial after its launching tool returns,
        # and subagent/non-interactive paths must drain events without prompting.
        # Claim the oldest unsurfaced event atomically, independent of age.
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT request_id, host, port, method, created_at FROM events WHERE surfaced = 0 AND decision IS NULL ORDER BY created_at LIMIT 1",
        ).fetchone()
        if row is not None:
            db.execute("UPDATE events SET surfaced = 1 WHERE request_id = ?", (row[0],))
            # One Human Input card makes one destination decision. Close any
            # sibling denials from the same tool call so a later retry records
            # a fresh event instead of leaving an invisible surfaced request.
            db.execute("UPDATE events SET decision = 'superseded', decided_at = ? WHERE surfaced = 0 AND decision IS NULL", (time.time(),))
    if row is None:
        return []
    return [{"request_id": row[0], "host": row[1], "port": row[2], "method": row[3], "created_at": row[4]}]


def deny_pending_events() -> int:
    """Atomically deny every event that has not been surfaced to a user."""
    with contextlib.closing(_connect_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        result = db.execute("UPDATE events SET surfaced = 1, decision = 'deny', decided_at = ? WHERE surfaced = 0 AND decision IS NULL", (time.time(),))
        return max(result.rowcount, 0)


def decide(request_id: str, decision: str, ttl: int) -> bool:
    with contextlib.closing(_connect_db()) as db, db:
        row = db.execute("SELECT host, port, decision FROM events WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            return False
        host, port, existing = str(row[0]), int(row[1]), row[2]
        if existing is not None:
            return str(existing) == decision
        if decision == "allow_temporary":
            db.execute(
                "INSERT INTO grants(host, port, expires_at) VALUES (?, ?, ?) ON CONFLICT(host, port) DO UPDATE SET expires_at = excluded.expires_at",
                (host, port, time.time() + ttl),
            )
        elif decision == "allow_sandbox":
            db.execute(
                "INSERT INTO grants(host, port, expires_at) VALUES (?, ?, NULL) ON CONFLICT(host, port) DO UPDATE SET expires_at = NULL",
                (host, port),
            )
        elif decision != "deny":
            return False
        db.execute("UPDATE events SET decision = ?, decided_at = ? WHERE request_id = ?", (decision, time.time(), request_id))
        return True


async def resolve_public(host: str, port: int) -> tuple[tuple[int, tuple], ...] | None:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    allow_synthetic_dns = os.environ.get("DEERFLOW_ALLOW_SYNTHETIC_DNS") == "1"
    public = [(family, sockaddr) for family, _socktype, _proto, _canonname, sockaddr in infos if address_is_public(str(sockaddr[0]), allow_synthetic_dns=allow_synthetic_dns)]
    if len(public) != len(infos) or not public:
        return None
    return tuple(public)


async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(65_536):
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()


async def _open_public(resolved: tuple[tuple[int, tuple], ...], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
    """Try every pre-validated DNS answer within one shared deadline."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 15
    for index, (family, sockaddr) in enumerate(resolved):
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        # Reserve an equal share of the remaining budget for every later
        # address so a black-holed first answer cannot consume the full
        # deadline and strand otherwise reachable candidates.
        attempt_timeout = remaining / (len(resolved) - index)
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(sockaddr[0], port, family=family),
                timeout=attempt_timeout,
            )
        except (OSError, TimeoutError):
            continue
    return None


async def _reject(writer: asyncio.StreamWriter, status: str, body: str) -> None:
    encoded = body.encode("utf-8")
    writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {len(encoded)}\r\nConnection: close\r\n\r\n".encode() + encoded)
    await writer.drain()
    writer.close()
    await writer.wait_closed()


def _parse_http_header_fields(header_lines: list[str]) -> list[tuple[str, str, str]]:
    """Parse one header block using a single strict field-name grammar."""
    fields: list[tuple[str, str, str]] = []
    for line in header_lines:
        if not line:
            continue
        if line.startswith((" ", "\t")) or ":" not in line:
            raise _InvalidHttpHeader("Obsolete or malformed HTTP headers are not supported")
        raw_name, raw_value = line.split(":", 1)
        if not _HTTP_TOKEN_RE.fullmatch(raw_name):
            raise _InvalidHttpHeader("HTTP field names must use token characters followed immediately by a colon")
        if _CTL_EXCEPT_TAB_RE.search(raw_value):
            raise _InvalidHttpHeader("HTTP field values cannot contain control characters")
        fields.append((raw_name, raw_name.lower(), raw_value.strip(" \t")))
    return fields


def _http_request_body_framing(header_fields: list[tuple[str, str, str]]) -> tuple[str, int]:
    """Return the strictly validated framing for one HTTP proxy request."""
    content_lengths = [value for _raw_name, name, value in header_fields if name == "content-length"]
    transfer_encodings = [value.lower() for _raw_name, name, value in header_fields if name == "transfer-encoding"]
    if content_lengths and transfer_encodings:
        raise _InvalidHttpBody("Content-Length and Transfer-Encoding cannot be combined")
    if transfer_encodings:
        if transfer_encodings != ["chunked"]:
            raise _InvalidHttpBody("Only a single chunked Transfer-Encoding is supported")
        return ("chunked", 0)
    if not content_lengths:
        return ("fixed", 0)
    if len(content_lengths) != 1 or not _ASCII_DIGITS_RE.fullmatch(content_lengths[0]):
        raise _InvalidHttpBody("Content-Length must be one non-negative decimal integer")
    try:
        return ("fixed", int(content_lengths[0]))
    except ValueError as exc:
        raise _InvalidHttpBody("Content-Length must be one non-negative decimal integer") from exc


def _build_http_outbound_header(method: str, path: str, version: str, header_fields: list[tuple[str, str, str]]) -> bytes:
    """Strip proxy/hop headers and force the one-request upstream connection closed."""
    connection_tokens = {token.strip().lower() for _raw_name, name, value in header_fields if name == "connection" for token in value.split(",") if token.strip()}
    if any(not _HTTP_TOKEN_RE.fullmatch(token) for token in connection_tokens):
        raise _InvalidHttpHeader("Connection header options must use HTTP token characters")
    if connection_tokens & {"host", "content-length", "transfer-encoding"}:
        raise _InvalidHttpBody("Connection cannot remove request framing headers")
    hop_headers = {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "upgrade",
        *connection_tokens,
    }
    kept_headers = [f"{raw_name}: {value}" for raw_name, name, value in header_fields if name not in hop_headers]
    kept_headers.append("Connection: close")
    return f"{method} {path} {version}\r\n".encode("latin-1") + "\r\n".join(kept_headers).encode("latin-1") + b"\r\n\r\n"


async def _copy_exact_request_bytes(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, length: int) -> None:
    remaining = length
    while remaining:
        chunk = await asyncio.wait_for(reader.readexactly(min(remaining, 65_536)), timeout=15)
        writer.write(chunk)
        await writer.drain()
        remaining -= len(chunk)


async def _copy_chunked_request_body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Relay exactly one strictly framed chunked body, including its trailers."""
    while True:
        line = await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=15)
        if len(line) > MAX_HEADER_BYTES:
            raise _InvalidHttpBody("Chunk header is too large")
        raw_line = line[:-2]
        if _CTL_EXCEPT_TAB_BYTES_RE.search(raw_line):
            raise _InvalidHttpBody("Chunk header cannot contain bare CR, LF, or control characters")
        raw_size, sep, _ext = raw_line.partition(b";")
        size_token = raw_size.rstrip(b" \t") if sep else raw_size
        if not _ASCII_HEX_BYTES_RE.fullmatch(size_token):
            raise _InvalidHttpBody("Invalid chunk size")
        size = int(size_token, 16)
        writer.write(line)
        await writer.drain()
        if size:
            await _copy_exact_request_bytes(reader, writer, size)
            terminator = await asyncio.wait_for(reader.readexactly(2), timeout=15)
            if terminator != b"\r\n":
                raise _InvalidHttpBody("Invalid chunk terminator")
            writer.write(terminator)
            await writer.drain()
            continue

        trailer_bytes = len(line)
        while True:
            trailer = await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=15)
            trailer_bytes += len(trailer)
            if trailer_bytes > MAX_HEADER_BYTES:
                raise _InvalidHttpBody("Chunk trailers are too large")
            if trailer != b"\r\n":
                try:
                    parsed_trailer = _parse_http_header_fields([trailer[:-2].decode("latin-1")])
                except _InvalidHttpHeader as exc:
                    raise _InvalidHttpBody("Invalid chunk trailer") from exc
                if not parsed_trailer or parsed_trailer[0][1] in _FORBIDDEN_TRAILER_HEADERS:
                    raise _InvalidHttpBody("Invalid chunk trailer")
            writer.write(trailer)
            await writer.drain()
            if trailer == b"\r\n":
                return


def _parse_port(raw_port: str) -> int | None:
    if not _ASCII_DIGITS_RE.fullmatch(raw_port) or raw_port.startswith("0") or len(raw_port) > 5:
        return None
    port = int(raw_port)
    return port if 1 <= port <= 65535 else None


def _parse_authority(authority: str, default_port: int) -> tuple[str, int] | None:
    if not authority or _INVALID_AUTHORITY_CHARS_RE.search(authority):
        return None
    if authority.startswith("["):
        closing = authority.find("]")
        if closing == -1:
            return None
        raw_host = authority[1:closing]
        rest = authority[closing + 1 :]
        if "[" in raw_host or "]" in raw_host:
            return None
        if not rest:
            port = default_port
        elif rest.startswith(":"):
            parsed_port = _parse_port(rest[1:])
            if parsed_port is None:
                return None
            port = parsed_port
        else:
            return None
        host = normalize_host(raw_host)
        if host is None:
            return None
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
        return host, port
    if "[" in authority or "]" in authority:
        return None
    if ":" in authority:
        raw_host, _sep, raw_port = authority.rpartition(":")
        if ":" in raw_host:
            return None
        parsed_port = _parse_port(raw_port)
        if parsed_port is None:
            return None
        port = parsed_port
    else:
        raw_host = authority
        port = default_port
    host = normalize_host(raw_host)
    if host is None:
        return None
    return host, port


async def _read_tls_client_hello(reader: asyncio.StreamReader) -> tuple[str, bytes] | None:
    """Read one TLS ClientHello and return its normalized SNI plus wire bytes."""
    wire = bytearray()
    handshake = bytearray()
    expected_handshake_size: int | None = None
    while len(wire) <= MAX_HEADER_BYTES:
        try:
            record_header = await asyncio.wait_for(reader.readexactly(5), timeout=15)
            record_size = int.from_bytes(record_header[3:5], "big")
            if record_header[0] != 22 or record_size <= 0 or len(wire) + 5 + record_size > MAX_HEADER_BYTES:
                return None
            record = await asyncio.wait_for(reader.readexactly(record_size), timeout=15)
        except (asyncio.IncompleteReadError, TimeoutError):
            return None
        wire.extend(record_header)
        wire.extend(record)
        handshake.extend(record)
        if expected_handshake_size is None and len(handshake) >= 4:
            if handshake[0] != 1:
                return None
            expected_handshake_size = 4 + int.from_bytes(handshake[1:4], "big")
            if expected_handshake_size > MAX_HEADER_BYTES:
                return None
        if expected_handshake_size is not None and len(handshake) >= expected_handshake_size:
            break
    if expected_handshake_size is None or len(handshake) < expected_handshake_size:
        return None

    hello = memoryview(handshake)[4:expected_handshake_size]
    try:
        offset = 2 + 32
        if offset >= len(hello):
            return None
        offset += 1 + hello[offset]
        if offset + 2 > len(hello):
            return None
        cipher_size = int.from_bytes(hello[offset : offset + 2], "big")
        offset += 2 + cipher_size
        if offset >= len(hello):
            return None
        offset += 1 + hello[offset]
        if offset + 2 > len(hello):
            return None
        extensions_size = int.from_bytes(hello[offset : offset + 2], "big")
        offset += 2
        extensions_end = offset + extensions_size
        if extensions_end != len(hello):
            return None
        sni: str | None = None
        seen_sni_extension = False
        while offset + 4 <= extensions_end:
            extension_type = int.from_bytes(hello[offset : offset + 2], "big")
            extension_size = int.from_bytes(hello[offset + 2 : offset + 4], "big")
            offset += 4
            extension = hello[offset : offset + extension_size]
            offset += extension_size
            if offset > extensions_end:
                return None
            # Reject encrypted ClientHello: its hidden SNI cannot be compared
            # with the approved CONNECT host without TLS interception.
            if extension_type in {0xFE0D, 0xFFCE}:
                return None
            if extension_type != 0:
                continue
            # RFC 5246 §7.4.1.4 / RFC 8446 §4.2 forbid duplicate extensions and
            # RFC 6066 §3 forbids duplicate host_name entries inside SNI.
            if seen_sni_extension or len(extension) < 5:
                return None
            seen_sni_extension = True
            names_size = int.from_bytes(extension[0:2], "big")
            if names_size == 0 or 2 + names_size != len(extension):
                return None
            cursor = 2
            while cursor < len(extension):
                if cursor + 3 > len(extension):
                    return None
                name_type = extension[cursor]
                name_size = int.from_bytes(extension[cursor + 1 : cursor + 3], "big")
                cursor += 3
                if name_size == 0 or cursor + name_size > len(extension):
                    return None
                if name_type == 0:
                    if sni is not None:
                        return None
                    raw_sni = bytes(extension[cursor : cursor + name_size]).decode("ascii")
                    normalized_sni = normalize_host(raw_sni)
                    if normalized_sni is None or _is_ip_literal(normalized_sni):
                        return None
                    sni = normalized_sni
                cursor += name_size
        if offset != extensions_end:
            return None
        return (sni, bytes(wire)) if sni is not None else None
    except (IndexError, UnicodeDecodeError, ValueError):
        return None


async def handle_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
        await _reject(writer, "400 Bad Request", "Invalid proxy request")
        return
    if len(header) > MAX_HEADER_BYTES:
        await _reject(writer, "431 Request Header Fields Too Large", "Proxy request headers are too large")
        return
    try:
        request_line, *header_lines = header.decode("latin-1").split("\r\n")
        method, target, version = request_line.split(" ", 2)
    except ValueError:
        await _reject(writer, "400 Bad Request", "Invalid proxy request line")
        return
    if not _HTTP_TOKEN_RE.fullmatch(method) or not _REQUEST_TARGET_RE.fullmatch(target):
        await _reject(writer, "400 Bad Request", "Invalid proxy request line")
        return
    if version not in {"HTTP/1.0", "HTTP/1.1"}:
        await _reject(writer, "400 Bad Request", "Unsupported HTTP version")
        return
    try:
        header_fields = _parse_http_header_fields(header_lines)
    except _InvalidHttpHeader as exc:
        await _reject(writer, "400 Bad Request", str(exc))
        return

    method = method.upper()
    if method == "CONNECT":
        parsed = _parse_authority(target, 443)
        if parsed is None:
            await _reject(writer, "400 Bad Request", "Invalid CONNECT authority")
            return
        if parsed[1] != 443:
            await _reject(writer, "403 Forbidden", "Only HTTPS CONNECT on port 443 is supported")
            return
        host, port = parsed
        outbound_header = None
    else:
        if "#" in target:
            await _reject(writer, "400 Bad Request", "HTTP request target cannot contain a fragment")
            return
        parsed_url = urlsplit(target)
        if parsed_url.scheme.lower() != "http" or not parsed_url.netloc:
            await _reject(writer, "403 Forbidden", "Only HTTP absolute-form requests and HTTPS CONNECT are supported")
            return
        parsed_target = _parse_authority(parsed_url.netloc, 80)
        if parsed_target is None:
            await _reject(writer, "400 Bad Request", "Invalid destination authority")
            return
        host, port = parsed_target
        if port != 80:
            await _reject(writer, "403 Forbidden", "Only HTTP on port 80 is supported")
            return
        path = parsed_url.path or "/"
        if parsed_url.query:
            path += "?" + parsed_url.query
        host_headers = [value for _raw_name, name, value in header_fields if name == "host"]
        host_authority = _parse_authority(host_headers[0], 80) if len(host_headers) == 1 else None
        if host_authority != (host, port):
            await _reject(writer, "400 Bad Request", "HTTP Host header must match the approved proxy destination")
            return
        if any(name == "expect" for _raw_name, name, _value in header_fields):
            await _reject(writer, "417 Expectation Failed", "Expect is not supported by the sandbox network proxy")
            return
        try:
            body_mode, body_length = _http_request_body_framing(header_fields)
            outbound_header = _build_http_outbound_header(method, path, version, header_fields)
        except _InvalidHttpRequest as exc:
            await _reject(writer, "400 Bad Request", str(exc))
            return

    if _is_ip_literal(host):
        await _reject(writer, "403 Forbidden", "IP-literal destinations are not allowed by sandbox network policy")
        return
    try:
        allowed = policy_allows(host, port)
    except sqlite3.Error as exc:
        # The policy lookup reads grants and may rewrite an expired one, so it
        # can fail when the tmpfs holding the database is full. Fail closed
        # without recording: a transient lookup failure must not create an
        # approval card for a destination that may already hold a grant, since
        # answering it with "Allow temporarily" would replace a sandbox-lifetime
        # grant with an expiring one.
        print(f"network policy lookup for {host}:{port} failed: {exc}", file=sys.stderr)
        await _reject(writer, "403 Forbidden", f"Sandbox network policy denied {host}:{port}")
        return
    if not allowed:
        detail = ""
        if os.environ.get("DEERFLOW_RECORD_DENIALS") == "1":
            # Recording is best effort. An exception escaping this handler would
            # close the connection without a response, so a sandbox would see a
            # reset where the policy meant a clean denial. sqlite3 errors are not
            # OSError subclasses, so catch them explicitly.
            try:
                detail = f" (request {record_denial(host, port, method)})"
            except sqlite3.Error as exc:
                print(f"network policy denial for {host}:{port} was not recorded: {exc}", file=sys.stderr)
        await _reject(writer, "403 Forbidden", f"Sandbox network policy denied {host}:{port}{detail}")
        return
    resolved = await resolve_public(host, port)
    if resolved is None:
        await _reject(writer, "403 Forbidden", "Destination did not resolve exclusively to public addresses")
        return
    upstream = await _open_public(resolved, port)
    if upstream is None:
        await _reject(writer, "403 Forbidden", "Destination did not resolve exclusively to public addresses")
        return
    upstream_reader, upstream_writer = upstream
    if method == "CONNECT":
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        client_hello = await _read_tls_client_hello(reader)
        if client_hello is None or client_hello[0] != host:
            upstream_writer.close()
            await upstream_writer.wait_closed()
            writer.close()
            await writer.wait_closed()
            return
        upstream_writer.write(client_hello[1])
        await upstream_writer.drain()
        await asyncio.gather(_relay(reader, upstream_writer), _relay(upstream_reader, writer))
        return

    upstream_writer.write(outbound_header or b"")
    await upstream_writer.drain()
    try:
        if body_mode == "chunked":
            await _copy_chunked_request_body(reader, upstream_writer)
        else:
            await _copy_exact_request_bytes(reader, upstream_writer, body_length)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, _InvalidHttpBody) as exc:
        upstream_writer.close()
        await upstream_writer.wait_closed()
        await _reject(writer, "400 Bad Request", str(exc) or "Invalid HTTP request body")
        return
    if upstream_writer.can_write_eof():
        upstream_writer.write_eof()
        await upstream_writer.drain()
    try:
        # One request per client connection is intentional. Relaying arbitrary
        # remaining client bytes would let a pipelined request bypass the next
        # destination/Host policy check.
        await _relay(upstream_reader, writer)
    finally:
        with contextlib.suppress(Exception):
            upstream_writer.close()
            await upstream_writer.wait_closed()


async def handle_relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
        await _reject(writer, "400 Bad Request", "Invalid sandbox relay request")
        return
    if len(header) > MAX_HEADER_BYTES:
        await _reject(writer, "431 Request Header Fields Too Large", "Sandbox relay request headers are too large")
        return
    try:
        _request_line, *header_lines = header.decode("latin-1").split("\r\n")
        header_fields = _parse_http_header_fields(header_lines)
    except (UnicodeDecodeError, _InvalidHttpHeader):
        await _reject(writer, "400 Bad Request", "Invalid sandbox relay request headers")
        return
    expected_token = os.environ.get(RELAY_TOKEN_ENV, "")
    presented_tokens = [value for _raw_name, name, value in header_fields if name == RELAY_AUTH_HEADER.lower()]
    presented_token = presented_tokens[0].encode("latin-1") if len(presented_tokens) == 1 else b""
    if not expected_token or len(presented_tokens) != 1 or not hmac.compare_digest(presented_token, expected_token.encode()):
        await _reject(writer, "403 Forbidden", "Sandbox relay authentication failed")
        return

    target = os.environ.get("DEERFLOW_SANDBOX_TARGET", "")
    parsed = _parse_authority(target, 8080)
    if parsed is None:
        await _reject(writer, "502 Bad Gateway", "Sandbox relay target is invalid")
        return
    try:
        upstream_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(parsed[0], parsed[1]), timeout=5)
    except (OSError, TimeoutError):
        await _reject(writer, "502 Bad Gateway", "Sandbox is not ready")
        return
    upstream_writer.write(header)
    await upstream_writer.drain()
    await asyncio.gather(_relay(reader, upstream_writer), _relay(upstream_reader, writer))


async def serve() -> None:
    _connect_db().close()
    proxy = await asyncio.start_server(handle_proxy, "0.0.0.0", 3128, limit=MAX_HEADER_BYTES)
    relay = await asyncio.start_server(handle_relay, "0.0.0.0", 8080, limit=MAX_HEADER_BYTES)
    async with proxy, relay:
        await asyncio.gather(proxy.serve_forever(), relay.serve_forever())


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("serve")
    subparsers.add_parser("pending")
    subparsers.add_parser("deny-pending")
    decide_parser = subparsers.add_parser("decide")
    decide_parser.add_argument("request_id")
    decide_parser.add_argument("decision", choices=("deny", "allow_temporary", "allow_sandbox"))
    decide_parser.add_argument("--ttl", type=int, default=300)
    args = parser.parse_args()
    if args.command == "serve":
        asyncio.run(serve())
        return 0
    if args.command == "pending":
        print(json.dumps(pending_events(), separators=(",", ":")))
        return 0
    if args.command == "deny-pending":
        print(deny_pending_events())
        return 0
    if args.command == "decide":
        return 0 if decide(args.request_id, args.decision, args.ttl) else 2
    parser.error("a command is required")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
