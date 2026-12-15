"""Shared domain source selection for bundled search providers.

This module selects result sources by URL host. It does not resolve DNS, follow
redirects, or grant permission to fetch a URL.
"""

import re
from collections.abc import Mapping
from ipaddress import IPv4Address, ip_address
from urllib.parse import urlparse

import idna


def normalize_domain(value: object) -> str:
    """Accept DNS domains only, using IDNA2008 with UTS #46 mapping."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("expected a domain string")
    try:
        # UTS #46 mapping is context-sensitive; do not lowercase before it.
        # Strip one root dot after UTS #46 maps Unicode full stops (e.g. U+3002) to '.'.
        domain = idna.uts46_remap(value).removesuffix(".")
        # Keep legacy DNS validation for ordinary ASCII labels. IDNA2008 owns
        # Unicode labels and validates existing A-labels.
        domain = ".".join(idna.encode(label).decode("ascii") if not label.isascii() or label.startswith("xn--") else label for label in domain.split(".")).lower()
    except UnicodeError as exc:
        raise ValueError("invalid IDNA domain") from exc
    labels = domain.split(".")
    if len(domain) > 253 or len(labels) < 2 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
        raise ValueError("expected a DNS domain without scheme, port, path or operators")
    try:
        ip_address(domain)
    except ValueError:
        if _decode_ipv4(domain) is None:
            return domain
    raise ValueError("IP literals are not domains")


def domain_list(extra: Mapping[str, object], name: str) -> list[str]:
    """Parse and normalize one deployment-owned domain list."""
    values = extra.get(name, [])
    if not isinstance(values, list) or len(values) > 10:
        raise ValueError(f"{name} must be a list of at most 10 domains")
    try:
        return list(dict.fromkeys(normalize_domain(value) for value in values))
    except ValueError as exc:
        raise ValueError(f"Invalid {name}: {exc}") from exc


def matches_domain_scope(value: object, include: list[str], exclude: list[str]) -> bool:
    """Return whether a result URL host survives the domain include/exclude scope."""
    # This is source selection, not DNS resolution or a fetch permission check.
    if not isinstance(value, str) or any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        return False
    try:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username is not None or parsed.password is not None:
            return False
        _ = parsed.port  # Reject malformed/out-of-range ports; preserve :0 and empty-port behavior.
        # parsed.hostname lowercases before UTS #46; retain the original host.
        raw_host = parsed.netloc
        if not raw_host.startswith("[") and ":" in raw_host:
            raw_host = raw_host.rsplit(":", 1)[0]
        host = normalize_domain(raw_host)
    except ValueError:
        return False

    def matches(domains: list[str]) -> bool:
        return any(host == domain or host.endswith("." + domain) for domain in domains)

    return not matches(exclude) and (not include or matches(include))


def _decode_ipv4(host: str) -> IPv4Address | None:
    """Decode obfuscated IPv4 literals that ``ip_address`` rejects.

    Mirrors the permissive ``inet_aton`` parsing many HTTP clients use, so that
    integer (``2130706433``), hex (``0x7f000001``) and octal (``0177.0.0.1``)
    encodings of an address are recognized. Returns an ``IPv4Address`` when the
    host decodes to one, otherwise ``None`` (e.g. real domains like
    ``cafe.com`` fail to decode and are left for the caller to treat as a host).

    Keep behavior in sync with ``url_safety._decode_result_ipv4``. That separate
    URL-safety owner is intentionally unchanged by this source-selection slice.
    """
    parts = host.split(".")
    if not 1 <= len(parts) <= 4:
        return None

    values: list[int] = []
    for part in parts:
        if not part:
            return None
        try:
            if part.startswith(("0x", "0X")):
                values.append(int(part, 16))
            elif part.startswith("0") and len(part) > 1:
                values.append(int(part, 8))
            else:
                values.append(int(part, 10))
        except ValueError:
            return None

    *leading, last = values
    for value in leading:
        if not 0 <= value <= 0xFF:
            return None
    max_last = (1 << (8 * (4 - len(leading)))) - 1
    if not 0 <= last <= max_last:
        return None

    result = 0
    for value in leading:
        result = (result << 8) | value
    result = (result << (8 * (4 - len(leading)))) | last
    return ip_address(result)
