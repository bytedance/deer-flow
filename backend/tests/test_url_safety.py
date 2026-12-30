"""Address classification shared by every SSRF-screened web tool."""

import ipaddress

import pytest

from deerflow.community.url_safety import (
    is_blocked_address,
    resolve_public_addresses,
    safe_public_result_url,
    validate_delegated_backend_url,
    validate_hosted_fetch_url,
    validate_public_http_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "relative/path",
        "ftp://example.com/report",
        "https:///report",
        "https://example.com:invalid/report",
        "https://example.com:65536/report",
        "https://example.com:invalid/catalog?tag[]=api",
        "https://example.com/catalog[old]?tag[]=api",
        "https://example.com/catalog?tag[]=bad%zz",
        "https://example.com/catalog#details?tag[]=api",
        "https://example.com/report\n",
        "https://example.com/one\x7ftwo",
        "https://reader@example.com/report",
        "https://reader:password@example.com/report",
        "http://localhost/",
        "http://app.localhost./",
        "http://metadata.google.internal/",
        "http://192.168.1.1/",
        "http://[::1]/",
    ],
)
def test_hosted_fetch_rejects_unsupported_targets(url):
    error = validate_hosted_fetch_url(url)

    assert error is not None
    assert url not in error


@pytest.mark.parametrize(
    "url",
    [
        "https://docs.example/report%2F2026?sig=Ab%2B0%3D",
        "https://docs.example/catalog?filter[tag][]=api&filter[tag][]=guides#details",
        "http://bücher.example:8080/katalog",
        "https://8.8.8.8/",
        "https://[2606:4700:4700::1111]/?tag[]=api",
    ],
)
def test_hosted_fetch_accepts_public_targets_without_dns(monkeypatch, url):
    monkeypatch.setattr("socket.getaddrinfo", lambda *args: pytest.fail("hosted reader target was resolved locally"))

    assert validate_hosted_fetch_url(url) is None


@pytest.mark.parametrize(
    "address",
    [
        "100.64.0.0",
        "100.64.1.1",  # CGNAT / Tailscale node
        "100.100.100.200",  # Alibaba Cloud ECS instance metadata
        "100.127.255.255",
        "::ffff:100.100.100.200",  # IPv4-mapped spelling of the same endpoint
    ],
)
def test_shared_address_space_is_blocked(address):
    assert is_blocked_address(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        # NAT64 spelling of a metadata address reports is_global, so the
        # reserved/private flags must keep applying alongside it.
        "64:ff9b::a9fe:a9fe",
    ],
)
def test_previously_blocked_addresses_stay_blocked(address):
    assert is_blocked_address(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", ["8.8.8.8", "93.184.215.14", "100.63.255.255", "100.128.0.0", "2606:4700:4700::1111"])
def test_public_addresses_stay_reachable(address):
    assert not is_blocked_address(ipaddress.ip_address(address))


def test_validator_refuses_a_hostname_resolving_into_shared_address_space():
    error = validate_public_http_url("http://metadata.example/latest/meta-data/", resolver=lambda _host: [ipaddress.ip_address("100.100.100.200")])

    assert error == "Error: Refusing to fetch a private, loopback, or metadata address"


@pytest.mark.parametrize(
    "base_url",
    [
        "http://localhost:3032",
        "http://127.0.0.1:3032",
        "http://10.0.0.5:3032",
        "http://169.254.169.254:3032",
        "http://[::1]:3032",
    ],
)
def test_delegated_backend_fails_closed_on_private_addresses(base_url):
    error = validate_delegated_backend_url(base_url)

    assert error is not None
    assert "network_isolation_confirmed" in error


def test_delegated_backend_fails_closed_when_unresolvable():
    error = validate_delegated_backend_url("http://browserless:3000", resolver=lambda _host: [])

    assert error is not None
    assert "network_isolation_confirmed" in error


def test_delegated_backend_allows_public_address():
    error = validate_delegated_backend_url("https://production-sfo.browserless.io", resolver=lambda _host: [ipaddress.ip_address("93.184.216.34")])

    assert error is None


def test_delegated_backend_allows_private_when_isolation_confirmed():
    assert validate_delegated_backend_url("http://10.0.0.5:3032", network_isolation_confirmed=True) is None


def test_delegated_backend_rejects_non_http_scheme():
    assert validate_delegated_backend_url("ftp://example.com") == "Error: Only http:// and https:// backend URLs are supported"


def _must_not_resolve(_host):
    raise AssertionError("a malformed URL must be rejected before DNS resolution")


# A raw bracket in the userinfo slot is malformed per RFC 3986. urlparse()
# rejects some of these forms itself; the others are caught by the userinfo
# check in _parse_url(), which mirrors the SkillScan host parser (#8017).
# One list drives both validators so a newly discovered malformed shape is
# covered by both at once.
_MALFORMED_URLS = [
    "http://[::1/api",  # unmatched IPv6 bracket: urlparse() raises ValueError
    "http://[::1]@Example.COM/api",  # bracketed userinfo: urlparse() raises on some versions
    "http://[]@example.com/api",  # empty bracketed host in userinfo: urlparse() raises
    "http://[@[::1]/",  # raw "[" in userinfo: urlparse() succeeds, userinfo check fires
    "http://u]@[::1]/",  # raw "]" in userinfo: exercises the closing-bracket half
    "http://[127.0.0.1]@[2606:4700:4700::1111]/",  # bracketed userinfo before IPv6 host
    "http://a@b[c]@[2606:4700:4700::1111]/",  # multiple "@" and brackets in authority
    "http://user@127.0.0.1@8.8.8.8/",  # multiple "@" causes RFC 3986 vs WHATWG split
    "http://169.254.169.254\\@8.8.8.8/latest/meta-data/",  # backslash authority confusion
    "http://127.0.0.1\\@8.8.8.8/secret",
    "http://localhost\\@8.8.8.8/secret",
    "http://metadata.google.internal\\@8.8.8.8/computeMetadata/v1/",
    "http://%31%32%37.0.0.1/secret",  # percent-encoded IPv4 host
    "http://%6c%6f%63%61%6c%68%6f%73%74/secret",  # percent-encoded localhost
    "http://%31%36%39.%32%35%34.%31%36%39.%32%35%34/latest/meta-data/",
    "http://loc\talhost/secret",  # ASCII tab stripped by WHATWG/urlparse
    "http://loc\nalhost/secret",  # ASCII LF stripped by WHATWG/urlparse
    "http://loc\ralhost/secret",  # ASCII CR stripped by WHATWG/urlparse
    "http://127.0.0.1 /secret",  # whitespace inside authority
    "http://[fe80::1%25eth0]/",  # IPv6 zone ID
    "http://example.com:\uff18\uff10/",  # non-ASCII port digits
    "http://example.com:invalid/",
]


@pytest.mark.parametrize("url", _MALFORMED_URLS)
def test_public_validator_returns_error_for_malformed_url(url):
    error = validate_public_http_url(url, resolver=_must_not_resolve)

    assert error == "Error: URL could not be parsed"


@pytest.mark.parametrize("url", _MALFORMED_URLS)
def test_delegated_backend_validator_returns_error_for_malformed_url(url):
    error = validate_delegated_backend_url(url, resolver=_must_not_resolve)

    assert error == "Error: Backend URL could not be parsed"


@pytest.mark.parametrize("url", _MALFORMED_URLS)
def test_safe_public_result_url_rejects_malformed_url(url):
    assert safe_public_result_url(url) == ""


@pytest.mark.parametrize("url", _MALFORMED_URLS)
def test_hosted_fetch_validator_rejects_malformed_url(url):
    assert validate_hosted_fetch_url(url) is not None


@pytest.mark.parametrize("value", [b"http://example.com", None, 123, ["http://example.com"]])
def test_public_validator_returns_error_for_non_string_input(value):
    # The signature says str, but these guards must never raise: a non-string
    # value is malformed input, not an exception. Mirrors the isinstance guard
    # in safe_public_result_url().
    error = validate_public_http_url(value, resolver=_must_not_resolve)

    assert error == "Error: URL could not be parsed"


@pytest.mark.parametrize("value", [b"http://example.com", None, 123, ["http://example.com"]])
def test_delegated_backend_validator_returns_error_for_non_string_input(value):
    error = validate_delegated_backend_url(value, resolver=_must_not_resolve)

    assert error == "Error: Backend URL could not be parsed"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # A plain userinfo must still pass through to address classification.
        ("https://user:pass@[2606:4700:4700::1111]/", None),
        # ...and must not hide a private host.
        ("http://user@[::1]/", "Error: Refusing to fetch a private, loopback, or metadata address"),
    ],
)
def test_public_validator_keeps_legitimate_userinfo(url, expected):
    assert validate_public_http_url(url, resolver=_must_not_resolve) == expected


def test_delegated_backend_validator_keeps_legitimate_userinfo():
    assert validate_delegated_backend_url("https://user:pass@[2606:4700:4700::1111]/", resolver=_must_not_resolve) is None

    error = validate_delegated_backend_url("http://user@[::1]/", resolver=_must_not_resolve)

    assert error is not None
    assert "network_isolation_confirmed" in error


@pytest.mark.parametrize("url", ["http://[::1/api", "http://[@[::1]/"])
def test_public_validator_rejects_malformed_url_before_bypassing_private_checks(url):
    # Parsing must happen before the allow_private_addresses escape hatch: a
    # malformed URL is not a usable URL at all.
    assert validate_public_http_url(url, allow_private_addresses=True) == "Error: URL could not be parsed"


@pytest.mark.parametrize("url", ["http://[::1/api", "http://[@[::1]/"])
def test_delegated_backend_validator_rejects_malformed_url_before_isolation_bypass(url):
    assert validate_delegated_backend_url(url, network_isolation_confirmed=True) == "Error: Backend URL could not be parsed"


def _must_not_resolve_blocked_host(_host):
    raise AssertionError("blocked hosts and IP literals must be rejected before DNS resolution")


_BLOCKED_HOSTNAME_AND_LITERAL_URLS = [
    "http://app.localhost/",
    "http://app.localhost./",
    "http://app\u3002localhost/",
    "http://metadata\u3002google\u3002internal/",
    "http://metadata\uff0egoogle\uff0einternal/",
    "http://127\u30020\u30020\u30021/",
    "http://169\uff0e254\uff0e169\uff0e254/",
    "http://0x7f000001/",
    "http://2130706433/",
    "http://0177.0.0.1/",
    "http://127.1/",
    "http://\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54/secret",  # fullwidth localhost
    "http://sub.\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54/secret",
    "http://\uff11\uff12\uff17.\uff10.\uff10.\uff11/secret",  # fullwidth 127.0.0.1
    "http://\uff11\uff16\uff19.\uff12\uff15\uff14.\uff11\uff16\uff19.\uff12\uff15\uff14/latest/meta-data/",
    "http://\uff4d\uff45\uff54\uff41\uff44\uff41\uff54\uff41.google.internal/computeMetadata/v1/",
    "http://local\xadhost/secret",  # UTS #46 soft hyphen
    "http://local\u200bhost/secret",  # UTS #46 zero-width space
    "http://local\u200chost/secret",  # invalid IDNA2008 ZWNJ context
    "http://\u2460\u2461\u2466.0.0.1/secret",  # circled digits -> 127.0.0.1
    "http://0\uff587f000001/secret",  # fullwidth hex prefix -> 127.0.0.1
    "http://\uff12\uff11\uff13\uff10\uff17\uff10\uff16\uff14\uff13\uff13/secret",  # fullwidth integer 127.0.0.1
]


@pytest.mark.parametrize("url", _BLOCKED_HOSTNAME_AND_LITERAL_URLS)
def test_public_validator_blocks_localhost_subdomains_idna_dots_and_noncanonical_ipv4_without_dns(url):
    error = validate_public_http_url(url, resolver=_must_not_resolve_blocked_host)

    assert error is not None
    assert error.startswith("Error: Refusing to fetch ")


@pytest.mark.parametrize("url", _BLOCKED_HOSTNAME_AND_LITERAL_URLS)
def test_delegated_backend_validator_blocks_localhost_subdomains_idna_dots_and_noncanonical_ipv4_without_dns(url):
    error = validate_delegated_backend_url(url, resolver=_must_not_resolve_blocked_host)

    assert error is not None
    assert "network_isolation_confirmed" in error


@pytest.mark.parametrize("url", _BLOCKED_HOSTNAME_AND_LITERAL_URLS)
def test_safe_public_result_url_blocks_idna_and_noncanonical_private_hosts(url):
    assert safe_public_result_url(url) == ""


@pytest.mark.parametrize("url", _BLOCKED_HOSTNAME_AND_LITERAL_URLS)
def test_hosted_fetch_validator_blocks_idna_and_noncanonical_private_hosts(url):
    assert validate_hosted_fetch_url(url) is not None


@pytest.mark.parametrize(
    "hostname",
    [
        "app.localhost",
        "app.localhost.",
        "app\u3002localhost",
        "metadata\u3002google\u3002internal",
        "127\u30020\u30020\u30021",
        "0x7f000001",
        "2130706433",
        "0177.0.0.1",
        "127.1",
        "%31%32%37.0.0.1",
        "%6c%6f%63%61%6c%68%6f%73%74",
        "\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54",
        "sub.\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54",
        "\uff11\uff12\uff17.\uff10.\uff10.\uff11",
        "local\xadhost",
        "local\u200chost",
        "\u2460\u2461\u2466.0.0.1",
        "0\uff587f000001",
        "fe80::1%eth0",
    ],
)
def test_resolve_public_addresses_blocks_localhost_subdomains_idna_dots_and_noncanonical_ipv4_without_dns(hostname):
    with pytest.raises(ValueError, match="Refusing to connect to "):
        resolve_public_addresses(hostname, resolver=_must_not_resolve_blocked_host)


@pytest.mark.parametrize(
    ("url", "expected_host"),
    [
        ("https://b\u00fccher.example/path", "xn--bcher-kva.example"),
        ("https://stra\u00dfe.de/", "xn--strae-oqa.de"),
        ("https://STRA\u00dfE.DE./", "xn--strae-oqa.de"),
        ("https://stra\u00dfe\u3002de/", "xn--strae-oqa.de"),
        ("https://\u03b2\u03cc\u03bb\u03bf\u03c2.com/", "xn--nxasmm1c.com"),
        ("https://\u4f8b\u5b50.\u6d4b\u8bd5/", "xn--fsqu00a.xn--0zwm56d"),
        ("https://docs.example/catalog?filter[tag][]=api#details[1]", "docs.example"),
    ],
)
def test_legitimate_idn_and_bracketed_query_urls_remain_allowed(url, expected_host):
    public = [ipaddress.ip_address("93.184.216.34")]
    looked_up = []

    def resolver(host):
        looked_up.append(host)
        return public

    assert safe_public_result_url(url) == url
    assert validate_public_http_url(url, resolver=resolver) is None
    assert looked_up == [expected_host]


@pytest.mark.parametrize(
    ("hostname", "expected_host"),
    [
        ("stra\u00dfe.de", "xn--strae-oqa.de"),
        ("STRA\u00dfE.DE.", "xn--strae-oqa.de"),
        ("b\u00fccher.example", "xn--bcher-kva.example"),
        ("\u03b2\u03cc\u03bb\u03bf\u03c2.com", "xn--nxasmm1c.com"),
    ],
)
def test_resolve_public_addresses_passes_idna2008_ascii_host_to_resolver(hostname, expected_host):
    public = [ipaddress.ip_address("93.184.216.34")]
    looked_up = []

    def resolver(host):
        looked_up.append(host)
        return public

    assert resolve_public_addresses(hostname, resolver=resolver) == public
    assert looked_up == [expected_host]


@pytest.mark.parametrize(
    "hostname",
    [
        "a..stra\u00dfe.de",
        ".stra\u00dfe.de",
        f"stra\u00dfe.{'a' * 64}.de",
        f"{'.'.join(['\u00e4'] * 40)}.com",
    ],
)
def test_invalid_idn_structure_fails_closed_without_dns(hostname):
    url = f"https://{hostname}/"

    assert safe_public_result_url(url) == ""
    error = validate_public_http_url(url, resolver=_must_not_resolve_blocked_host)
    assert error is not None
    assert error.startswith("Error: Refusing to fetch ")
    with pytest.raises(ValueError, match="Refusing to connect to "):
        resolve_public_addresses(hostname, resolver=_must_not_resolve_blocked_host)


@pytest.mark.parametrize("hostname", ["localhost.example", "notlocalhost.example"])
def test_resolve_public_addresses_allows_domains_merely_containing_localhost(hostname):
    public = [ipaddress.ip_address("93.184.216.34")]

    assert resolve_public_addresses(hostname, resolver=lambda _host: public) == public


@pytest.mark.parametrize(
    "address",
    [
        "2002:7f00:1::",  # 6to4 -> 127.0.0.1
        "2002:a9fe:a9fe::",  # 6to4 -> 169.254.169.254
        "2002:6464:64c8::",  # 6to4 -> 100.100.100.200
        "::169.254.169.254",  # deprecated IPv4-compatible -> 169.254.169.254
    ],
)
def test_embedded_ipv4_in_ipv6_is_blocked(address):
    assert is_blocked_address(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "hostname",
    [
        "134_744_072",
        "8.8.8_8",
        "0x08_08_08_08",
        "0x_08080808",
        "0_10.8.8.8",
        "+134744072",
        "8.+8.8.8",
        "0x",
        "8..8.8",
    ],
)
def test_malformed_numeric_hostnames_are_not_decoded_as_ipv4_literals(hostname):
    looked_up = []
    resolved = [ipaddress.ip_address("93.184.216.34")]

    def resolver(host):
        looked_up.append(host)
        return resolved

    assert resolve_public_addresses(hostname, resolver=resolver) == resolved
    assert looked_up == [hostname]
    with pytest.raises(ValueError, match="URL host could not be resolved"):
        resolve_public_addresses(hostname, resolver=lambda _host: [])


def test_fullwidth_numeric_hostname_normalizes_to_ipv4_literal_without_dns():
    # Both WHATWG URL parsing (Node new URL) and CPython socket.getaddrinfo
    # normalize fullwidth digits via UTS #46 / IDNA NFKC to 134744072 (8.8.8.8).
    assert resolve_public_addresses("\uff11\uff13\uff14\uff17\uff14\uff14\uff10\uff17\uff12", resolver=_must_not_resolve_blocked_host) == [ipaddress.ip_address("8.8.8.8")]
