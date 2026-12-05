"""Tests for shared Gateway utility helpers."""

import pytest

from app.gateway.utils import constant_time_equals, sanitize_log_param


@pytest.mark.parametrize("control", [chr(value) for value in (*range(0x20), *range(0x7F, 0xA0))])
def test_sanitize_log_param_removes_c0_c1_and_delete_controls(control):
    assert sanitize_log_param(f"before{control}after") == "beforeafter"


def test_sanitize_log_param_preserves_printable_unicode():
    value = "Résumé 中文 👩\u200d💻 / report.txt"
    assert sanitize_log_param(value) == value


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("token", "token", True),
        ("token", "other", False),
        ("tok\xe9n", "tok\xe9n", True),
        ("token", "tok\xe9n", False),
        ("tok\xe9n", "token", False),
        ("tok\ud800n", "token", False),
        ("", "", True),
    ],
)
def test_constant_time_equals_never_raises_on_non_ascii(a, b, expected):
    assert constant_time_equals(a, b) is expected
