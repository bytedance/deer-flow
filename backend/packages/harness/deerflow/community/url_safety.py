"""Shared URL safety checks for server-side web tools."""

from __future__ import annotations

import ipaddress
import re
import socket
import string
from collections.abc import Callable
from urllib.parse import ParseResult, urlparse

import idna
from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

_BLOCKED_HOSTNAMES = {"localhost", "metadata.google.internal"}
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")
_INVALID_HOST_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\s#/<>?@\[\\\]^|%]")
_IPV4_BASE_DIGITS = {
    8: frozenset(string.octdigits),
    10: frozenset(string.digits),
    16: frozenset(string.hexdigits),
}
_NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_HTTP_URL = TypeAdapter(AnyHttpUrl)


def _has_control_chars(value: str) -> bool:
    return _CONTROL_CHARS_RE.search(value) is not None


def _normalize_hostname(host: str) -> str | None:
    """Canonicalize whitespace, UTS #46 / IDNA2008 A-labels, case, and trailing dots.

    Returns an ASCII hostname (Punycode A-labels for internationalized names) so
    DNS resolution uses the same IDNA2008 target as ``httpx`` and ``pydantic``,
    rather than Python ``socket``'s IDNA2003 encoding. Returns ``None`` when the
    hostname contains parser-divergence characters (percent-encoding, control
    characters, whitespace, or forbidden host delimiters) or fails UTS #46 /
    IDNA2008 validation, so callers fail closed.
    """
    raw = host.strip()
    if not raw or _INVALID_HOST_CHARS_RE.search(raw) is not None:
        return None
    try:
        # UTS #46 mapping is context-sensitive; run it before lowercasing.
        remapped = idna.uts46_remap(raw, std3_rules=False, transitional=False)
    except UnicodeError:
        return None
    normalized = remapped.lower().rstrip(".")
    if not normalized or _INVALID_HOST_CHARS_RE.search(normalized) is not None:
        return None
    if not normalized.isascii():
        try:
            normalized = idna.encode(normalized).decode("ascii")
        except UnicodeError:
            return None
    return normalized


def _is_blocked_hostname(normalized_host: str | None) -> bool:
    return not normalized_host or normalized_host in _BLOCKED_HOSTNAMES or normalized_host.endswith(".localhost")


def _embedded_ipv4(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """Extract an IPv4 address embedded in a mapped, 6to4, NAT64, or IPv4-compatible IPv6 address."""
    embedded = address.ipv4_mapped or address.sixtofour
    if embedded is None and address in _NAT64_WELL_KNOWN_PREFIX:
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if embedded is None and 1 < int(address) < 1 << 32:
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return embedded


def safe_public_result_url(value: object) -> str:
    """Screen an untrusted result URL without doing DNS or network I/O.

    This only filters URLs returned to callers. Downloaders must still check
    the resolved address at connection time.
    """
    if not isinstance(value, str):
        return ""
    url = value.strip()
    parsed = _parse_url(url)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        return ""
    return url if _is_public_url_host(parsed.hostname) else ""


def validate_hosted_fetch_url(url: str) -> str | None:
    """Check a hosted reader's input locally. The provider resolves the host."""
    if isinstance(url, str) and ("[" in url or "]" in url):
        # Strict parsing needs brackets in query parameters like tag[] escaped.
        # Only this check uses the escaped form. Readers receive the original URL.
        before_fragment, hash_mark, fragment = url.partition("#")
        base, question_mark, query = before_fragment.partition("?")
        escaped_query = query.replace("[", "%5B").replace("]", "%5D")
        url = f"{base}{question_mark}{escaped_query}{hash_mark}{fragment}"
    try:
        parsed = _HTTP_URL.validate_python(url, strict=True)
    except ValidationError:
        return "Error: Expected an absolute HTTP(S) URL"
    if parsed.username is not None or parsed.password is not None:
        return "Error: Hosted readers require a URL without embedded credentials"
    # The HTTP parser canonicalizes international names and brackets IPv6 hosts.
    if not parsed.host or not _is_public_url_host(parsed.host.strip("[]")):
        return "Error: Hosted readers require a public URL"
    return None


def _is_public_url_host(host: str) -> bool:
    # Normalize via UTS #46 / IDNA2008 so fullwidth characters, soft hyphens,
    # circled digits, and Unicode label separators cannot masquerade as DNS names.
    normalized = _normalize_hostname(host)
    if _is_blocked_hostname(normalized):
        return False
    assert normalized is not None

    try:
        address: ipaddress._BaseAddress = ipaddress.ip_address(normalized)
    except ValueError:
        decoded = _decode_result_ipv4(normalized)
        if decoded is None:
            return True
        address = decoded
    return not is_blocked_address(address)


def _decode_result_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Recognize decimal, octal and hex IPv4 spellings accepted by clients."""
    parts = host.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    values: list[int] = []
    for part in parts:
        if part.startswith(("0x", "0X")):
            base, digits = 16, part[2:]
        elif part.startswith("0") and len(part) > 1:
            base, digits = 8, part[1:]
        else:
            base, digits = 10, part
        if not digits or any(ch not in _IPV4_BASE_DIGITS[base] for ch in digits):
            return None
        values.append(int(digits, base))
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


def resolve_host_addresses(hostname: str) -> list[ipaddress._BaseAddress]:
    """Resolve a hostname to all IP addresses for SSRF screening.

    Blocking: this is a synchronous DNS lookup, so async callers must run it
    (or :func:`validate_public_http_url`) via ``asyncio.to_thread``.
    """
    addresses: list[ipaddress._BaseAddress] = []
    try:
        infos = socket.getaddrinfo(hostname, None)
    except (socket.gaierror, UnicodeError):
        return addresses
    for info in infos:
        # ``getaddrinfo`` can return entries with non-INET families (e.g.
        # AF_UNIX on some platforms, AF_NETLINK on Linux). ``ip_address`` only
        # understands IPv4/IPv6, so anything else raises ``ValueError`` and the
        # bare ``except`` below would silently swallow it — leaving the caller
        # to think the host resolved to zero useful addresses. Filter upfront
        # so only address families the downstream code can reason about reach
        # the ``ip_address`` call.
        if info[0] not in (socket.AF_INET, socket.AF_INET6):
            continue
        sockaddr = info[4]
        try:
            addresses.append(ipaddress.ip_address(sockaddr[0]))
        except ValueError:
            continue
    return addresses


def is_blocked_address(address: ipaddress._BaseAddress) -> bool:
    """Return True for addresses web tools should not reach by default.

    ``not is_global`` catches special-purpose ranges the individual flags miss,
    notably the 100.64.0.0/10 shared address space (CGNAT, Tailscale, and
    Alibaba Cloud's ``100.100.100.200`` instance metadata endpoint). The flags
    stay because some non-public forms still report ``is_global``, such as the
    NAT64 spelling of a metadata address (``64:ff9b::a9fe:a9fe``). IPv6
    addresses that embed an IPv4 address (IPv4-mapped, 6to4, NAT64, or
    IPv4-compatible) are also checked against the embedded target.
    """
    if isinstance(address, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(address)
        if embedded is not None and is_blocked_address(embedded):
            return True
    return not address.is_global or address.is_private or address.is_loopback or address.is_link_local or address.is_reserved or address.is_multicast or address.is_unspecified


def resolve_public_addresses(
    hostname: str,
    *,
    action: str = "connect to",
    resolver: Callable[[str], list[ipaddress._BaseAddress]] | None = None,
) -> list[ipaddress._BaseAddress]:
    """Resolve *hostname* once and return the addresses a connection may use.

    Raises ``ValueError`` carrying the same ``"Error: ..."`` message
    :func:`validate_public_http_url` returns when the host must be refused. A
    caller that connects to exactly these addresses, instead of resolving the
    name again at connect time, closes the DNS-rebinding window a check-only
    screen leaves open. Blocking like :func:`resolve_host_addresses`.
    """
    normalized_host = _normalize_hostname(hostname)
    if _is_blocked_hostname(normalized_host):
        raise ValueError(f"Error: Refusing to {action} a private or loopback address")
    assert normalized_host is not None

    try:
        literal_ip: ipaddress._BaseAddress | None = ipaddress.ip_address(normalized_host)
    except ValueError:
        literal_ip = _decode_result_ipv4(normalized_host)

    if literal_ip is not None:
        candidates = [literal_ip]
    else:
        resolve = resolver or resolve_host_addresses
        candidates = resolve(normalized_host)
        if not candidates:
            raise ValueError("Error: URL host could not be resolved")

    if any(is_blocked_address(addr) for addr in candidates):
        raise ValueError(f"Error: Refusing to {action} a private, loopback, or metadata address")
    return candidates


def _parse_url(value: str) -> ParseResult | None:
    """Parse a URL, returning ``None`` for malformed or ambiguous input.

    ``urlparse`` raises ``ValueError`` for some malformed authorities (for
    example an unmatched IPv6 bracket or an invalid port) and silently strips
    ASCII tab/CR/LF characters. The validators' contract is to return an
    ``"Error: ..."`` string, so callers must never see that exception.

    Rejecting control characters, backslashes, whitespace, multiple ``@``
    separators, raw brackets in userinfo, and percent-encoded hostnames closes
    RFC 3986 vs WHATWG URL parser divergences across Python, browsers, and
    delegated fetch services. Mirrors the SkillScan host parser (#8017).
    Non-string input is malformed too, matching :func:`safe_public_result_url`.
    """
    if not isinstance(value, str) or _has_control_chars(value):
        return None
    try:
        parsed = urlparse(value)
        _ = parsed.port
        host = parsed.hostname
    except ValueError:
        return None
    netloc = parsed.netloc
    if "\\" in netloc or netloc.count("@") > 1 or _WHITESPACE_RE.search(netloc) is not None:
        return None
    userinfo, _, _ = netloc.rpartition("@")
    if "[" in userinfo or "]" in userinfo:
        return None
    if host is not None and "%" in host:
        return None
    return parsed


def _parse_http_url(url: str) -> ParseResult:
    parsed = _parse_url(url)
    if parsed is None:
        raise ValueError("Error: URL could not be parsed")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Error: Only http:// and https:// URLs are supported")
    return parsed


def resolve_public_http_addresses(
    url: str,
    *,
    action: str = "connect to",
    resolver: Callable[[str], list[ipaddress._BaseAddress]] | None = None,
) -> list[ipaddress._BaseAddress]:
    """Validate an http(s) URL and return the vetted public addresses to use.

    Applies the same URL checks as :func:`validate_public_http_url` and returns
    the normalized addresses from :func:`resolve_public_addresses` directly.
    Blocking like :func:`resolve_public_addresses`.
    """
    parsed = _parse_http_url(url)
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Error: URL host could not be parsed")
    return resolve_public_addresses(hostname, action=action, resolver=resolver)


def validate_public_http_url(
    url: str,
    *,
    allow_private_addresses: bool = False,
    action: str = "fetch",
    resolver: Callable[[str], list[ipaddress._BaseAddress]] | None = None,
) -> str | None:
    """Validate an http(s) URL before a server-side web tool fetches it.

    Returns an ``"Error: ..."`` string when the URL should be rejected, or
    ``None`` when the caller may proceed.  The check is intentionally conservative
    for self-hosted fetch/render services because those services run inside the
    deployment network and can otherwise reach cloud metadata or private hosts.

    A hostname URL is resolved synchronously; from a coroutine, call this via
    ``asyncio.to_thread`` so a slow DNS answer cannot stall the event loop.

    The check runs at validation time only. A caller that connects later
    resolves the name again, so a rebinding DNS server can still hand that
    connect a private address unless the connection is pinned to the vetted
    IPs (:func:`resolve_public_addresses`), as ``deerflow.mcp.personal_network``
    and the browser egress proxy do. Delegated fetch services (Browserless,
    crawl4ai, fastcrw, firecrawl) resolve on their own side and cannot be pinned
    from here.
    """
    try:
        parsed = _parse_http_url(url)
    except ValueError as exc:
        return str(exc)

    if allow_private_addresses:
        return None

    hostname = parsed.hostname
    if not hostname:
        return "Error: URL host could not be parsed"

    try:
        resolve_public_addresses(hostname, action=action, resolver=resolver)
    except ValueError as exc:
        return str(exc)
    return None


def validate_delegated_backend_url(
    base_url: str,
    *,
    network_isolation_confirmed: bool = False,
    resolver: Callable[[str], list[ipaddress._BaseAddress]] | None = None,
) -> str | None:
    """Validate a delegated fetch backend's base URL before delegating navigation.

    Browserless, Crawl4AI, fastCRW, and Firecrawl resolve the target URL, follow
    redirects, and load subresources in the backend's own network namespace, so
    the target-URL screen in :func:`validate_public_http_url` cannot be enforced
    end-to-end. The only safe way to delegate is to ensure the backend's outbound
    network is isolated from the deployment's private and metadata networks.

    A backend reachable at a public address (for example Browserless Cloud) runs
    outside the deployment network, so delegation needs no extra confirmation. A
    backend at a loopback, private, or unverifiable address is self-hosted inside
    the deployment network, so this fails closed unless the operator confirms the
    backend's egress is isolated via ``network_isolation_confirmed=True``.

    The check resolves the backend hostname once, at validation time only. A
    backend client built afterwards connects by hostname and resolves the name
    again, so a DNS name that answers with a public address during screening and
    a private one at connect time still passes. Pin the connection to the vetted
    addresses (:func:`resolve_public_addresses`) to close that rebinding window.

    Returns an ``"Error: ..."`` string when delegation must be refused, or
    ``None`` when the caller may proceed. Blocking like
    :func:`resolve_public_addresses`; from a coroutine, call it via
    ``asyncio.to_thread``.
    """
    parsed = _parse_url(base_url)
    if parsed is None:
        return "Error: Backend URL could not be parsed"
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "Error: Only http:// and https:// backend URLs are supported"

    if network_isolation_confirmed:
        return None

    hostname = parsed.hostname
    if not hostname:
        return "Error: Backend URL host could not be parsed"

    try:
        resolve_public_addresses(hostname, action="delegate to", resolver=resolver)
    except ValueError as exc:
        return f"{exc}. To delegate to a self-hosted backend, set network_isolation_confirmed: true."
    return None
