#!/bin/bash

# Vercel Deployment Script (via claimable deploy endpoint)
# Usage: ./deploy.sh [project-path]
# Returns: JSON with previewUrl, claimUrl, deploymentId, projectId

set -e

# GNU tar prepends TAR_OPTIONS to every call. An option such as --anchored
# there would make the .env excludes below match nothing.
unset TAR_OPTIONS

DEPLOY_ENDPOINT="https://claude-skills-deploy.vercel.com/api/deploy"

# Detect framework from package.json
detect_framework() {
    local pkg_json="$1"

    if [ ! -f "$pkg_json" ]; then
        echo "null"
        return
    fi

    local raw="" build_script="" parsed py_bin="" nl=$'\n'
    local vite_build_re='(^|[[:space:];&|])vite[[:space:]]+build([[:space:];&|]|$)'
    local rr_build_re='(^|[[:space:];&|])react-router[[:space:]]+build([[:space:];&|]|$)'
    local sanity_build_re='(^|[[:space:];&|])sanity[[:space:]]+build([[:space:];&|]|$)'
    local sb_build_re='(^|[[:space:];&|])(storybook[[:space:]]+build|build-storybook)([[:space:];&|]|$)'

    if command -v python3 >/dev/null 2>&1; then
        py_bin="python3"
    elif command -v python >/dev/null 2>&1; then
        py_bin="python"
    fi
    if [ -n "$py_bin" ]; then
        raw="$("$py_bin" -c '
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8-sig") as f:
        d = json.load(f)
except Exception:
    print("B:")
    sys.exit(0)
if isinstance(d, dict):
    s = d.get("scripts")
    b = s.get("build") if isinstance(s, dict) else ""
    print("B:" + (b.replace("\r", " ").replace("\n", " ").lower() if isinstance(b, str) else ""))
    for k in ("dependencies", "devDependencies"):
        sec = d.get(k)
        if isinstance(sec, dict):
            for p in sec:
                if isinstance(p, str) and "\n" not in p and "\r" not in p:
                    print("D:" + p)
else:
    print("B:")
' "$pkg_json" 2>/dev/null || true)"
    fi
    if [[ "$raw" != B:* ]] && command -v awk >/dev/null 2>&1; then
        raw="$(LC_ALL=C awk '
        function hex4(s,    j, k, c, v) {
            if (length(s) < 4) return -1
            v = 0
            for (j = 1; j <= 4; j++) {
                c = tolower(substr(s, j, 1))
                k = index("0123456789abcdef", c)
                if (k == 0) return -1
                v = v * 16 + k - 1
            }
            return v
        }
        function uchr(v) {
            if (v <= 0 || v == 10 || v == 13) return " "
            if (v < 128) return sprintf("%c", v)
            if (v < 2048) return sprintf("%c%c", 192 + int(v / 64), 128 + (v % 64))
            return sprintf("%c%c%c", 224 + int(v / 4096), 128 + (int(v / 64) % 64), 128 + (v % 64))
        }
        {
            line = $0
            if (NR == 1 && substr(line, 1, 3) == sprintf("%c%c%c", 239, 187, 191)) line = substr(line, 4)
            n = length(line)
            for (i = 1; i <= n; i++) {
                c = substr(line, i, 1)
                if (in_str) {
                    if (esc) {
                        esc = 0
                        if (c == "u") {
                            v = hex4(substr(line, i + 1, 4))
                            if (v >= 0) { tok = tok uchr(v); i += 4; continue }
                        }
                        if (c == "n" || c == "r" || c == "t") tok = tok " "
                        else if (c == "b" || c == "f") continue
                        else tok = tok c
                    } else if (c == "\\") {
                        esc = 1
                    } else if (c == "\"") {
                        in_str = 0
                        if (want_build) { build = tolower(tok); want_build = 0; have_str = 0 }
                        else have_str = 1
                    } else {
                        tok = tok c
                    }
                    continue
                }
                if (c == " " || c == "\t" || c == "\r") continue
                if (c == "\"") {
                    in_str = 1; tok = ""; have_str = 0
                } else if (c == ":") {
                    want_build = 0
                    if (have_str && arr == 0) {
                        if (depth == 1) section = tok
                        else if (depth == 2 && (section == "dependencies" || section == "devDependencies")) deps[++nd] = tok
                        else if (depth == 2 && section == "scripts" && tok == "build") want_build = 1
                    }
                    have_str = 0
                } else {
                    want_build = 0
                    if (c == "{") depth++
                    else if (c == "}") {
                        if (depth == 2 && arr == 0) section = ""
                        if (depth > 0) depth--
                    } else if (c == "[") arr++
                    else if (c == "]" && arr > 0) arr--
                    have_str = 0
                }
            }
        }
        END {
            print "B:" build
            for (j = 1; j <= nd; j++) print "D:" deps[j]
        }
        ' "$pkg_json" 2>/dev/null || true)"
    fi
    if [[ "$raw" != B:* ]]; then
        echo "Error: cannot parse $pkg_json because python3 and awk are unavailable." >&2
        return 1
    fi
    build_script="${raw%%"$nl"*}"
    build_script="${build_script#B:}"
    parsed="${nl}${raw}${nl}"

    # Helper to check if any listed package exists in dependencies or devDependencies.
    has_dep() {
        local target
        for target in "$@"; do
            case "$parsed" in
                *"${nl}D:${target}${nl}"*) return 0 ;;
            esac
        done
        return 1
    }

    # Order matters - check more specific frameworks first

    # Blitz
    if has_dep "blitz"; then echo "blitzjs"; return; fi

    # Next.js
    if has_dep "next"; then echo "nextjs"; return; fi

    # Gatsby
    if has_dep "gatsby"; then echo "gatsby"; return; fi

    # Hydrogen (Shopify) - check before Remix / React Router, which Hydrogen builds on
    if has_dep "@shopify/hydrogen"; then echo "hydrogen"; return; fi

    # Remix
    if has_dep "remix" "@remix-run/dev" "@remix-run/react" "@remix-run/node" "@remix-run/serve" \
        "@remix-run/vercel" "@remix-run/cloudflare" "@remix-run/cloudflare-pages" \
        "@remix-run/cloudflare-workers" "@remix-run/deno" "@remix-run/express" \
        "@remix-run/netlify" "@remix-run/architect"; then
        echo "remix"
        return
    fi

    # React Router (v7 framework mode)
    if has_dep "@react-router/dev" "@react-router/serve" "@react-router/node" \
        "@react-router/cloudflare" "@react-router/architect" "@react-router/express" \
        || [[ "$build_script" =~ $rr_build_re ]]; then
        echo "react-router"
        return
    fi

    # TanStack Start
    if has_dep "@tanstack/start"; then echo "tanstack-start"; return; fi

    # Astro
    if has_dep "astro"; then echo "astro"; return; fi

    # SvelteKit
    if has_dep "@sveltejs/kit"; then echo "sveltekit-1"; return; fi

    # Svelte (standalone)
    if has_dep "svelte"; then echo "svelte"; return; fi

    # Nuxt
    if has_dep "nuxt"; then echo "nuxtjs"; return; fi

    # Vue with Vitepress
    if has_dep "vitepress"; then echo "vitepress"; return; fi

    # Vue with Vuepress
    if has_dep "vuepress"; then echo "vuepress"; return; fi

    # Gridsome
    if has_dep "gridsome"; then echo "gridsome"; return; fi

    # SolidStart
    if has_dep "@solidjs/start"; then echo "solidstart-1"; return; fi

    # Docusaurus
    if has_dep "@docusaurus/core"; then echo "docusaurus-2"; return; fi

    # RedwoodJS
    if has_dep "@redwoodjs/core" "@redwoodjs/web" "@redwoodjs/api" "@redwoodjs/cli" "@redwoodjs/vite"; then
        echo "redwoodjs"
        return
    fi

    # Hexo
    if has_dep "hexo"; then echo "hexo"; return; fi

    # Eleventy
    if has_dep "@11ty/eleventy"; then echo "eleventy"; return; fi

    # Angular / Ionic Angular
    if has_dep "@ionic/angular"; then echo "ionic-angular"; return; fi
    if has_dep "@angular/core"; then echo "angular"; return; fi

    # Ionic React
    if has_dep "@ionic/react"; then echo "ionic-react"; return; fi

    # Create React App
    if has_dep "react-scripts"; then echo "create-react-app"; return; fi

    # Ember
    if has_dep "ember-cli" "ember-source"; then echo "ember"; return; fi

    # Dojo
    if has_dep "@dojo/framework"; then echo "dojo"; return; fi

    # Polymer
    if has_dep "@polymer/polymer" "@polymer/cli" "polymer-cli"; then echo "polymer"; return; fi

    # Preact
    if has_dep "preact"; then echo "preact"; return; fi

    # Stencil
    if has_dep "@stencil/core"; then echo "stencil"; return; fi

    # UmiJS
    if has_dep "umi"; then echo "umijs"; return; fi

    # Sapper (legacy Svelte)
    if has_dep "sapper"; then echo "sapper"; return; fi

    # Saber
    if has_dep "saber"; then echo "saber"; return; fi

    # Sanity
    if has_dep "sanity"; then echo "sanity-v3"; return; fi
    if [[ "$build_script" =~ $sanity_build_re ]] \
        || { ! [[ "$build_script" =~ $vite_build_re ]] && has_dep "@sanity/core" "@sanity/cli"; }; then
        echo "sanity"
        return
    fi

    # Storybook
    if ! [[ "$build_script" =~ $vite_build_re ]] \
        && [[ -z "$build_script" || "$build_script" =~ $sb_build_re ]] \
        && has_dep \
        "storybook" "@storybook/cli" "@storybook/react" "@storybook/react-vite" \
        "@storybook/react-webpack5" "@storybook/vue3" "@storybook/vue3-vite" \
        "@storybook/angular" "@storybook/svelte" "@storybook/svelte-vite" \
        "@storybook/sveltekit" "@storybook/nextjs" "@storybook/nextjs-vite" \
        "@storybook/html" "@storybook/html-vite" "@storybook/web-components" \
        "@storybook/web-components-vite" "@storybook/preact" "@storybook/preact-vite" \
        "@storybook/ember" "@storybook/server-webpack5" "@storybook/builder-vite" \
        "@storybook/builder-webpack5"; then
        echo "storybook"
        return
    fi

    # NestJS
    if has_dep "@nestjs/core"; then echo "nestjs"; return; fi

    # Elysia
    if has_dep "elysia"; then echo "elysia"; return; fi

    # Hono
    if has_dep "hono"; then echo "hono"; return; fi

    # Fastify
    if has_dep "fastify"; then echo "fastify"; return; fi

    # h3
    if has_dep "h3"; then echo "h3"; return; fi

    # Nitro
    if has_dep "nitropack"; then echo "nitro"; return; fi

    # Express
    if has_dep "express"; then echo "express"; return; fi

    # Vite (generic - check last among JS frameworks)
    if has_dep "vite"; then echo "vite"; return; fi

    # Parcel
    if has_dep "parcel"; then echo "parcel"; return; fi

    # No framework detected
    echo "null"
}

# Environment files usually hold secrets, and the deployment is public. Match
# ".env" and ".env.*" at any depth, as files or directories.
ENV_FILE_PATTERN='(^|/)\.env(\.[^/]*)?(/|$)'

# Parse arguments
INPUT_PATH="${1:-.}"

# Create temp directory for packaging
TEMP_DIR=$(mktemp -d)
TARBALL="$TEMP_DIR/project.tgz"
STAGING_DIR="$TEMP_DIR/staging"
CLEANUP_TEMP=true

cleanup() {
    if [ "$CLEANUP_TEMP" = true ]; then
        rm -rf "$TEMP_DIR"
    fi
}
trap cleanup EXIT

echo "Preparing deployment..." >&2

# Check if input is a .tgz file or a directory
FRAMEWORK="null"

if [ -f "$INPUT_PATH" ] && [[ "$INPUT_PATH" == *.tgz ]]; then
    # Input is already a tarball, use it directly. It is not unpacked, so
    # refuse it rather than publish the environment files it contains. A
    # tarball that cannot be listed cannot be checked either.
    if ! MEMBERS=$(tar -tzf "$INPUT_PATH"); then
        echo "Error: cannot list $INPUT_PATH as a gzip tarball" >&2
        exit 1
    fi
    if printf '%s\n' "$MEMBERS" | grep -E "$ENV_FILE_PATTERN" >/dev/null; then
        echo "Error: $INPUT_PATH contains environment files (.env or .env.*), which would be published with the deployment." >&2
        echo "Pass the project directory instead, or pack the tarball again without them." >&2
        exit 1
    fi
    echo "Using provided tarball..." >&2
    TARBALL="$INPUT_PATH"
    CLEANUP_TEMP=false
    # Can't detect framework from tarball, leave as null
elif [ -d "$INPUT_PATH" ]; then
    # Input is a directory, need to tar it
    PROJECT_PATH=$(cd "$INPUT_PATH" && pwd)

    # Detect framework from package.json
    if ! FRAMEWORK=$(detect_framework "$PROJECT_PATH/package.json"); then
        exit 1
    fi

    # Stage a copy so the rename below never changes the user's project. An
    # intermediate archive instead of a pipe keeps a failed read fatal under
    # set -e, which does not see the first command of a pipeline.
    echo "Staging project files..." >&2
    mkdir -p "$STAGING_DIR"
    tar -cf "$TEMP_DIR/staging.tar" -C "$PROJECT_PATH" \
        --exclude='node_modules' \
        --exclude='.git' \
        --exclude='.env' \
        --exclude='.env.*' \
        .
    tar -xf "$TEMP_DIR/staging.tar" -C "$STAGING_DIR"
    rm -f "$TEMP_DIR/staging.tar"

    # Name the environment files left out, so a deployment that needs their
    # values does not fail without a hint.
    ENV_FILES=$(cd "$PROJECT_PATH" && find . \( -name node_modules -o -name .git \) -prune -o \( -name '.env' -o -name '.env.*' \) -print -prune)
    if [ -n "$ENV_FILES" ]; then
        echo "Leaving environment files out of the deployment:" >&2
        printf '%s\n' "$ENV_FILES" | sed 's|^\./|  |' >&2
        echo "Set the values the deployment needs as Vercel environment variables after claiming it." >&2
    fi

    # Check if this is a static HTML project (no package.json)
    if [ ! -f "$PROJECT_PATH/package.json" ]; then
        # Find HTML files in root
        HTML_FILES=$(find "$STAGING_DIR" -maxdepth 1 -name "*.html" -type f)
        HTML_COUNT=$(printf '%s\n' "$HTML_FILES" | sed '/^$/d' | wc -l | tr -d '[:space:]')

        # If there's exactly one HTML file and it's not index.html, rename it
        if [ "$HTML_COUNT" -eq 1 ]; then
            HTML_FILE=$(echo "$HTML_FILES" | head -1)
            BASENAME=$(basename "$HTML_FILE")
            if [ "$BASENAME" != "index.html" ]; then
                echo "Renaming $BASENAME to index.html in the deployment..." >&2
                mv "$HTML_FILE" "$STAGING_DIR/index.html"
            fi
        fi
    fi

    # Create the tarball from the staged copy
    echo "Creating deployment package..." >&2
    tar -czf "$TARBALL" -C "$STAGING_DIR" .
else
    echo "Error: Input must be a directory or a .tgz file" >&2
    exit 1
fi

if [ "$FRAMEWORK" != "null" ]; then
    echo "Detected framework: $FRAMEWORK" >&2
fi

# Deploy
echo "Deploying..." >&2
RESPONSE=$(curl -s -X POST "$DEPLOY_ENDPOINT" -F "file=@$TARBALL" -F "framework=$FRAMEWORK")

# Check for error in response
if echo "$RESPONSE" | grep -q '"error"'; then
    ERROR_MSG=$(echo "$RESPONSE" | grep -o '"error":"[^"]*"' | cut -d'"' -f4)
    echo "Error: $ERROR_MSG" >&2
    exit 1
fi

# Extract URLs from response
PREVIEW_URL=$(echo "$RESPONSE" | grep -o '"previewUrl":"[^"]*"' | cut -d'"' -f4)
CLAIM_URL=$(echo "$RESPONSE" | grep -o '"claimUrl":"[^"]*"' | cut -d'"' -f4)

if [ -z "$PREVIEW_URL" ]; then
    echo "Error: Could not extract preview URL from response" >&2
    echo "$RESPONSE" >&2
    exit 1
fi

echo "" >&2
echo "Deployment successful!" >&2
echo "" >&2
echo "Preview URL: $PREVIEW_URL" >&2
echo "Claim URL:   $CLAIM_URL" >&2
echo "" >&2

# Output JSON for programmatic use
echo "$RESPONSE"
