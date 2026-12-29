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

    if command -v python3 >/dev/null 2>&1; then
        py_bin="python3"
    elif command -v python >/dev/null 2>&1; then
        py_bin="python"
    fi
    if [ -n "$py_bin" ]; then
        if ! raw="$("$py_bin" -c '
import json, sys

def reject_constant(_):
    raise ValueError("invalid JSON constant")

with open(sys.argv[1], encoding="utf-8-sig") as f:
    d = json.load(f, parse_constant=reject_constant)
if not isinstance(d, dict):
    sys.exit(1)
s = d.get("scripts")
b = s.get("build") if isinstance(s, dict) else ""
if isinstance(b, str):
    b = b.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")
else:
    b = ""
print("B:" + b)
if isinstance(s, dict):
    for sn in s:
        if isinstance(sn, str) and "\n" not in sn and "\r" not in sn:
            print("S:" + sn)
for k in ("dependencies", "devDependencies"):
    sec = d.get(k)
    if isinstance(sec, dict):
        for p in sec:
            if isinstance(p, str) and "\n" not in p and "\r" not in p:
                print("D:" + p)
print("E")
' "$pkg_json" 2>/dev/null)"; then
            echo "Error: cannot parse $pkg_json (invalid JSON or $py_bin parser failure)." >&2
            return 1
        fi
    elif command -v awk >/dev/null 2>&1; then
        if ! raw="$(LC_ALL=C awk '
        BEGIN {
            for (k = 1; k < 256; k++) ord[sprintf("%c", k)] = k
        }
        function valid_utf8(s,    i, n, b1, b2, b3, b4) {
            n = length(s)
            i = 1
            while (i <= n) {
                b1 = ord[substr(s, i, 1)]
                if (b1 == "") return 0
                if (b1 < 128) {
                    i++
                } else if (b1 >= 194 && b1 <= 223) {
                    if (i + 1 > n) return 0
                    b2 = ord[substr(s, i + 1, 1)]
                    if (b2 < 128 || b2 > 191) return 0
                    i += 2
                } else if (b1 >= 224 && b1 <= 239) {
                    if (i + 2 > n) return 0
                    b2 = ord[substr(s, i + 1, 1)]
                    b3 = ord[substr(s, i + 2, 1)]
                    if (b3 < 128 || b3 > 191) return 0
                    if (b1 == 224) {
                        if (b2 < 160 || b2 > 191) return 0
                    } else if (b1 == 237) {
                        if (b2 < 128 || b2 > 159) return 0
                    } else if (b2 < 128 || b2 > 191) {
                        return 0
                    }
                    i += 3
                } else if (b1 >= 240 && b1 <= 244) {
                    if (i + 3 > n) return 0
                    b2 = ord[substr(s, i + 1, 1)]
                    b3 = ord[substr(s, i + 2, 1)]
                    b4 = ord[substr(s, i + 3, 1)]
                    if (b3 < 128 || b3 > 191 || b4 < 128 || b4 > 191) return 0
                    if (b1 == 240) {
                        if (b2 < 144 || b2 > 191) return 0
                    } else if (b1 == 244) {
                        if (b2 < 128 || b2 > 143) return 0
                    } else if (b2 < 128 || b2 > 191) {
                        return 0
                    }
                    i += 4
                } else {
                    return 0
                }
            }
            return 1
        }
        function esc_build(s,    i, n, c, out) {
            out = ""
            n = length(s)
            for (i = 1; i <= n; i++) {
                c = substr(s, i, 1)
                if (c == "\\") out = out "\\\\"
                else if (c == "\n") out = out "\\n"
                else if (c == "\r") out = out "\\r"
                else out = out c
            }
            return out
        }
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
            if (v <= 0) return ""
            if (v < 128) return sprintf("%c", v)
            if (v < 2048) return sprintf("%c%c", 192 + int(v / 64), 128 + (v % 64))
            if (v < 65536) return sprintf("%c%c%c", 224 + int(v / 4096), 128 + (int(v / 64) % 64), 128 + (v % 64))
            return sprintf("%c%c%c%c", 240 + int(v / 262144), 128 + (int(v / 4096) % 64), 128 + (int(v / 64) % 64), 128 + (v % 64))
        }
        function skip_ws(    c) {
            while (pos <= slen) {
                c = substr(src, pos, 1)
                if (c == " " || c == "\t" || c == "\r" || c == "\n") pos++
                else break
            }
        }
        function parse_string(    c, v, v2, cp, out) {
            if (substr(src, pos, 1) != "\"") return 0
            pos++
            out = ""
            while (pos <= slen) {
                c = substr(src, pos, 1)
                pos++
                if (c == "\"") {
                    str_val = out
                    return 1
                }
                if (c == "\\") {
                    if (pos > slen) return 0
                    c = substr(src, pos, 1)
                    pos++
                    if (c == "\"" || c == "\\" || c == "/") out = out c
                    else if (c == "b") out = out "\b"
                    else if (c == "f") out = out "\f"
                    else if (c == "n") out = out "\n"
                    else if (c == "r") out = out "\r"
                    else if (c == "t") out = out "\t"
                    else if (c == "u") {
                        v = hex4(substr(src, pos, 4))
                        if (v < 0) return 0
                        pos += 4
                        if (v >= 55296 && v <= 56319 && substr(src, pos, 2) == "\\u") {
                            v2 = hex4(substr(src, pos + 2, 4))
                            if (v2 >= 56320 && v2 <= 57343) {
                                pos += 6
                                cp = 65536 + (v - 55296) * 1024 + (v2 - 56320)
                                out = out uchr(cp)
                                continue
                            }
                        }
                        out = out uchr(v)
                    } else {
                        return 0
                    }
                } else {
                    if (!(c in ord) || ord[c] < 32) return 0
                    out = out c
                }
            }
            return 0
        }
        function parse_number(    c, start) {
            if (substr(src, pos, 1) == "-") pos++
            if (pos > slen) return 0
            c = substr(src, pos, 1)
            if (c == "0") {
                pos++
            } else if (c >= "1" && c <= "9") {
                pos++
                while (pos <= slen) {
                    c = substr(src, pos, 1)
                    if (c >= "0" && c <= "9") pos++
                    else break
                }
            } else {
                return 0
            }
            if (substr(src, pos, 1) == ".") {
                pos++
                start = pos
                while (pos <= slen) {
                    c = substr(src, pos, 1)
                    if (c >= "0" && c <= "9") pos++
                    else break
                }
                if (pos == start) return 0
            }
            c = substr(src, pos, 1)
            if (c == "e" || c == "E") {
                pos++
                c = substr(src, pos, 1)
                if (c == "+" || c == "-") pos++
                start = pos
                while (pos <= slen) {
                    c = substr(src, pos, 1)
                    if (c >= "0" && c <= "9") pos++
                    else break
                }
                if (pos == start) return 0
            }
            return 1
        }
        function parse_array(    c) {
            if (substr(src, pos, 1) != "[") return 0
            pos++
            skip_ws()
            if (substr(src, pos, 1) == "]") { pos++; return 1 }
            while (1) {
                if (!parse_value(0, "", "")) return 0
                skip_ws()
                c = substr(src, pos, 1)
                if (c == "]") { pos++; return 1 }
                if (c != ",") return 0
                pos++
                skip_ws()
            }
        }
        function parse_object(depth, section,    c, key, dk) {
            if (substr(src, pos, 1) != "{") return 0
            pos++
            skip_ws()
            if (substr(src, pos, 1) == "}") { pos++; return 1 }
            while (1) {
                if (!parse_string()) return 0
                key = str_val
                skip_ws()
                if (substr(src, pos, 1) != ":") return 0
                pos++
                skip_ws()
                if (depth == 1) {
                    if (key == "scripts") {
                        build = ""
                        for (dk in scripts_set) delete scripts_set[dk]
                    }
                    else if (key == "dependencies") { for (dk in dep_prod) delete dep_prod[dk] }
                    else if (key == "devDependencies") { for (dk in dep_dev) delete dep_dev[dk] }
                    if (!parse_value(2, key, "")) return 0
                } else if (depth == 2) {
                    if (section == "dependencies") {
                        if (index(key, "\n") == 0 && index(key, "\r") == 0) dep_prod[key] = 1
                    } else if (section == "devDependencies") {
                        if (index(key, "\n") == 0 && index(key, "\r") == 0) dep_dev[key] = 1
                    } else if (section == "scripts") {
                        if (index(key, "\n") == 0 && index(key, "\r") == 0) scripts_set[key] = 1
                        if (key == "build") build = ""
                    }
                    if (!parse_value(3, section, key)) return 0
                } else {
                    if (!parse_value(0, "", "")) return 0
                }
                skip_ws()
                c = substr(src, pos, 1)
                if (c == "}") { pos++; return 1 }
                if (c != ",") return 0
                pos++
                skip_ws()
            }
        }
        function parse_value(depth, section, key,    c) {
            skip_ws()
            if (pos > slen) return 0
            c = substr(src, pos, 1)
            if (c == "{") {
                if (depth == 2 && (section == "scripts" || section == "dependencies" || section == "devDependencies")) {
                    return parse_object(2, section)
                }
                return parse_object(0, "")
            }
            if (c == "[") return parse_array()
            if (c == "\"") {
                if (!parse_string()) return 0
                if (depth == 3 && section == "scripts" && key == "build") {
                    build = esc_build(str_val)
                }
                return 1
            }
            if (c == "-" || (c >= "0" && c <= "9")) return parse_number()
            if (substr(src, pos, 4) == "true") { pos += 4; return 1 }
            if (substr(src, pos, 5) == "false") { pos += 5; return 1 }
            if (substr(src, pos, 4) == "null") { pos += 4; return 1 }
            return 0
        }
        {
            src = (NR == 1 ? $0 : src "\n" $0)
        }
        END {
            if (NR == 0) exit 1
            if (!valid_utf8(src)) exit 1
            if (substr(src, 1, 3) == sprintf("%c%c%c", 239, 187, 191)) src = substr(src, 4)
            slen = length(src)
            pos = 1
            skip_ws()
            if (!parse_object(1, "")) exit 1
            skip_ws()
            if (pos <= slen) exit 1
            print "B:" build
            for (k in scripts_set) print "S:" k
            for (k in dep_prod) print "D:" k
            for (k in dep_dev) print "D:" k
            print "E"
        }
        ' "$pkg_json" 2>/dev/null)"; then
            echo "Error: cannot parse $pkg_json (invalid JSON or awk parser failure)." >&2
            return 1
        fi
    else
        echo "Error: cannot parse $pkg_json because python3 and awk are unavailable." >&2
        return 1
    fi
    if [[ "$raw" != B:* || "$raw" != *"${nl}E" ]]; then
        echo "Error: cannot parse $pkg_json (incomplete parser output)." >&2
        return 1
    fi
    local enc_build="${raw%%"$nl"*}"
    enc_build="${enc_build#B:}"
    build_script=""
    local bi=0 blen=${#enc_build} bch="" bnch=""
    while [ "$bi" -lt "$blen" ]; do
        bch="${enc_build:bi:1}"
        if [ "$bch" = '\' ] && [ $((bi + 1)) -lt "$blen" ]; then
            bnch="${enc_build:bi+1:1}"
            case "$bnch" in
                '\') build_script="${build_script}\\"; bi=$((bi + 2)); continue ;;
                n) build_script="${build_script}${nl}"; bi=$((bi + 2)); continue ;;
                r) build_script="${build_script}"$'\r'; bi=$((bi + 2)); continue ;;
            esac
        fi
        build_script="${build_script}${bch}"
        bi=$((bi + 1))
    done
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

    # Helper to check if package.json defines a local npm script with this name.
    has_script() {
        case "$parsed" in
            *"${nl}S:${1}${nl}"*) return 0 ;;
        esac
        return 1
    }

    # Check a single parsed simple command (tokens passed as "$3" "$4" ...)
    # against an expected executable basename ($1) and optional subcommand ($2).
    _match_simple_cmd() {
        local want_cmd="$1" want_sub="$2"
        shift 2
        local -a words=("$@")
        local n=${#words[@]} idx=0 exe="" next=""

        while [ "$idx" -lt "$n" ]; do
            case "${words[idx]}" in
                "!"|"{"|if|then|elif|else|do|time)
                    idx=$((idx + 1))
                    ;;
                *)
                    break
                    ;;
            esac
        done

        while [ "$idx" -lt "$n" ]; do
            if [[ "${words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]; then
                idx=$((idx + 1))
                continue
            fi
            exe="${words[idx]##*/}"
            exe="${exe##*\\}"
            case "$exe" in
                env|cross-env|command|exec)
                    idx=$((idx + 1))
                    while [ "$idx" -lt "$n" ]; do
                        case "${words[idx]}" in
                            --) idx=$((idx + 1)); break ;;
                            -u|--unset|-C|--chdir|-P) idx=$((idx + 2)) ;;
                            -S|--split-string) return 1 ;;
                            -*) idx=$((idx + 1)) ;;
                            *)
                                if [[ "${words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]; then
                                    idx=$((idx + 1))
                                else
                                    break
                                fi
                                ;;
                        esac
                    done
                    ;;
                npx|bunx)
                    idx=$((idx + 1))
                    while [ "$idx" -lt "$n" ]; do
                        case "${words[idx]}" in
                            --) idx=$((idx + 1)); break ;;
                            -p|--package|--prefix|-C|--workspace|-w|--userconfig|--cache|--registry|--shell|--cwd|--config|--env-file|--preload|-r|--define|-d)
                                idx=$((idx + 2))
                                ;;
                            -c|--call) return 1 ;;
                            -*) idx=$((idx + 1)) ;;
                            *) break ;;
                        esac
                    done
                    ;;
                npm)
                    idx=$((idx + 1))
                    while [ "$idx" -lt "$n" ]; do
                        case "${words[idx]}" in
                            --) return 1 ;;
                            -w|--workspace|--prefix|-C|--userconfig|--cache|--registry|--loglevel|--location)
                                idx=$((idx + 2))
                                ;;
                            -*) idx=$((idx + 1)) ;;
                            *) break ;;
                        esac
                    done
                    if [ "$idx" -ge "$n" ] || [ "${words[idx]}" != "exec" ]; then
                        return 1
                    fi
                    idx=$((idx + 1))
                    while [ "$idx" -lt "$n" ]; do
                        case "${words[idx]}" in
                            --) idx=$((idx + 1)); break ;;
                            -p|--package|-w|--workspace|--prefix|-C|--userconfig|--cache|--registry|--shell|--loglevel)
                                idx=$((idx + 2))
                                ;;
                            -c|--call) return 1 ;;
                            -*) idx=$((idx + 1)) ;;
                            *) break ;;
                        esac
                    done
                    ;;
                pnpm)
                    idx=$((idx + 1))
                    while [ "$idx" -lt "$n" ]; do
                        case "${words[idx]}" in
                            --) return 1 ;;
                            -F|--filter|--filter-prod|-C|--dir|--config|--loglevel|--reporter|--store-dir|--virtual-store-dir|--modules-dir|--workspace-concurrency|--changed-files-ignore-pattern|--test-pattern)
                                idx=$((idx + 2))
                                ;;
                            -*) idx=$((idx + 1)) ;;
                            *) break ;;
                        esac
                    done
                    if [ "$idx" -ge "$n" ]; then
                        return 1
                    fi
                    case "${words[idx]}" in
                        exec)
                            idx=$((idx + 1))
                            while [ "$idx" -lt "$n" ]; do
                                case "${words[idx]}" in
                                    --) idx=$((idx + 1)); break ;;
                                    -F|--filter|--filter-prod|-C|--dir|--workspace-concurrency|--resume-from|--loglevel|--reporter)
                                        idx=$((idx + 2))
                                        ;;
                                    -*) idx=$((idx + 1)) ;;
                                    *) break ;;
                                esac
                            done
                            ;;
                        dlx)
                            idx=$((idx + 1))
                            while [ "$idx" -lt "$n" ]; do
                                case "${words[idx]}" in
                                    --) idx=$((idx + 1)); break ;;
                                    --package|--allow-build) idx=$((idx + 2)) ;;
                                    -*) idx=$((idx + 1)) ;;
                                    *) break ;;
                                esac
                            done
                            ;;
                        *)
                            if has_script "${words[idx]}"; then
                                return 1
                            fi
                            next="${words[idx]##*/}"
                            next="${next##*\\}"
                            case "$next" in
                                "$want_cmd"|env|cross-env) ;;
                                *) return 1 ;;
                            esac
                            ;;
                    esac
                    ;;
                yarn)
                    idx=$((idx + 1))
                    while [ "$idx" -lt "$n" ]; do
                        case "${words[idx]}" in
                            --) return 1 ;;
                            --cwd|--registry|--modules-folder|--cache-folder|--preferred-cache-folder|workspace)
                                idx=$((idx + 2))
                                ;;
                            -*) idx=$((idx + 1)) ;;
                            *) break ;;
                        esac
                    done
                    if [ "$idx" -ge "$n" ]; then
                        return 1
                    fi
                    case "${words[idx]}" in
                        exec)
                            idx=$((idx + 1))
                            while [ "$idx" -lt "$n" ]; do
                                case "${words[idx]}" in
                                    --) idx=$((idx + 1)); break ;;
                                    -*) idx=$((idx + 1)) ;;
                                    *) break ;;
                                esac
                            done
                            ;;
                        dlx)
                            idx=$((idx + 1))
                            while [ "$idx" -lt "$n" ]; do
                                case "${words[idx]}" in
                                    --) idx=$((idx + 1)); break ;;
                                    -p|--package) idx=$((idx + 2)) ;;
                                    -*) idx=$((idx + 1)) ;;
                                    *) break ;;
                                esac
                            done
                            ;;
                        run)
                            idx=$((idx + 1))
                            local yarn_bin_only=0
                            while [ "$idx" -lt "$n" ]; do
                                case "${words[idx]}" in
                                    --) idx=$((idx + 1)); break ;;
                                    -B|--binaries-only) yarn_bin_only=1; idx=$((idx + 1)) ;;
                                    -*) idx=$((idx + 1)) ;;
                                    *) break ;;
                                esac
                            done
                            if [ "$idx" -ge "$n" ]; then
                                return 1
                            fi
                            if [ "$yarn_bin_only" -eq 0 ] && has_script "${words[idx]}"; then
                                return 1
                            fi
                            ;;
                        *)
                            if has_script "${words[idx]}"; then
                                return 1
                            fi
                            next="${words[idx]##*/}"
                            next="${next##*\\}"
                            case "$next" in
                                "$want_cmd"|env|cross-env) ;;
                                *) return 1 ;;
                            esac
                            ;;
                    esac
                    ;;
                bun)
                    idx=$((idx + 1))
                    while [ "$idx" -lt "$n" ]; do
                        case "${words[idx]}" in
                            --) return 1 ;;
                            --cwd|-c|--config|--env-file|--preload|-r|--define|-d|--filter)
                                idx=$((idx + 2))
                                ;;
                            -*) idx=$((idx + 1)) ;;
                            *) break ;;
                        esac
                    done
                    if [ "$idx" -ge "$n" ]; then
                        return 1
                    fi
                    case "${words[idx]}" in
                        x)
                            idx=$((idx + 1))
                            while [ "$idx" -lt "$n" ]; do
                                case "${words[idx]}" in
                                    --) idx=$((idx + 1)); break ;;
                                    -p|--package) idx=$((idx + 2)) ;;
                                    -*) idx=$((idx + 1)) ;;
                                    *) break ;;
                                esac
                            done
                            ;;
                        run)
                            idx=$((idx + 1))
                            while [ "$idx" -lt "$n" ]; do
                                case "${words[idx]}" in
                                    --) idx=$((idx + 1)); break ;;
                                    --cwd|-c|--config|--env-file|--preload|-r|--define|-d|--filter|--elide-lines)
                                        idx=$((idx + 2))
                                        ;;
                                    -*) idx=$((idx + 1)) ;;
                                    *) break ;;
                                esac
                            done
                            if [ "$idx" -ge "$n" ] || has_script "${words[idx]}"; then
                                return 1
                            fi
                            ;;
                        *)
                            if has_script "${words[idx]}"; then
                                return 1
                            fi
                            next="${words[idx]##*/}"
                            next="${next##*\\}"
                            case "$next" in
                                "$want_cmd"|env|cross-env) ;;
                                *) return 1 ;;
                            esac
                            ;;
                    esac
                    ;;
                *)
                    break
                    ;;
            esac
        done

        if [ "$idx" -ge "$n" ]; then
            return 1
        fi
        exe="${words[idx]##*/}"
        exe="${exe##*\\}"
        if [ "$exe" != "$want_cmd" ]; then
            return 1
        fi
        if [ -z "$want_sub" ]; then
            return 0
        fi
        [ $((idx + 1)) -lt "$n" ] && [ "${words[idx + 1]}" = "$want_sub" ]
    }

    # Match an executable (with optional path prefix and subcommand) at a
    # command position in build_script, ignoring arguments to other commands.
    has_build_cmd() {
        local want_cmd="$1" want_sub="${2:-}"
        [ -z "$build_script" ] && return 1
        local len=${#build_script} i=0 ch="" nch="" quote="" tok="" in_tok=0
        local tok_quoted=0 skip_redir_target=0
        local -a cmd=()

        while [ "$i" -lt "$len" ]; do
            ch="${build_script:i:1}"
            if [ "$quote" = "'" ]; then
                if [ "$ch" = "'" ]; then
                    quote=""
                else
                    tok="${tok}${ch}"
                fi
            elif [ "$quote" = '"' ]; then
                if [ "$ch" = '"' ]; then
                    quote=""
                elif [ "$ch" = '\' ] && [ $((i + 1)) -lt "$len" ]; then
                    nch="${build_script:i+1:1}"
                    if [ "$nch" = "$nl" ]; then
                        i=$((i + 1))
                    elif [ "$nch" = '"' ] || [ "$nch" = '\' ] || [ "$nch" = '$' ] || [ "$nch" = '`' ]; then
                        tok="${tok}${nch}"
                        i=$((i + 1))
                    else
                        tok="${tok}${ch}"
                    fi
                else
                    tok="${tok}${ch}"
                fi
            else
                case "$ch" in
                    "'"|'"')
                        quote="$ch"
                        in_tok=1
                        tok_quoted=1
                        ;;
                    '\')
                        if [ $((i + 1)) -lt "$len" ]; then
                            nch="${build_script:i+1:1}"
                            i=$((i + 1))
                            if [ "$nch" != "$nl" ]; then
                                tok="${tok}${nch}"
                                in_tok=1
                                tok_quoted=1
                            fi
                        fi
                        ;;
                    "#")
                        if [ "$in_tok" -eq 0 ]; then
                            while [ $((i + 1)) -lt "$len" ] && [ "${build_script:i+1:1}" != "$nl" ]; do
                                i=$((i + 1))
                            done
                        else
                            tok="${tok}${ch}"
                            in_tok=1
                        fi
                        ;;
                    " "|$'\t'|$'\r')
                        if [ "$in_tok" -eq 1 ]; then
                            if [ "$skip_redir_target" -eq 1 ]; then
                                skip_redir_target=0
                            else
                                cmd+=("$tok")
                            fi
                            tok=""
                            in_tok=0
                            tok_quoted=0
                        fi
                        ;;
                    ">"|"<")
                        if [ "$in_tok" -eq 1 ]; then
                            if [ "$skip_redir_target" -eq 1 ]; then
                                skip_redir_target=0
                            elif [ "$tok_quoted" -eq 0 ] && [[ "$tok" =~ ^[0-9]+$ ]]; then
                                :
                            else
                                cmd+=("$tok")
                            fi
                            tok=""
                            in_tok=0
                            tok_quoted=0
                        fi
                        if [ $((i + 1)) -lt "$len" ]; then
                            nch="${build_script:i+1:1}"
                            if [ "$ch" = ">" ] && { [ "$nch" = ">" ] || [ "$nch" = "&" ] || [ "$nch" = "|" ]; }; then
                                i=$((i + 1))
                            elif [ "$ch" = "<" ] && [ "$nch" = "<" ]; then
                                i=$((i + 1))
                                if [ $((i + 1)) -lt "$len" ]; then
                                    nch="${build_script:i+1:1}"
                                    if [ "$nch" = "<" ] || [ "$nch" = "-" ]; then
                                        i=$((i + 1))
                                    fi
                                fi
                            elif [ "$ch" = "<" ] && { [ "$nch" = "&" ] || [ "$nch" = ">" ]; }; then
                                i=$((i + 1))
                            fi
                        fi
                        skip_redir_target=1
                        ;;
                    "&")
                        if [ $((i + 1)) -lt "$len" ] && [ "${build_script:i+1:1}" = ">" ]; then
                            if [ "$in_tok" -eq 1 ]; then
                                if [ "$skip_redir_target" -eq 1 ]; then
                                    skip_redir_target=0
                                else
                                    cmd+=("$tok")
                                fi
                                tok=""
                                in_tok=0
                                tok_quoted=0
                            fi
                            i=$((i + 1))
                            if [ $((i + 1)) -lt "$len" ] && [ "${build_script:i+1:1}" = ">" ]; then
                                i=$((i + 1))
                            fi
                            skip_redir_target=1
                        else
                            if [ "$in_tok" -eq 1 ]; then
                                if [ "$skip_redir_target" -eq 1 ]; then
                                    skip_redir_target=0
                                else
                                    cmd+=("$tok")
                                fi
                                tok=""
                                in_tok=0
                                tok_quoted=0
                            fi
                            skip_redir_target=0
                            if [ $((i + 1)) -lt "$len" ] && [ "${build_script:i+1:1}" = "&" ]; then
                                i=$((i + 1))
                            fi
                            if [ "${#cmd[@]}" -gt 0 ]; then
                                if _match_simple_cmd "$want_cmd" "$want_sub" "${cmd[@]}"; then
                                    return 0
                                fi
                                cmd=()
                            fi
                        fi
                        ;;
                    ";"|"|"|"("|")"|$'\n')
                        if [ "$in_tok" -eq 1 ]; then
                            if [ "$skip_redir_target" -eq 1 ]; then
                                skip_redir_target=0
                            else
                                cmd+=("$tok")
                            fi
                            tok=""
                            in_tok=0
                            tok_quoted=0
                        fi
                        skip_redir_target=0
                        if [ "$ch" = "|" ] && [ $((i + 1)) -lt "$len" ] && [ "${build_script:i+1:1}" = "|" ]; then
                            i=$((i + 1))
                        fi
                        if [ "${#cmd[@]}" -gt 0 ]; then
                            if _match_simple_cmd "$want_cmd" "$want_sub" "${cmd[@]}"; then
                                return 0
                            fi
                            cmd=()
                        fi
                        ;;
                    *)
                        tok="${tok}${ch}"
                        in_tok=1
                        ;;
                esac
            fi
            i=$((i + 1))
        done

        if [ "$in_tok" -eq 1 ]; then
            if [ "$skip_redir_target" -eq 0 ]; then
                cmd+=("$tok")
            fi
        fi
        if [ "${#cmd[@]}" -gt 0 ]; then
            _match_simple_cmd "$want_cmd" "$want_sub" "${cmd[@]}"
            return $?
        fi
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
        || has_build_cmd "react-router" "build"; then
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

    # Sanity v3
    if has_dep "sanity"; then echo "sanity-v3"; return; fi

    # Explicit build commands take precedence over Sanity/Storybook tooling hints
    if has_build_cmd "sanity" "build"; then echo "sanity"; return; fi
    if has_build_cmd "storybook" "build" || has_build_cmd "build-storybook"; then
        echo "storybook"
        return
    fi

    # Sanity / Storybook package hints when no explicit Vite build overrides them
    if ! has_build_cmd "vite" "build"; then
        if has_dep "@sanity/core" "@sanity/cli"; then
            echo "sanity"
            return
        fi
        if [ -z "$build_script" ] && has_dep \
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
