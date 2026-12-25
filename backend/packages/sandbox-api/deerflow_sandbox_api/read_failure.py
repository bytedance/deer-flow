"""Marker for a ``read_file`` result that reports a failed read.

Remote providers report a missing or unreadable file as text. A plain string
cannot be told apart from file content that happens to start with the same
text, so a provider that reports failures this way wraps the result in
:class:`ReadFailureText` and declares ``Sandbox.marks_read_failures``.
``str_replace`` refuses a wrapped result, and a successful read stays a plain
string, so a file whose content starts with ``Error:`` is still editable.
An unmarked remote result is still refused by the provider-agnostic prefix
check, which keeps an out-of-tree provider safe until it adopts the marker.
"""


class ReadFailureText(str):
    """Text returned by ``read_file`` for a failed read, not file content."""
