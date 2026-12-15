"""Behavioral contract for the shared domain source-selection helpers."""

import pytest

from deerflow.community.search_filters import domain_list, matches_domain_scope, normalize_domain


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("EXAMPLE.com", "example.com"),
        ("example.com.", "example.com"),
        ("example.com。", "example.com"),
        ("bücher.de", "xn--bcher-kva.de"),
        ("bücher.de.", "xn--bcher-kva.de"),
        ("bücher.de。", "xn--bcher-kva.de"),
        ("bücher.de．", "xn--bcher-kva.de"),
        ("bücher.de｡", "xn--bcher-kva.de"),
        ("bücher。de。", "xn--bcher-kva.de"),
        ("xn--bcher-kva.de", "xn--bcher-kva.de"),
        ("straße.example", "xn--strae-oqa.example"),
        ("xn--strae-oqa.example", "xn--strae-oqa.example"),
        ("ΤΕΛΟΣ-2026.example", "xn---2026-09d6b6azbg.example"),
        ("xn---2026-09d6b6azbg.example", "xn---2026-09d6b6azbg.example"),
        ("ab--docs.example.com", "ab--docs.example.com"),
        ("ab--docs.xn--bcher-kva.de", "ab--docs.xn--bcher-kva.de"),
    ],
)
def test_normalize_domain_canonicalizes_dns_names(value: str, expected: str) -> None:
    assert normalize_domain(value) == expected


def test_domain_list_deduplicates_after_normalization() -> None:
    extra = {"include_domains": ["EXAMPLE.com", "example.com.", "bücher.de", "bücher.de.", "bücher.de。", "xn--bcher-kva.de"]}
    assert domain_list(extra, "include_domains") == ["example.com", "xn--bcher-kva.de"]
    assert domain_list({}, "include_domains") == []
    assert domain_list({"include_domains": []}, "include_domains") == []


@pytest.mark.parametrize("value", [None, 5, True, "example.com", {"domain": "example.com"}])
def test_domain_list_rejects_every_non_list_value(value: object) -> None:
    with pytest.raises(ValueError, match="include_domains"):
        domain_list({"include_domains": value}, "include_domains")


def test_domain_list_enforces_limit_before_deduplication() -> None:
    assert domain_list({"include_domains": ["example.com"] * 10}, "include_domains") == ["example.com"]
    with pytest.raises(ValueError, match="at most 10"):
        domain_list({"include_domains": ["example.com"] * 11}, "include_domains")


@pytest.mark.parametrize(
    "value",
    [
        "",
        " example.com",
        "https://example.com",
        "example.com/path",
        "example.com:443",
        "*.example.com",
        "user@example.com",
        "127.0.0.1",
        "127.0.0.1。",
        "0177.0.0.1",
        "0x7f.0.0.1",
        "localhost",
        ".",
        "。",
        "example.com..",
        "bücher.de..",
        "bücher.de。。",
        "bücher.de.。",
        "bücher.de。.",
        "xn--.com",
        "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 62,
    ],
)
def test_domain_list_rejects_invalid_domains(value: str) -> None:
    with pytest.raises(ValueError, match="include_domains"):
        domain_list({"include_domains": [value]}, "include_domains")


def test_domain_list_accepts_maximum_length_domain() -> None:
    domain = ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 61])
    assert normalize_domain(domain) == domain


def test_domain_validation_errors_do_not_echo_input_values() -> None:
    with pytest.raises(ValueError) as caught:
        domain_list({"include_domains": ["https://private.example/secret"]}, "include_domains")
    message = str(caught.value)
    assert "include_domains" in message
    assert "private.example" not in message
    assert "secret" not in message


def test_scope_matches_exact_hosts_and_subdomains_with_exclude_precedence() -> None:
    include = ["example.com"]
    exclude = ["bad.example.com"]
    assert matches_domain_scope("https://example.com/a", include, exclude)
    assert matches_domain_scope("https://sub.example.com/a", include, exclude)
    assert not matches_domain_scope("https://bad.example.com", include, exclude)
    assert not matches_domain_scope("https://deep.bad.example.com", include, exclude)
    assert not matches_domain_scope("https://notexample.com", include, exclude)
    assert not matches_domain_scope("https://example.com.evil.com", include, exclude)


def test_scope_matches_idna_hosts() -> None:
    include = domain_list({"include_domains": ["bücher.de"]}, "include_domains")
    assert matches_domain_scope("https://bücher.de/a", include, [])
    assert matches_domain_scope("https://xn--bcher-kva.de/a", include, [])

    include_with_root_dot = domain_list({"include_domains": ["bücher.de。"]}, "include_domains")
    assert include_with_root_dot == ["xn--bcher-kva.de"]
    assert matches_domain_scope("https://bücher.de/a", include_with_root_dot, [])
    assert matches_domain_scope("https://xn--bcher-kva.de/a", include_with_root_dot, [])
    assert matches_domain_scope("https://bücher.de。/a", include_with_root_dot, [])

    include = domain_list({"include_domains": ["straße.example"]}, "include_domains")
    assert matches_domain_scope("https://straße.example/a", include, [])
    assert matches_domain_scope("https://xn--strae-oqa.example/a", include, [])
    assert matches_domain_scope("https://cafe.com", ["cafe.com"], [])


@pytest.mark.parametrize(
    ("configured", "result_url"),
    [
        ("ΤΕΛΟΣ-2026.example", "https://xn---2026-09d6b6azbg.example/a"),
        ("xn---2026-09d6b6azbg.example", "https://ΤΕΛΟΣ-2026.example/a"),
    ],
)
def test_scope_preserves_uts46_casing_for_config_and_result_hosts(configured: str, result_url: str) -> None:
    include = domain_list({"include_domains": [configured]}, "include_domains")
    assert matches_domain_scope(result_url, include, [])


@pytest.mark.parametrize(
    "value",
    [
        None,
        42,
        "not a URL",
        "file:///etc/passwd",
        "https://user:pass@example.com",
        "https://example.com\\@evil.com",
        "https://example.com/\n",
        "https://127.1",
        "https://0177.0.0.1",
        "https://0x7f.0.0.1",
        "https://2130706433",
    ],
)
def test_scope_rejects_malformed_or_non_public_literal_hosts(value: object) -> None:
    assert not matches_domain_scope(value, [], ["blocked.com"])


@pytest.mark.parametrize("value", ["https://example.com:0/", "https://example.com:/"])
def test_scope_preserves_existing_port_zero_and_empty_port_behavior(value: str) -> None:
    assert matches_domain_scope(value, ["example.com"], [])


@pytest.mark.parametrize("value", ["https://example.com:bad/", "https://example.com:65536/"])
def test_scope_rejects_unparseable_or_out_of_range_ports(value: str) -> None:
    assert not matches_domain_scope(value, ["example.com"], [])
