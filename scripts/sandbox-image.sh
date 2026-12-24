#!/usr/bin/env bash
# Print the sandbox container image configured in a DeerFlow config.yaml.
# Read-only and lightweight (Bash, sed and awk only), so Docker-only hosts can
# resolve it before the backend environment exists. Prints nothing and exits 0
# when the sandbox.image key is absent, empty, or written as null/~. Exits 2
# when a value is present but this lookup cannot resolve it (environment
# reference, YAML anchor/alias/block/flow form, malformed quote), so callers
# refuse to silently fall back to the public default image.
set -euo pipefail

config_file="${1:-}"
if [ -z "$config_file" ] || [ ! -f "$config_file" ]; then
    exit 0
fi

# Strip a leading UTF-8 BOM and CRLF line endings before matching. Bash expands
# the bytes so this works with both GNU and BSD sed.
# Keep the block-mapping lookup below, not a general YAML parser. Anything
# this helper cannot resolve faithfully fails instead of returning an empty
# value that callers would mistake for "unset".
sed $'1s/^\xef\xbb\xbf//;s/\r$//' "$config_file" 2>/dev/null | awk '
    function fail(message) {
        print "sandbox-image.sh: sandbox.image " message > "/dev/stderr"
        failed = 1
        exit 2
    }
    function trim(value) {
        sub(/^[[:space:]]+/, "", value)
        sub(/[[:space:]]+$/, "", value)
        return value
    }
    function scalar(value,    quote, end) {
        value = trim(value)
        if (value == "") return ""
        quote = substr(value, 1, 1)
        if (quote == "#") return ""
        if (quote == "\"" || quote == "\047") {
            end = index(substr(value, 2), quote)
            if (!end) fail("has an unterminated quote")
            value = substr(value, 2, end - 1)
            if (value ~ /\$/) fail("references an environment variable; write a literal image reference")
            return value
        }
        if (quote == "|" || quote == ">") fail("uses a block scalar; write a literal image reference")
        if (quote == "&" || quote == "*") fail("uses a YAML anchor or alias; write a literal image reference")
        if (quote == "!" || quote == "{" || quote == "[") fail("uses an unsupported YAML form; write a literal image reference")
        # YAML starts a comment only at a # preceded by whitespace.
        sub(/[[:blank:]]+#.*$/, "", value)
        value = trim(value)
        if (value ~ /\$/) fail("references an environment variable; write a literal image reference")
        return value
    }
    function empty_scalar(value) {
        return value == "" || value == "null" || value == "Null" || value == "NULL" || value == "~"
    }
    /^[[:space:]]*(#|$)/ || /^(---|\.\.\.)([[:space:]]|$)/ || /^%/ { next }
    {
        indent = match($0, /[^[:space:]]/)
        if (!root_indent) root_indent = indent
    }
    indent == root_indent {
        if ($0 ~ /^[[:space:]]*sandbox:[[:blank:]]*[{\[]/) {
            fail("uses a flow-style sandbox mapping, which this lookup does not resolve")
        }
        in_sandbox = $0 ~ /^[[:space:]]*sandbox:([[:blank:]]+#.*)?[[:space:]]*$/
        child_indent = 0
        next
    }
    in_sandbox && !child_indent { child_indent = indent }
    in_sandbox && indent == child_indent && !seen_image && /^[[:space:]]*image:[[:space:]]*/ {
        raw = $0
        sub(/^[[:space:]]*image:[[:space:]]*/, "", raw)
        image = scalar(raw)
        seen_image = 1
    }
    END {
        if (!failed && seen_image && !empty_scalar(image)) print image
    }
'
