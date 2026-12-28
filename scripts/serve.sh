#!/usr/bin/env bash
#
# serve.sh — Unified DeerFlow service launcher
#
# Usage:
#   ./scripts/serve.sh [--dev|--prod] [--daemon] [--stop|--restart]
#
# Modes:
#   --dev       Development mode with hot-reload (default)
#   --prod      Production mode, pre-built frontend, no hot-reload
#   --daemon    Run all services in background (nohup), exit after startup
#
# Actions:
#   --skip-install        Skip dependency installation (faster restart)
#   --skip-frontend-build With --prod, reuse the existing .next build via `next start`
#                         instead of `next build` (opt-in; fails if no build exists)
#   --stop                Stop all running services and exit
#   --restart             Stop all services, then start with the given mode flags
#
# Examples:
#   ./scripts/serve.sh --dev                 # Gateway dev, hot reload
#   ./scripts/serve.sh --prod                # Gateway prod
#   ./scripts/serve.sh --dev --daemon        # Gateway dev, background
#   ./scripts/serve.sh --stop                # Stop all services
#   ./scripts/serve.sh --restart --dev       # Restart dev services
#
# Must be run from the repo root directory.

set -e

REPO_ROOT="$(builtin cd "$(dirname "${BASH_SOURCE[0]}")/.." >/dev/null 2>&1 && pwd -P)"
cd "$REPO_ROOT"

_pick_python() {
    local candidate
    for candidate in python3 python py; do
        # Probe through `env` as well: the frontend is launched as
        # `env PORT=3000 "$DEERFLOW_PNPM_PYTHON" ...` (FRONTEND_CMD below), and on
        # Windows/Git Bash the Microsoft Store python aliases under WindowsApps
        # are skipped by Bash's own PATH lookup yet still resolved (and fail to
        # exec) inside /usr/bin/env. A bare "$candidate" probe passes while the
        # real launch dies with: env: 'python3': No such file or directory
        if command -v "$candidate" >/dev/null 2>&1 \
            && "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info.major >= 3 else 1)' >/dev/null 2>&1 \
            && env "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info.major >= 3 else 1)' >/dev/null 2>&1; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

# ── Load .env ────────────────────────────────────────────────────────────────

# .env is data, not a script: sourcing it turned `$$` into this shell's PID, ran
# backticks and `$(...)`, and ran the second word of an unquoted value with a
# space as a command. dotenv_exports.py parses it like python-dotenv, keeping the
# launcher's `$NAME` / `${NAME:-default}` / leading `~` expansion and its
# precedence over inherited variables, and prints shell-quoted exports.
if [ -f "$REPO_ROOT/.env" ]; then
    if ! DOTENV_PYTHON="$(_pick_python)"; then
        echo "✗ Python 3 is required to read .env." >&2
        exit 1
    fi
    DOTENV_EXPORTS="$("$DOTENV_PYTHON" "$REPO_ROOT/scripts/dotenv_exports.py" "$REPO_ROOT/.env")" || exit 1
    eval "$DOTENV_EXPORTS"
    unset DOTENV_PYTHON DOTENV_EXPORTS
fi

# ── Argument parsing ─────────────────────────────────────────────────────────

DEV_MODE=true
DAEMON_MODE=false
SKIP_INSTALL=false
SKIP_FRONTEND_BUILD=false
ACTION="start"   # start | stop | restart

for arg in "$@"; do
    case "$arg" in
        --dev)     DEV_MODE=true ;;
        --prod)    DEV_MODE=false ;;
        --daemon)  DAEMON_MODE=true ;;
        --skip-install) SKIP_INSTALL=true ;;
        --skip-frontend-build) SKIP_FRONTEND_BUILD=true ;;
        --stop)    ACTION="stop" ;;
        --restart) ACTION="restart" ;;
        *)
            echo "Unknown argument: $arg"
            echo "Usage: $0 [--dev|--prod] [--daemon] [--skip-install] [--skip-frontend-build] [--stop|--restart]"
            exit 1
            ;;
    esac
done

# ── Stop helper ──────────────────────────────────────────────────────────────

# Every deer-flow worktree (the main checkout + each linked worktree) hardcodes
# the same dev ports (8001/3000/2026), so a service started from ANY of them
# must be reclaimable from here — otherwise `make stop`/`make dev` in this
# worktree can neither kill nor take over a port held by a sibling worktree.
# DEERFLOW_ROOTS is that set of roots; processes living outside all of them
# (e.g. an unrelated project on port 3000) are still never touched.
# Sorted most-specific-first (longest path first): a linked worktree lives
# under the main checkout, so both roots are substrings of its files — checking
# the deeper root first attributes a reclaimed port to the right worktree.
DEERFLOW_ROOTS="$(
    {
        printf '%s\n' "$REPO_ROOT"
        git -C "$REPO_ROOT" worktree list --porcelain 2>/dev/null |
            awk '/^worktree /{sub(/^worktree /, ""); print}'  # whole line: paths are unquoted and may contain spaces
    } | awk 'NF && !seen[$0]++ {print length($0)"\t"$0}' | sort -rn | sed 's/^[0-9]*\t//'
)"

# True if PID has an open file/cwd under any deer-flow worktree root. The
# trailing slash keeps a sibling dir like ".../deer-flow-notes" from matching
# the ".../deer-flow" root.
_is_deerflow_pid() {
    local pid=$1 files root

    # Git for Windows has no lsof: discover ownership from the Windows process
    # table instead, where PID is the Windows PID (the same id netstat prints).
    if _is_windows_host; then
        _win_ensure_process_table || return 1
        _win_owner_root_of_pid "$pid"
        return
    fi

    # Daemon children inherit DEERFLOW_DAEMON_ROOT from run_service. Checking
    # it (Linux only — macOS has no /proc) identifies processes like
    # next-server that lsof misses, so the name/port reaps in stop_all can
    # claim them.
    if [ -r "/proc/$pid/environ" ] &&
        tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null | grep -Fxq "DEERFLOW_DAEMON_ROOT=$REPO_ROOT"; then
        return 0
    fi

    files=$(lsof -b -w -p "$pid" 2>/dev/null) || return 1
    while IFS= read -r root; do
        [ -n "$root" ] || continue
        case "$files" in
            *"$root"/*) return 0 ;;
        esac
    done <<< "$DEERFLOW_ROOTS"
    return 1
}

# ── Windows process helpers ──────────────────────────────────────────────────
# Git for Windows ships neither pgrep nor lsof. On MINGW/MSYS/CYGWIN shells the
# stop path therefore reads listeners from `netstat -ano`, command lines from
# PowerShell's Win32_Process table, and terminates with `taskkill`. PIDs in
# this section are Windows PIDs, as printed by netstat and Win32_Process.

_is_windows_host() {
    # Bash sets OSTYPE without spawning a process; Git Bash reports "cygwin".
    case "${OSTYPE:-}" in
        msys*|mingw*|cygwin*) return 0 ;;
    esac
    return 1
}

# Load "<pid>|<ppid>|<exe>|<cmdline>" rows once per stop run. Sets the state to
# "failed" when PowerShell is unavailable or returns nothing, so stop_all can
# report that stopping may be incomplete instead of claiming success.
_WIN_PROCESS_TABLE_STATE=""
_WIN_TABLE_ROWS=()
_win_ps_process_rows() {
    powershell.exe -NoProfile -NonInteractive -Command '[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); Get-CimInstance Win32_Process | ForEach-Object { "{0}|{1}|{2}|{3}" -f $_.ProcessId,$_.ParentProcessId,$_.ExecutablePath,$_.CommandLine }' 2>/dev/null
}

_win_ensure_process_table() {
    if [ "$_WIN_PROCESS_TABLE_STATE" = ok ]; then
        return 0
    fi
    if [ "$_WIN_PROCESS_TABLE_STATE" = failed ]; then
        return 1
    fi
    _WIN_TABLE_ROWS=()
    if ! command -v powershell.exe >/dev/null 2>&1; then
        _WIN_PROCESS_TABLE_STATE=failed
        return 1
    fi
    # Read through process substitution, not a here-string: Git Bash stalls on
    # here-strings much larger than a 64 KiB pipe buffer.
    if type mapfile >/dev/null 2>&1; then
        mapfile -t _WIN_TABLE_ROWS < <(_win_ps_process_rows)
    else
        local row
        while IFS= read -r row; do
            _WIN_TABLE_ROWS+=("$row")
        done < <(_win_ps_process_rows)
    fi
    if [ "${#_WIN_TABLE_ROWS[@]}" -eq 0 ]; then
        _WIN_PROCESS_TABLE_STATE=failed
        return 1
    fi
    _WIN_PROCESS_TABLE_STATE=ok
}

# Set _WIN_ROW_PPID / _WIN_ROW_EXE / _WIN_ROW_CMD from the loaded table.
_win_read_process_row() {
    local want="$1" row
    _WIN_ROW_PPID=""
    _WIN_ROW_EXE=""
    _WIN_ROW_CMD=""
    for row in "${_WIN_TABLE_ROWS[@]}"; do
        row="${row%$'\r'}"
        case "$row" in
            "$want|"*)
                IFS='|' read -r _WIN_ROW_PPID _WIN_ROW_EXE _WIN_ROW_CMD <<< "${row#*|}"
                return 0
                ;;
        esac
    done
    return 1
}

# Match a worktree root at a path boundary inside one slash-normalized string.
# A root such as /c/Users/me/deer-flow also appears as C:/Users/me/deer-flow
# when Git Bash hands the path to a native program.
_win_text_has_root() {
    local text="$1" root="$2" prefix=""
    [ -n "$text" ] || return 1
    case "$root" in
        /[a-zA-Z]/*) prefix="${root:1:1}:${root:2}" ;;
    esac
    case "$text" in
        *"$root/"*|*"$root "*|*"$root\""*|*"$root'"*|"$root") return 0 ;;
    esac
    if [ -n "$prefix" ]; then
        case "$text" in
            *"$prefix/"*|*"$prefix "*|*"$prefix\""*|*"$prefix'"*|"$prefix") return 0 ;;
        esac
    fi
    return 1
}

# Set _WIN_OWNER_ROOT to the worktree root that owns a Windows PID (most
# specific root first) and return 0, or clear it and return 1. The executable
# path or command line of the process, or of one of its ancestors, must name a
# root: serve.sh starts worktree-local entry points (venv uvicorn, next,
# pnpm.py, nginx with -p/-c under the checkout), while an unrelated project on
# the same port has no such path. The result is a global rather than stdout so
# callers avoid the command-substitution subshell that Git Bash makes costly.
_WIN_OWNER_ROOT=""
_win_owner_root_of_pid() {
    local want="$1" current="$1" depth=0 root owner=""
    local norm_exe norm_cmd
    local restore_nocasematch=0

    _WIN_OWNER_ROOT=""
    shopt -q nocasematch || restore_nocasematch=1
    shopt -s nocasematch
    while [ -n "$current" ] && [ "$current" != "0" ] && [ "$depth" -lt 16 ] && [ -z "$owner" ]; do
        if ! _win_read_process_row "$current"; then
            break
        fi
        norm_exe="${_WIN_ROW_EXE//\\//}"
        norm_cmd="${_WIN_ROW_CMD//\\//}"
        while IFS= read -r root; do
            [ -n "$root" ] || continue
            if _win_text_has_root "$norm_exe" "$root" || _win_text_has_root "$norm_cmd" "$root"; then
                owner="$root"
                break
            fi
        done <<< "$DEERFLOW_ROOTS"
        current="$_WIN_ROW_PPID"
        depth=$((depth + 1))
    done
    if [ "$restore_nocasematch" = 1 ]; then
        shopt -u nocasematch
    fi
    if [ -n "$owner" ]; then
        _WIN_OWNER_ROOT="$owner"
        return 0
    fi
    return 1
}

# True when two roots name the same directory. DEERFLOW_ROOTS holds both the
# Git Bash spelling (/c/Users/me/deer-flow, from REPO_ROOT) and the Windows
# spelling git prints for the same checkout (C:/Users/me/deer-flow).
_win_roots_equal() {
    local a="${1//\\//}" b="${2//\\//}" same=0 restore_nocasematch=0
    case "$a" in
        /[a-zA-Z]/*) a="${a:1:1}:${a:2}" ;;
    esac
    case "$b" in
        /[a-zA-Z]/*) b="${b:1:1}:${b:2}" ;;
    esac
    shopt -q nocasematch || restore_nocasematch=1
    shopt -s nocasematch
    # [[ == ]] honors nocasematch (the [ = ] builtin compares case-sensitively).
    if [[ "$a" == "$b" ]]; then
        same=1
    fi
    if [ "$restore_nocasematch" = 1 ]; then
        shopt -u nocasematch
    fi
    [ "$same" = 1 ]
}

# Fill _WIN_LISTENERS_8001 / _WIN_LISTENERS_3000 / _WIN_LISTENERS_2026 with the
# Windows PIDs listening on each port, from one netstat pass. A listener's
# foreign address is 0.0.0.0:0 or [::]:0 in every locale, so the localized
# State column is never matched.
_WIN_LISTENERS_8001=()
_WIN_LISTENERS_3000=()
_WIN_LISTENERS_2026=()
_WIN_LISTENERS_LOADED=0
_WIN_LISTENERS_FOR_PORT=()
_win_load_all_listeners() {
    if [ "$_WIN_LISTENERS_LOADED" = 1 ]; then
        return 0
    fi
    _WIN_LISTENERS_LOADED=1
    _WIN_LISTENERS_8001=()
    _WIN_LISTENERS_3000=()
    _WIN_LISTENERS_2026=()
    local row last
    local -a netstat_rows
    if type mapfile >/dev/null 2>&1; then
        mapfile -t netstat_rows < <(netstat -ano 2>/dev/null)
    else
        while IFS= read -r row; do
            netstat_rows+=("$row")
        done < <(netstat -ano 2>/dev/null)
    fi
    for row in "${netstat_rows[@]}"; do
        row="${row%$'\r'}"
        case "$row" in
            *" 0.0.0.0:0 "*|*" [::]:0 "*) ;;
            *) continue ;;
        esac
        set -f
        # shellcheck disable=SC2086
        set -- $row
        set +f
        [ "${1:-}" = "TCP" ] || [ "${1:-}" = "TCP6" ] || continue
        last=""
        for last in "$@"; do :; done
        case "$last" in
            ''|*[!0-9]*) continue ;;
        esac
        case "${2##*:}" in
            8001) _WIN_LISTENERS_8001+=("$last") ;;
            3000) _WIN_LISTENERS_3000+=("$last") ;;
            2026) _WIN_LISTENERS_2026+=("$last") ;;
        esac
    done
}

_win_load_port_listeners() {
    case "$1" in
        8001) _WIN_LISTENERS_FOR_PORT=("${_WIN_LISTENERS_8001[@]}") ;;
        3000) _WIN_LISTENERS_FOR_PORT=("${_WIN_LISTENERS_3000[@]}") ;;
        2026) _WIN_LISTENERS_FOR_PORT=("${_WIN_LISTENERS_2026[@]}") ;;
        *) _WIN_LISTENERS_FOR_PORT=() ;;
    esac
}

_win_taskkill() {
    local pid
    for pid in "$@"; do
        taskkill //PID "$pid" //T //F >/dev/null 2>&1 || true
    done
}

# Kill worktree-owned processes whose command line matches a pgrep-style
# pattern. Also matches the `.exe` spelling Windows adds to console-script
# launchers: `uvicorn app.gateway.app:app` runs as
# `uvicorn.exe app.gateway.app:app` here.
_win_kill_processes_matching() {
    local pattern="$1" row pid pids="" alt=""
    _win_ensure_process_table || return 1
    case "$pattern" in
        *" "*)
            alt="${pattern%% *}.exe ${pattern#* }"
            ;;
    esac
    for row in "${_WIN_TABLE_ROWS[@]}"; do
        row="${row%$'\r'}"
        case "$row" in
            *"$pattern"*) ;;
            *)
                if [ -z "$alt" ]; then
                    continue
                fi
                case "$row" in
                    *"$alt"*) ;;
                    *) continue ;;
                esac
                ;;
        esac
        pid="${row%%|*}"
        case "$pid" in
            ''|*[!0-9]*) continue ;;
        esac
        _win_owner_root_of_pid "$pid" || continue
        case " $pids " in
            *" $pid "*) ;;
            *) pids="$pids $pid" ;;
        esac
    done
    if [ -n "$pids" ]; then
        _win_taskkill $pids
    fi
    return 0
}

_win_nginx_pid_matches() {
    local pid="$1" base restore_nocasematch=0
    _win_ensure_process_table || return 1
    _win_read_process_row "$pid" || return 1
    base="${_WIN_ROW_EXE//\\//}"
    if [ -z "$base" ]; then
        base="${_WIN_ROW_CMD//\\//}"
        base="${base#\"}"
        base="${base%% *}"
    fi
    base="${base##*/}"
    shopt -q nocasematch || restore_nocasematch=1
    shopt -s nocasematch
    case "$base" in
        nginx|nginx.exe|nginx:*) ;;
        *)
            if [ "$restore_nocasematch" = 1 ]; then shopt -u nocasematch; fi
            return 1
            ;;
    esac
    if [ "$restore_nocasematch" = 1 ]; then shopt -u nocasematch; fi
    _win_owner_root_of_pid "$pid"
}

# Report ports about to be reclaimed from a *different* worktree, so stopping
# (or starting, which stops first) isn't silently killing someone else's run.
_report_reclaimed_ports() {
    local port pid files root owner
    if _is_windows_host; then
        _win_ensure_process_table || return 0
        _win_load_all_listeners
        for port in 8001 3000 2026; do
            _win_load_port_listeners "$port"
            for pid in "${_WIN_LISTENERS_FOR_PORT[@]}"; do
                _win_owner_root_of_pid "$pid" || continue
                if _win_roots_equal "$_WIN_OWNER_ROOT" "$REPO_ROOT"; then
                    continue
                fi
                echo "  ↻ Reclaiming port $port from another worktree: $_WIN_OWNER_ROOT"
                break
            done
        done
        return 0
    fi
    for port in 8001 3000 2026; do
        for pid in $(lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null); do
            _is_deerflow_pid "$pid" || continue
            files=$(lsof -b -w -p "$pid" 2>/dev/null)
            case "$files" in *"$REPO_ROOT"/*) continue ;; esac  # this worktree — normal
            owner=""
            while IFS= read -r root; do
                [ -n "$root" ] || continue
                case "$files" in *"$root"/*) owner="$root"; break ;; esac
            done <<< "$DEERFLOW_ROOTS"
            echo "  ↻ Reclaiming port $port from another worktree: ${owner:-?}"
            break
        done
    done
}

_kill_repo_processes() {
    local pattern=$1
    local pid
    local pids=""

    if _is_windows_host; then
        _win_kill_processes_matching "$pattern" || return 1
        return 0
    fi

    while IFS= read -r pid; do
        if [ -n "$pid" ] && _is_deerflow_pid "$pid"; then
            case " $pids " in
                *" $pid "*) ;;
                *) pids="$pids $pid" ;;
            esac
        fi
    done < <(pgrep -f "$pattern" 2>/dev/null || true)

    if [ -n "$pids" ]; then
        kill $pids 2>/dev/null || true
    fi
}

_kill_repo_port() {
    local port=$1
    local pid
    local pids=""

    if _is_windows_host; then
        _win_ensure_process_table || return 1
        _win_load_all_listeners
        _win_load_port_listeners "$port"
        for pid in "${_WIN_LISTENERS_FOR_PORT[@]}"; do
            if _win_owner_root_of_pid "$pid"; then
                case " $pids " in
                    *" $pid "*) ;;
                    *) pids="$pids $pid" ;;
                esac
            fi
        done
        if [ -n "$pids" ]; then
            _win_taskkill $pids
        fi
        return 0
    fi

    while IFS= read -r pid; do
        if [ -n "$pid" ] && _is_deerflow_pid "$pid"; then
            case " $pids " in
                *" $pid "*) ;;
                *) pids="$pids $pid" ;;
            esac
        fi
    done < <(lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null || true)

    if [ -n "$pids" ]; then
        kill -9 $pids 2>/dev/null || true
    fi
}

_is_port_listening() {
    local port=$1

    if command -v lsof >/dev/null 2>&1; then
        if lsof -nP -iTCP:"$port" -sTCP:LISTEN -t >/dev/null 2>&1; then
            return 0
        fi
    fi

    if command -v ss >/dev/null 2>&1; then
        if ss -ltn "( sport = :$port )" 2>/dev/null | tail -n +2 | grep -q .; then
            return 0
        fi
    fi

    if command -v netstat >/dev/null 2>&1; then
        if netstat -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "(^|[.:])${port}$"; then
            return 0
        fi
    fi

    return 1
}

_is_repo_nginx_pid() {
    local pid=$1
    local command
    local args

    if _is_windows_host; then
        _win_nginx_pid_matches "$pid"
        return
    fi

    command=$(ps -p "$pid" -o comm= 2>/dev/null) || return 1
    # nginx rewrites argv[0] for master/worker processes. On macOS,
    # `ps -o comm=` can report that rewritten form instead of the binary name.
    case "$command" in
        nginx|*/nginx|nginx:*) ;;
        *) return 1 ;;
    esac

    args=$(ps -p "$pid" -o args= 2>/dev/null) || return 1
    local root
    while IFS= read -r root; do
        [ -n "$root" ] || continue
        case "$args" in
            *"$root"/docker/nginx/nginx.local.conf*|*"$root"/*) return 0 ;;
        esac
    done <<< "$DEERFLOW_ROOTS"

    _is_deerflow_pid "$pid"
}

_kill_repo_nginx() {
    local pid
    local pids=""

    if [ -f "$REPO_ROOT/logs/nginx.pid" ]; then
        read -r pid < "$REPO_ROOT/logs/nginx.pid" || true
        if [ -n "$pid" ] && _is_repo_nginx_pid "$pid"; then
            pids="$pids $pid"
        fi
    fi

    while IFS= read -r pid; do
        if [ -n "$pid" ] && _is_repo_nginx_pid "$pid"; then
            case " $pids " in
                *" $pid "*) ;;
                *) pids="$pids $pid" ;;
            esac
        fi
    done < <(pgrep -f nginx 2>/dev/null || true)

    if [ -n "$pids" ]; then
        if _is_windows_host; then
            _win_taskkill $pids
        else
            kill -9 $pids 2>/dev/null || true
        fi
    fi
}

stop_all() {
    local stop_status=0

    echo "Stopping all services..."
    # On Windows, an unavailable process table means nothing below can find or
    # kill anything; remember it so the command does not report success.
    if _is_windows_host; then
        if _win_ensure_process_table; then
            _win_load_all_listeners
        else
            stop_status=1
        fi
    fi
    _report_reclaimed_ports
    _kill_repo_processes "uvicorn app.gateway.app:app" || stop_status=1
    _kill_repo_processes "next dev" || stop_status=1
    _kill_repo_processes "next start" || stop_status=1
    _kill_repo_processes "next-server" || stop_status=1
    # -s quit finds the master through the config's pid directive. A BIND_HOST
    # copy rendered by nginx-local-conf.sh keeps the same one, and the tracked
    # config also works for --stop, which skips rendering.
    nginx -c "$REPO_ROOT/docker/nginx/nginx.local.conf" -p "$REPO_ROOT" -s quit 2>/dev/null || true
    sleep 1
    _kill_repo_nginx
    # Force-kill any survivors still holding the service ports. 2026 is included
    # so a lingering nginx (or any deer-flow process) that _kill_repo_nginx did
    # not match by name still gets reclaimed — otherwise `make dev` fails its
    # nginx port preflight.
    _kill_repo_port 8001 || stop_status=1
    _kill_repo_port 3000 || stop_status=1
    _kill_repo_port 2026 || stop_status=1
    bash ./scripts/cleanup-containers.sh deer-flow-sandbox 2>/dev/null || true
    if [ "$stop_status" = 0 ]; then
        echo "✓ All services stopped"
    else
        echo "⚠ Could not read the Windows process table (Windows PowerShell required);" >&2
        echo "  services may still be running. Stop them with Task Manager or taskkill." >&2
    fi
    return "$stop_status"
}

# Validate the reusable frontend build before any stop_all runs, so start and
# restart never tear down a healthy stack only to fail here. --stop is exempt.
if [ "$ACTION" != "stop" ] && ! $DEV_MODE && $SKIP_FRONTEND_BUILD; then
    if [ ! -f "$REPO_ROOT/frontend/.next/BUILD_ID" ]; then
        echo "✗ --skip-frontend-build requires an existing frontend build."
        echo "  Run 'make start' once (full build), or: cd frontend && pnpm run build"
        exit 1
    fi
fi

# Resolve the nginx config before any stop_all too: an invalid BIND_HOST must
# not tear down a running stack. Gateway and frontend always bind loopback;
# nginx is the only entry point, as in the Docker stack.
if [ "$ACTION" != "stop" ]; then
    GATEWAY_STARTUP_TIMEOUT="${DEER_FLOW_GATEWAY_STARTUP_TIMEOUT-30}"
    if [[ ! "$GATEWAY_STARTUP_TIMEOUT" =~ ^[0-9]+$ ]] || ! [ "$GATEWAY_STARTUP_TIMEOUT" -gt 0 ] 2>/dev/null; then
        echo "✗ DEER_FLOW_GATEWAY_STARTUP_TIMEOUT must be a positive integer (seconds)." >&2
        exit 1
    fi
    NGINX_CONF="$(bash "$REPO_ROOT/scripts/nginx-local-conf.sh")" || exit 1
fi

# ── Action routing ───────────────────────────────────────────────────────────

if [ "$ACTION" = "stop" ]; then
    stop_all
    exit $?
fi

# The Gateway starts in backend/. Check an explicit selector there, and use
# that same directory for extras detection so a checkout file cannot shadow it.
CONFIG_LOOKUP_DIR="$REPO_ROOT"
if [ -n "$DEER_FLOW_CONFIG_PATH" ]; then
    CONFIG_LOOKUP_DIR="$REPO_ROOT/backend"
    if ! (cd "$CONFIG_LOOKUP_DIR" && [ -f "$DEER_FLOW_CONFIG_PATH" ]); then
        echo "✗ No DeerFlow config file found at DEER_FLOW_CONFIG_PATH=$DEER_FLOW_CONFIG_PATH (checked from $CONFIG_LOOKUP_DIR)."
        exit 1
    fi
elif [ ! -f "${DEER_FLOW_PROJECT_ROOT:-$REPO_ROOT}/config.yaml" ] && \
     [ ! -f backend/config.yaml ] && [ ! -f config.yaml ]; then
    echo "✗ No DeerFlow config file found."
    echo "  Run 'make setup' (recommended) or 'make config' to generate config.yaml."
    exit 1
fi

ALREADY_STOPPED=false
if [ "$ACTION" = "restart" ]; then
    stop_all
    sleep 1
    ALREADY_STOPPED=true
fi

# Mode label for banner
if $DEV_MODE; then
    MODE_LABEL="DEV (Gateway runtime, hot-reload enabled)"
else
    MODE_LABEL="PROD (Gateway runtime, optimized)"
fi

if $DAEMON_MODE; then
    MODE_LABEL="$MODE_LABEL [daemon]"
fi

# Resolve pnpm through the same runner used by make check/install. Exporting
# these values keeps paths with spaces intact when run_service invokes sh -c.
if ! DEERFLOW_PNPM_PYTHON="$(_pick_python)"; then
    echo "Python 3 is required to run pnpm."
    exit 1
fi
DEERFLOW_PNPM_RUNNER="$REPO_ROOT/scripts/pnpm.py"
export DEERFLOW_PNPM_PYTHON DEERFLOW_PNPM_RUNNER

# Frontend command
if $DEV_MODE; then
    FRONTEND_CMD='env PORT=3000 "$DEERFLOW_PNPM_PYTHON" "$DEERFLOW_PNPM_RUNNER" run dev --hostname 127.0.0.1'
    if $SKIP_FRONTEND_BUILD; then
        echo "  Note: --skip-frontend-build is ignored in dev mode (next dev does not build)."
    fi
elif $SKIP_FRONTEND_BUILD; then
    # The BUILD_ID preflight above already guarantees a reusable build exists.
    FRONTEND_CMD="env PORT=3000 BETTER_AUTH_SECRET=$($DEERFLOW_PNPM_PYTHON -c 'import secrets; print(secrets.token_hex(16))') \"\$DEERFLOW_PNPM_PYTHON\" \"\$DEERFLOW_PNPM_RUNNER\" run start --hostname 127.0.0.1"
else
    FRONTEND_CMD="env PORT=3000 BETTER_AUTH_SECRET=$($DEERFLOW_PNPM_PYTHON -c 'import secrets; print(secrets.token_hex(16))') \"\$DEERFLOW_PNPM_PYTHON\" \"\$DEERFLOW_PNPM_RUNNER\" run preview --hostname 127.0.0.1"
fi

# Runtime path defaults. Local `make dev` launches Gateway from `backend/`,
# so pin DeerFlow-owned state to the expected backend runtime directory and
# create it before uvicorn builds its reload exclude filter.
if [ -z "$DEER_FLOW_PROJECT_ROOT" ]; then
    export DEER_FLOW_PROJECT_ROOT="$REPO_ROOT"
fi

BACKEND_RUNTIME_HOME="$REPO_ROOT/backend/.deer-flow"
if [ -z "$DEER_FLOW_HOME" ]; then
    export DEER_FLOW_HOME="$BACKEND_RUNTIME_HOME"
fi

# `backend/sandbox` is excluded from uvicorn's reload watcher below. uvicorn only
# excludes an absolute path directly when it already exists as a directory;
# otherwise it globs the pattern, and Python 3.12's pathlib rejects absolute glob
# patterns with NotImplementedError, crashing `make dev` on a fresh checkout
# (#3459 / #3454). Creating it here keeps every absolute exclude on the is_dir path.
mkdir -p "$DEER_FLOW_HOME" "$BACKEND_RUNTIME_HOME" "$REPO_ROOT/backend/sandbox"
DEER_FLOW_HOME="$(cd "$DEER_FLOW_HOME" && pwd -P)"
BACKEND_RUNTIME_HOME="$(cd "$BACKEND_RUNTIME_HOME" && pwd -P)"
export DEER_FLOW_HOME

# Extra flags for uvicorn
if $DEV_MODE && ! $DAEMON_MODE; then
    GATEWAY_EXTRA_FLAGS="--reload --reload-include='*.yaml' --reload-include='.env' --reload-exclude='*.pyc' --reload-exclude='__pycache__' --reload-exclude='$REPO_ROOT/backend/sandbox' --reload-exclude='$DEER_FLOW_HOME' --reload-exclude='$BACKEND_RUNTIME_HOME'"
else
    GATEWAY_EXTRA_FLAGS=""
fi

# ── Stop existing services (skip if restart already did it) ──────────────────

if ! $ALREADY_STOPPED; then
    stop_all
    sleep 1
fi

CONFIG_UPGRADED=false
# A successful early upgrade lets extras detection use the upgraded config.
if $SKIP_INSTALL; then
    bash "$REPO_ROOT/scripts/config-upgrade.sh"
    CONFIG_UPGRADED=true
elif (cd "$REPO_ROOT/backend" && uv run --no-sync python -c "import deerflow" >/dev/null 2>&1) &&
    bash "$REPO_ROOT/scripts/config-upgrade.sh"; then
    CONFIG_UPGRADED=true
else
    echo "[serve.sh] Deferring config upgrade until after backend dependency sync"
fi

# ── Install dependencies ────────────────────────────────────────────────────

# Resolve uv extras (postgres, etc.) from UV_EXTRAS or config.yaml so that
# `uv sync` does not wipe out optional dependencies on every restart. See
# scripts/detect_uv_extras.py and Issue #2754 for context. The detector
# whitelists extra names against `^[A-Za-z][A-Za-z0-9_-]*$`, so the unquoted
# splat below only sees valid uv argument tokens.
#
# Stderr is intentionally NOT redirected so the user sees:
#   - whitelist warnings (e.g. "ignoring invalid UV_EXTRAS entry ';'");
#   - detector crashes (e.g. unexpected Python error).
# If the detector fails, startup continues without extras.
_detect_uv_extras() {
    local detect_python=""
    # Resolve the probed Python before changing directories so a relative PATH
    # entry still points to the executable we probed at the checkout root.
    if detect_python="$(_pick_python)" && detect_python="$(command -v "$detect_python")"; then
        case "$detect_python" in
            /*|[A-Za-z]:/*) ;;
            */*) detect_python="$REPO_ROOT/$detect_python" ;;
        esac
        (
            cd "$CONFIG_LOOKUP_DIR" && "$detect_python" "$REPO_ROOT/scripts/detect_uv_extras.py"
        ) || {
            echo "[serve.sh] detect_uv_extras.py failed (exit $?) — proceeding without extras" >&2
            echo ""
        }
    fi
}

UV_EXTRAS_FLAGS="$(_detect_uv_extras)"

if ! $SKIP_INSTALL; then
    echo "Syncing dependencies..."
    if [ -n "$UV_EXTRAS_FLAGS" ]; then
        echo "  • uv extras: $UV_EXTRAS_FLAGS"
    fi
    # `--all-packages` propagates extras into workspace members (deerflow-harness
    # in particular). Required for postgres extras — see PR #2584.
    # Intentionally unquoted to splat multiple `--extra X` pairs.
    (cd backend && uv sync --locked --quiet --all-packages $UV_EXTRAS_FLAGS) || { echo "✗ Backend dependency install failed"; exit 1; }
    (cd frontend && "$DEERFLOW_PNPM_PYTHON" "$DEERFLOW_PNPM_RUNNER" install --silent) || { echo "✗ Frontend dependency install failed"; exit 1; }
    echo "✓ Dependencies synced"
else
    echo "⏩ Skipping dependency install (--skip-install)"
fi

if ! $CONFIG_UPGRADED; then
    bash "$REPO_ROOT/scripts/config-upgrade.sh"
    if ! $SKIP_INSTALL; then
        POST_UPGRADE_UV_EXTRAS_FLAGS="$(_detect_uv_extras)"
        if [ "$POST_UPGRADE_UV_EXTRAS_FLAGS" != "$UV_EXTRAS_FLAGS" ]; then
            echo "Re-syncing backend dependencies for upgraded config extras..."
            if [ -n "$POST_UPGRADE_UV_EXTRAS_FLAGS" ]; then
                echo "  • uv extras: $POST_UPGRADE_UV_EXTRAS_FLAGS"
            fi
            (cd backend && uv sync --locked --quiet --all-packages $POST_UPGRADE_UV_EXTRAS_FLAGS) || { echo "✗ Backend dependency install failed"; exit 1; }
            echo "✓ Backend dependencies re-synced"
        fi
    fi
fi

# ── Banner ───────────────────────────────────────────────────────────────────

echo ""
echo "=========================================="
echo "  Starting DeerFlow"
echo "=========================================="
echo ""
echo "  Mode: $MODE_LABEL"
if ! $DEV_MODE && $SKIP_FRONTEND_BUILD; then
    echo "  (frontend: reusing existing build)"
fi
echo ""
echo "  Services:"
echo "    Gateway     → localhost:8001  (REST API + agent runtime)"
echo "    Frontend    → localhost:3000  (Next.js)"
echo "    Nginx       → localhost:2026  (reverse proxy)"
echo ""

# ── Cleanup handler ──────────────────────────────────────────────────────────

cleanup() {
    local status="${1:-0}"
    trap - INT TERM
    echo ""
    stop_all || true
    exit "$status"
}

trap 'cleanup 130' INT
trap 'cleanup 143' TERM

# ── Helper: start a service ──────────────────────────────────────────────────

# run_service NAME COMMAND PORT TIMEOUT
# In daemon mode, wraps with nohup. Waits for port to be ready.
run_service() {
    local name="$1" cmd="$2" port="$3" timeout="$4"

    if _is_port_listening "$port"; then
        echo "✗ $name cannot start because port $port is already in use."
        echo "  If it belongs to this worktree, run 'make stop'; otherwise free the port manually."
        cleanup 1
    fi

    echo "Starting $name..."
    if $DAEMON_MODE; then
        # Tag the daemon so every descendant (pnpm → next → next-server)
        # carries DEERFLOW_DAEMON_ROOT in its environment, letting
        # _is_deerflow_pid recognize it at stop time.
        nohup env DEERFLOW_DAEMON_ROOT="$REPO_ROOT" sh -c "$cmd" > /dev/null 2>&1 &
    else
        sh -c "$cmd" &
    fi

    bash ./scripts/wait-for-port.sh "$port" "$timeout" "$name" || {
        local logfile="logs/$(echo "$name" | tr '[:upper:]' '[:lower:]' | tr ' ' '-').log"
        echo "✗ $name failed to start."
        [ -f "$logfile" ] && tail -20 "$logfile"
        if [ "$name" = "Gateway" ]; then
            echo "  Check logs/gateway.log for startup errors. If Gateway is still initializing,"
            echo "  increase DEER_FLOW_GATEWAY_STARTUP_TIMEOUT (seconds; current: $GATEWAY_STARTUP_TIMEOUT)."
        fi
        cleanup 1
    }
    echo "✓ $name started on localhost:$port"
}

# ── Start services ───────────────────────────────────────────────────────────

mkdir -p logs
mkdir -p temp/client_body_temp temp/proxy_temp temp/fastcgi_temp temp/uwsgi_temp temp/scgi_temp

# 1. Gateway API
run_service "Gateway" \
    "cd backend && PYTHONPATH=. uv run --no-sync uvicorn app.gateway.app:app --host 127.0.0.1 --port 8001 $GATEWAY_EXTRA_FLAGS > ../logs/gateway.log 2>&1" \
    8001 "$GATEWAY_STARTUP_TIMEOUT"

# 2. Frontend
run_service "Frontend" \
    "cd frontend && $FRONTEND_CMD > ../logs/frontend.log 2>&1" \
    3000 300

# 3. Nginx
run_service "Nginx" \
    "nginx -g 'daemon off;' -c '$NGINX_CONF' -p '$REPO_ROOT' > logs/nginx.log 2>&1" \
    2026 10

# ── Ready ────────────────────────────────────────────────────────────────────

echo ""
echo "=========================================="
echo "  ✓ DeerFlow is running!  [$MODE_LABEL]"
echo "=========================================="
echo ""
echo "  🌐 http://localhost:2026"
if [ "${BIND_HOST:-127.0.0.1}" != "127.0.0.1" ]; then
    echo "  ⚠ Nginx also accepts connections on BIND_HOST=$BIND_HOST."
    echo "    Complete first-run setup at /setup before other machines can reach it."
fi
echo ""
echo "  Routing: Frontend → Nginx → Gateway"
echo "  API:     /api/langgraph/*  →  Gateway agent runtime"
echo "           /api/*              →  Gateway REST API (8001)"
echo ""
echo "  📋 Logs: logs/{gateway,frontend,nginx}.log"
echo ""

if $DAEMON_MODE; then
    echo "  🛑 Stop: make stop"
    # Detach — trap is no longer needed
    trap - INT TERM
else
    echo "  Press Ctrl+C to stop all services"
    wait
fi
