"""Environment-variable policy for sandbox command execution (issue #3861).

Skill scripts run as sandbox subprocesses. By default a subprocess inherits the
Gateway process's entire ``os.environ`` — which holds platform credentials
(``OPENAI_API_KEY``, tracing keys, community-provider keys, ...). That makes any
scoped request-secret injection pointless: a script could simply read those
inherited platform secrets. This module scrubs secret-looking variables from the
inherited environment before request-scoped secrets are layered on top.

The pattern set mirrors codex's ``*KEY*/*SECRET*/*TOKEN*`` default excludes and
hermes's fixed provider blocklist; unlike codex (which defaults the exclude
*off*), DeerFlow scrubs by default — security first.
"""

from __future__ import annotations

import fnmatch
import os
import re
from urllib.parse import unquote, urlsplit

# Case-insensitive wildcard patterns for secret-looking variable names. Matched
# against the upper-cased variable name. Benign system vars (PATH, HOME, SHELL,
# LANG, PWD, TMPDIR, VIRTUAL_ENV, PYTHONPATH, ...) contain none of these tokens
# and are therefore preserved.
_SECRET_NAME_PATTERNS: tuple[str, ...] = (
    "*KEY*",
    "*SECRET*",
    "*TOKEN*",
    # ``*PASS*`` subsumes the full ``PASSWORD``/``PASSWD`` spellings *and* the
    # ubiquitous abbreviated form (``DB_PASS``, ``SMTP_PASS``, ``MYSQL_PASS``, ...),
    # whose plaintext value is the password itself. It also covers ``PGPASSFILE``
    # (libpq's ``.pgpass`` locator).
    #
    # It deliberately also catches the ``*_ASKPASS`` credential helpers
    # (``GIT_ASKPASS``, ``SSH_ASKPASS``, ``SUDO_ASKPASS``). Those name a *program*
    # rather than a secret, but that program exists to hand the caller a
    # credential — inheriting the pointer is the same leak class this module
    # closes, so scrubbing them is intended, not incidental.
    #
    # Incidental names that merely contain ``PASS`` (``COMPASS_*``, ``BYPASS_*``)
    # are scrubbed too. That is the fail-safe direction for this module: a skill
    # that genuinely needs any scrubbed name declares it via required-secrets.
    # Benign ``PWD``/``OLDPWD`` carry no ``PASS`` substring and are unaffected.
    "*PASS*",
    "*CREDENTIAL*",
    "*DSN*",  # data source name — almost always a connection string with a password
)

# Connection-string / credential-bearing variable names that carry no
# KEY/SECRET/TOKEN/DSN substring but routinely embed a password (e.g.
# ``postgresql://user:pw@host/db``). A blanket ``*URL*`` block is intentionally
# avoided — it would strip benign service URLs a skill may legitimately read.
# A skill that genuinely needs one of these must declare it via required-secrets
# (the caller then supplies it through context.secrets, and injection wins).
#
# The same reasoning covers the credential sources those clients read directly.
# ``MYSQL_PWD`` and ``REDISCLI_AUTH`` are the documented no-flag credential
# sources for ``mysql`` and ``redis-cli``. ``REDIS_AUTH`` is *not* canonical for
# any standard Redis client — it is blocked defensively because client libraries
# and deployment charts commonly set it. ``PGSERVICEFILE`` is the Postgres analog:
# libpq reads the ``pg_service.conf`` it points at (which may carry a password
# field) with no flag; its sibling ``PGPASSFILE`` is already caught by ``*PASS*``.
# These need exact entries: ``PWD``/``AUTH``/``SERVICEFILE`` cannot be wildcarded,
# since ``*PWD*`` would strip ``PWD``/``OLDPWD`` and no shared token is unique to
# them. (``*PASS*`` already covers ``PGPASSWORD``, ``MYSQL_PASSWORD``, ``DB_PASS``,
# ``PGPASSFILE``, ...)
_BLOCKED_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "DATABASE_URL",
        "DATABASE_URI",
        "REDIS_URL",
        "MONGODB_URI",
        "MONGO_URL",
        "AMQP_URL",
        "RABBITMQ_URL",
        "POSTGRES_URL",
        "POSTGRESQL_URL",
        "MYSQL_URL",
        "CLICKHOUSE_URL",
        "CONNECTION_STRING",
        "CONN_STR",
        "GH_PAT",
        "GITHUB_PAT",
        "MYSQL_PWD",
        "REDISCLI_AUTH",
        "REDIS_AUTH",
        "PGSERVICEFILE",
        # ``SSH_AUTH_SOCK`` points at the host's ssh-agent socket. A sandbox
        # subprocess that inherits it can sign and authenticate with every key
        # the agent holds (git push, ssh logins) without ever reading a key
        # file — the same credential-*pointer* leak class as the ``*_ASKPASS``
        # helpers deliberately scrubbed by ``*PASS*`` above. No wildcard fits
        # (``*AUTH*`` would strip benign names and ``SOCK`` is not unique to
        # credentials), so it needs an exact entry.
        "SSH_AUTH_SOCK",
    }
)


def is_blocked_env_name(name: str) -> bool:
    """Return True if ``name`` looks like a credential that must not be inherited
    by a sandbox subprocess."""
    upper = name.upper()
    if upper in _BLOCKED_EXACT_NAMES:
        return True
    return any(fnmatch.fnmatchcase(upper, pattern) for pattern in _SECRET_NAME_PATTERNS)


# Where a URL's authority ends: the first ``/``, ``?`` or ``#`` after ``://``.
_AUTHORITY_END_RE = re.compile(r"[/?#]")

# A value that starts with a URL scheme. Any other value of a proxy variable is
# read as a scheme-less proxy, even when a URL appears later in it.
_SCHEME_PREFIX_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")

# urllib.request's notion of a proxy scheme: anything up to the first colon that
# is followed by a slash (``--index-url=http:`` counts).
_STDLIB_PROXY_SCHEME_RE = re.compile(r"[^/:]+:(?=/)")

# The separator after an HTTP or SOCKS scheme as clients repair it. uv, npm and
# the common HTTP clients accept ``http:/host``, ``http:///host``, ``http:\\host``,
# ``http:host`` and a separator broken by whitespace, and send them as
# ``http://host``. Folding these to ``://`` before the scans below lets a
# password behind a mangled separator be seen. Other schemes keep their text:
# ``mailto:dev@example.com`` and ``group:artifact:1.0@jar`` are not URLs that
# anything sends credentials to.
_MANGLED_SEPARATOR_RE = re.compile(r"(?i)(?<![A-Za-z0-9+.-])(https?|socks[45]?h?):[/\\\s]*")


def _fold_separators(value: str) -> str:
    """Rewrite every HTTP or SOCKS scheme separator in ``value`` as ``://``."""
    return _MANGLED_SEPARATOR_RE.sub(r"\1://", value)


def _carries_password(url: str) -> bool:
    """True when ``url`` parses with a password slot in its userinfo.

    An empty password counts: ``https://TOKEN:@host`` puts the credential in the
    username and marks the slot as used. So does a percent-encoded colon in the
    username (``https://user%3Asecret@host``): ``urlsplit`` reports no password,
    but clients unquote the userinfo and send ``user:secret``. Unparsable input
    fails safe.
    """
    try:
        parts = urlsplit(url)
        return parts.password is not None or ":" in unquote(parts.username or "")
    except ValueError:
        return True


def _authorities(value: str):
    """Yield ``http://<authority>`` for every ``://`` in ``value``, in linear time."""
    start = value.find("://")
    while start != -1:
        end = _AUTHORITY_END_RE.search(value, start + 3)
        yield "http://" + value[start + 3 : end.start() if end else len(value)]
        start = value.find("://", start + 3)


def _stdlib_proxy_userinfo(value: str) -> str:
    """Return the userinfo ``urllib.request`` reads from a proxy value.

    Its proxy parser ends the authority at the first ``/`` *after* the first
    ``@``, not at the first ``/``, and reads a value with no scheme as all
    authority. So an ``@`` later in the value moves the userinfo boundary: in
    ``https://a.example/x u:pw@proxy:3128`` it takes ``a.example/x u`` as the
    user and ``pw`` as the password, and sends both to ``proxy:3128``.
    """
    scheme = _STDLIB_PROXY_SCHEME_RE.match(value)
    rest = value[scheme.end() :] if scheme else value
    if scheme and not rest.startswith("//"):
        return ""  # rejected as a proxy
    at = rest.find("@")
    if at == -1:
        return ""
    end = rest.find("/", at) if scheme else -1
    return (rest[:end] if end != -1 else rest).rpartition("@")[0]


def is_blocked_env_value(value: str, *, name: str = "") -> bool:
    """Return True if ``value`` embeds a URL that carries a password in its userinfo.

    Name patterns cannot see credentials that live in the *value* of an
    innocuously named variable. Package-index and proxy URLs are the common case:
    ``pip`` reads ``PIP_INDEX_URL`` / ``PIP_EXTRA_INDEX_URL``, ``uv`` reads
    ``UV_INDEX`` / ``UV_INDEX_URL``, and most HTTP clients read ``HTTPS_PROXY`` /
    ``ALL_PROXY`` straight from the environment, so ``https://user:pw@host`` in any
    of them hands the password to every skill subprocess. This is the same
    client-reads-it-with-no-flag leak class as ``MYSQL_PWD`` and ``SSH_AUTH_SOCK``
    above, and the value-side twin of the ``DATABASE_URL``-style exact names.

    Every ``://`` is parsed from where it occurs, so a URL is found anywhere in
    the value: ``PIP_EXTRA_INDEX_URL``'s whitespace-separated list, uv's
    ``name=https://...`` index form and, as fail-safe coverage of forms pip itself
    rejects, a quoted value or an ``--index-url=https://...`` option. The authority
    runs to the first ``/``, ``?`` or ``#``, as HTTP clients read it, so a
    password containing a space is still seen. The cost of that is a value whose
    text happens to read as ``host:x y@z`` across a space is scrubbed too: this
    module's fail-safe direction, and a skill that needs such a variable declares
    it via ``required-secrets``.

    Any password slot triggers the block, empty or not. A bare username
    (``ssh://git@host``, ``https://user@host``) is left alone: it is common in
    benign config, and treating it as a secret would strip working setups.

    A proxy variable (a name ending in ``_PROXY``, any case, except ``NO_PROXY``,
    which lists hosts) is also read with no scheme at all: common clients treat
    ``user:pw@proxy:3128`` as an HTTP proxy. Only there is a value that does not
    *start* with a scheme parsed as ``http://``, even when a URL appears later in
    it (``user:pw@proxy:3128?u=https://x``). A proxy value is also read the way
    ``urllib.request`` reads it (see :func:`_stdlib_proxy_userinfo`), which
    finds a password after a later ``@`` that the ``http://`` reading does not;
    a proxy value with ``@`` in its path is scrubbed by that reading as well,
    the fail-safe direction again. Elsewhere the same
    shape is a Windows path (``C:\\proj\\node_modules\\@types``), a ``mailto:``
    address, an image digest or a build coordinate, which nothing reads as a
    credential.
    """
    if "@" not in value:
        return False
    folded = _fold_separators(value)
    if any(_carries_password(url) for url in _authorities(folded)):
        return True
    upper = name.upper()
    if not upper.endswith("_PROXY") or upper == "NO_PROXY":
        return False
    # Read the proxy value both as written and folded. Folding turns
    # ``http:TOKEN@proxy`` into ``http://TOKEN@proxy``, a bare username, while
    # clients that do not repair the separator read the unfolded text with
    # ``TOKEN`` as the password. Each reading only ever adds a block.
    return any(_proxy_carries_password(v.strip()) for v in (value, folded))


def _proxy_carries_password(stripped: str) -> bool:
    """True when a proxy client reading ``stripped`` would find a password."""
    if not _SCHEME_PREFIX_RE.match(stripped) and _carries_password("http://" + stripped):
        return True
    return ":" in unquote(_stdlib_proxy_userinfo(stripped))


def build_sandbox_env(injected: dict[str, str] | None = None) -> dict[str, str]:
    """Build the environment dict for a sandbox subprocess.

    Inherits ``os.environ`` minus any secret-looking variables (by name, or by a
    URL password in the value), then layers the explicitly injected request-scoped
    secrets on top. An injected secret wins
    even if its name matches a blocked pattern, because injection is authorized
    upstream (the skill declared it and the value came from the request, not from
    the host environment).
    """
    env = {key: value for key, value in os.environ.items() if not is_blocked_env_name(key) and not is_blocked_env_value(value, name=key)}
    if injected:
        env.update(injected)
    return env
