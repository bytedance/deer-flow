"""Tests for reflection resolvers."""

import pytest

from deerflow.reflection.resolvers import resolve_variable


def test_resolve_variable_invalid_path_format():
    """Invalid variable path should fail with format guidance."""
    with pytest.raises(ImportError) as exc_info:
        resolve_variable("invalid.variable.path")

    assert "doesn't look like a variable path" in str(exc_info.value)


def test_resolve_variable_rejects_an_empty_variable_name():
    """A trailing colon is a malformed path, not a missing attribute.

    ``"json:"`` used to reach ``getattr(module, "")`` and report
    ``Module json does not define a  attribute/class`` -- a blank name in the
    middle of the sentence, which reads as a broken message rather than as the
    path mistake it is.
    """
    with pytest.raises(ImportError) as exc_info:
        resolve_variable("json:")

    message = str(exc_info.value)
    assert "doesn't look like a variable path" in message
