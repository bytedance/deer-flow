#!/usr/bin/env bash
# Shared, read-only mode detection for the Docker dev and production launchers.
# Callers own config-path resolution. Use only Bash, sed and awk: Docker-only
# hosts do not need Python or backend dependencies installed.
set -euo pipefail

config_file="${1:-}"
if [ -z "$config_file" ] || [ ! -f "$config_file" ]; then
    echo "local"
    exit 0
fi

# Keep the existing block-mapping lookup, not a general YAML parser. Recognize
# empty single-line scalars before discarding quote information: quoted "null"
# and "~" are nonempty strings. URL validation, aliases, multiline scalars and
# environment-variable expansion remain outside this lightweight detector.
#
# Strip a leading UTF-8 BOM and CRLF line endings before matching. Bash expands
# the bytes so this works with both GNU and BSD sed. Read the file first: a
# read failure must stop the launchers before Compose, never look like "local"
# or like an incomplete AIO config.
if ! config_text="$(sed $'1s/^\xef\xbb\xbf//;s/\r$//' "$config_file")"; then
    echo "sandbox-mode.sh: cannot read $config_file" >&2
    exit 2
fi

printf '%s\n' "$config_text" | awk '
    # Match a block-mapping key at the start of a line, allowing the key to be
    # plain, double-quoted or single-quoted (YAML treats all three the same).
    # Leaves the value text after the colon in KEY_REST.
    function take_key(line, name,    text, quote, length_name) {
        text = line
        sub(/^[[:space:]]+/, "", text)
        quote = substr(text, 1, 1)
        length_name = length(name)
        if (quote == "\"" || quote == "\047") {
            text = substr(text, 2)
            if (substr(text, 1, length_name) != name) return 0
            text = substr(text, length_name + 1)
            if (substr(text, 1, 1) != quote) return 0
            text = substr(text, 2)
        } else {
            if (substr(text, 1, length_name) != name) return 0
            text = substr(text, length_name + 1)
        }
        sub(/^[[:space:]]*/, "", text)
        if (substr(text, 1, 1) != ":") return 0
        KEY_REST = substr(text, 2)
        sub(/^[[:space:]]+/, "", KEY_REST)
        return 1
    }
    function trim(value) {
        sub(/^[[:space:]]+/, "", value)
        sub(/[[:space:]]+$/, "", value)
        return value
    }
    function trim_quoted_use(value,    quote, inner, length_value) {
        length_value = length(value)
        quote = substr(value, 1, 1)
        if ((quote == "\"" || quote == "\047") && length_value >= 2 && substr(value, length_value, 1) == quote) {
            inner = substr(value, 2, length_value - 2)
            sub(/^[[:space:]]+/, "", inner)
            sub(/[[:space:]]+$/, "", inner)
            return quote inner quote
        }
        return value
    }
    function empty_scalar(value) {
        value = trim(value)
        return value == "" || value ~ /^#/ || value ~ /^(null|Null|NULL|~)([[:blank:]]+#.*)?$/ || value ~ /^(""|\047\047)([[:blank:]]+#.*)?$/
    }
    function is_document_marker(line) {
        return line ~ /^(---|\.\.\.)([[:space:]]|$)/ || line ~ /^%/
    }
    function matches_use(candidate) {
        return sandbox_use == candidate || sandbox_use == "\"" candidate "\"" || sandbox_use == "\047" candidate "\047"
    }
    {
        if ($0 ~ /^[[:space:]]*(#|$)/ || is_document_marker($0)) {
            next
        }
        indent = match($0, /[^[:space:]]/)
        if (!root_indent) root_indent = indent
    }
    # A provisioner_url whose value starts on the following, more-indented line
    # is nonempty. Blank/comment lines do not resolve it; a line at or above the
    # key indentation means the key itself had an empty value.
    pending_url {
        if (indent > url_key_indent) {
            url_nonempty = 1
            pending_url = 0
            next
        }
        pending_url = 0
    }
    indent == root_indent {
        in_sandbox = 0
        child_indent = 0
        pending_url = 0
        if (take_key($0, "sandbox")) {
            value = trim(KEY_REST)
            if (value == "" || value ~ /^#/) {
                in_sandbox = 1
            }
        }
        next
    }
    in_sandbox && !child_indent { child_indent = indent }
    in_sandbox && indent == child_indent && take_key($0, "use") {
        sandbox_use = KEY_REST
        # Keep the exact match below so truncated quoted values fall back to local.
        sub(/[[:blank:]]+#.*$/, "", sandbox_use)
        sub(/[[:space:]]+$/, "", sandbox_use)
        # Match the catalog, which trims surrounding whitespace inside quotes too.
        sandbox_use = trim_quoted_use(sandbox_use)
    }
    in_sandbox && indent == child_indent && take_key($0, "provisioner_url") {
        # A later duplicate key wins, as it does when the backend parses YAML.
        url_nonempty = 0
        pending_url = 0
        if (empty_scalar(KEY_REST)) {
            pending_url = 1
            url_key_indent = indent
        } else {
            url_nonempty = 1
        }
    }
    END {
        aio_id = "aio"
        aio_provider = "deerflow.community.aio_sandbox:AioSandboxProvider"
        aio_provider_module = "deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider"
        if (matches_use(aio_id) || matches_use(aio_provider) || matches_use(aio_provider_module)) {
            print url_nonempty ? "provisioner" : "aio"
        } else {
            print "local"
        }
    }
'
