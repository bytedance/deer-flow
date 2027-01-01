#!/usr/bin/env bash
# Print the sandbox container image configured in a DeerFlow config.yaml.
# Read-only and lightweight (Bash, sed and awk only), so Docker-only hosts can
# resolve it before the backend environment exists. Prints nothing and exits 0
# when the sandbox.image key is absent, empty, or written as null/~. Exits 2
# when a value is present but this lookup cannot resolve it (environment
# reference, YAML anchor/alias/block/flow form, malformed quote, option-like
# reference), so callers refuse to silently fall back to the public default
# image.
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
if ! config_text="$(sed $'1s/^\xef\xbb\xbf//;s/\r$//' "$config_file")"; then
    echo "sandbox-image.sh: cannot read $config_file" >&2
    exit 2
fi

printf '%s\n' "$config_text" | awk '
    function fail(message) {
        print "sandbox-image.sh: sandbox.image " message > "/dev/stderr"
        failed = 1
        exit 2
    }
    # Match a block-mapping key at the start of a line, allowing the key to be
    # plain, double-quoted or single-quoted. Leaves the value text after the
    # colon in KEY_REST.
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
        } else {
            if (quote == "|" || quote == ">") fail("uses a block scalar; write a literal image reference")
            if (quote == "&" || quote == "*") fail("uses a YAML anchor or alias; write a literal image reference")
            if (quote == "!" || quote == "{" || quote == "[") fail("uses an unsupported YAML form; write a literal image reference")
            # YAML starts a comment only at a # preceded by whitespace.
            sub(/[[:blank:]]+#.*$/, "", value)
            value = trim(value)
            if (value ~ /\$/) fail("references an environment variable; write a literal image reference")
        }
        # A reference that starts with "-" is read as a Docker CLI option by
        # `docker image inspect` / `docker pull`; reject it before either caller
        # can mistake a help/usage exit for a cached or pulled image.
        if (value ~ /^-/) fail("starts with \047-\047 and would be parsed as a command-line option; write a literal image reference")
        return value
    }
    function empty_scalar(value) {
        return value == "" || value == "null" || value == "Null" || value == "NULL" || value == "~"
    }
    function is_document_marker(line) {
        return line ~ /^(---|\.\.\.)([[:space:]]|$)/ || line ~ /^%/
    }
    {
        if ($0 ~ /^[[:space:]]*(#|$)/ || is_document_marker($0)) {
            next
        }
        indent = match($0, /[^[:space:]]/)
        if (!root_indent) root_indent = indent
    }
    # An image value on the following, more-indented line. Blank/comment lines
    # do not resolve it; a line at or above the key indentation means the key
    # itself had an empty value.
    pending_image {
        if (indent > image_key_indent) {
            raw = $0
            sub(/^[[:space:]]+/, "", raw)
            image = scalar(raw)
            pending_image = 0
            next
        }
        pending_image = 0
    }
    indent == root_indent {
        in_sandbox = 0
        child_indent = 0
        pending_image = 0
        if (take_key($0, "sandbox")) {
            value = trim(KEY_REST)
            if (value ~ /^[{\[]/) {
                fail("uses a flow-style sandbox mapping, which this lookup does not resolve")
            }
            if (value == "" || value ~ /^#/) {
                in_sandbox = 1
            }
        }
        next
    }
    in_sandbox && !child_indent { child_indent = indent }
    in_sandbox && indent == child_indent && take_key($0, "image") {
        # A later duplicate key wins, as it does when the backend parses YAML.
        seen_image = 1
        pending_image = 0
        image = ""
        raw = trim(KEY_REST)
        if (raw == "" || raw ~ /^#/) {
            pending_image = 1
            image_key_indent = indent
        } else {
            image = scalar(raw)
        }
    }
    END {
        if (!failed && seen_image && !empty_scalar(image)) print image
    }
'
