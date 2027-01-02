#!/usr/bin/env bash
set -e

# Colors for output
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Get script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
DOCKER_DIR="$PROJECT_ROOT/docker"

# Docker Compose command with project name.
# Use a filename relative to DOCKER_DIR (we always `cd` there) so Windows
# Docker Desktop does not receive a Git Bash `/c/...` path it cannot open.
COMPOSE_FILE="docker-compose-dev.yaml"
# Dev stack project name. `logs --prod` swaps both values for the production
# stack started by `make up` (scripts/deploy.sh: project `deer-flow`).
COMPOSE_PROJECT="deer-flow-dev"
# Selected by require_compose_version: prefer the V2 plugin, else hyphenated binary.
# Kept as an array so "docker compose" stays two words under set -u / quoting.
COMPOSE_BIN=(docker compose)

_refresh_compose_cmd() {
    COMPOSE_CMD="${COMPOSE_BIN[*]} -p ${COMPOSE_PROJECT} -f ${COMPOSE_FILE}"
}
_refresh_compose_cmd

# Both compose files mark their env_file entries optional with the long-form
# `- path: ... / required: false` syntax, understood by Compose v2.24.0 and up.
# Older clients abort while parsing the file, before any preflight below can run.
COMPOSE_MIN_VERSION="2.24.0"

ensure_from_example() {
    local dest="$1"
    local src="$2"
    local label="$3"

    if [ -f "$dest" ]; then
        return 0
    fi
    if [ -f "$src" ]; then
        cp "$src" "$dest"
        echo -e "${BLUE}Created ${label} from $(basename "$src")${NC}"
        return 0
    fi
    echo -e "${YELLOW}✗ ${label} not found and no $(basename "$src") to copy from.${NC}"
    echo "Create ${dest} before starting Docker."
    exit 1
}

require_compose_file() {
    if [ -f "$DOCKER_DIR/$COMPOSE_FILE" ]; then
        return 0
    fi
    echo -e "${YELLOW}✗ ${COMPOSE_FILE} not found at ${DOCKER_DIR}/${COMPOSE_FILE}${NC}"
    echo "Run this from the DeerFlow repository root, e.g. 'make docker-start'."
    echo "Do not run 'docker compose -f docker/${COMPOSE_FILE}' from inside docker/ — that resolves to docker/docker/${COMPOSE_FILE}."
    exit 1
}

# Prefer the Compose V2 plugin (`docker compose`); fall back to the legacy
# hyphenated binary (`docker-compose`) when the plugin is missing. Whatever
# binary answers is retained in COMPOSE_BIN / COMPOSE_CMD so start/logs/stop/
# restart use the same executable. Must run in the current shell (not $(...))
# so the COMPOSE_BIN assignment survives. Direct callers get no such check:
# see CONTRIBUTING.md.
_probe_compose() {
    local out

    out="$(docker compose version --short 2>/dev/null || true)"
    if [ -n "$out" ]; then
        COMPOSE_BIN=(docker compose)
        _refresh_compose_cmd
        COMPOSE_VERSION_RAW="$out"
        return 0
    fi
    out="$(docker-compose version --short 2>/dev/null || true)"
    if [ -n "$out" ]; then
        COMPOSE_BIN=(docker-compose)
        _refresh_compose_cmd
        COMPOSE_VERSION_RAW="$out"
        return 0
    fi
    COMPOSE_VERSION_RAW=""
    return 1
}

# Fail with an actionable message instead of the parser error an older client
# emits for the optional env_file syntax.
require_compose_version() {
    local raw major minor min_major min_minor

    min_major="${COMPOSE_MIN_VERSION%%.*}"
    min_minor="${COMPOSE_MIN_VERSION#*.}"
    min_minor="${min_minor%%.*}"

    COMPOSE_VERSION_RAW=""
    _probe_compose || true
    raw="${COMPOSE_VERSION_RAW#v}"
    major="${raw%%.*}"
    minor="${raw#*.}"
    minor="${minor%%.*}"
    major="${major//[!0-9]/}"
    minor="${minor//[!0-9]/}"

    if [ -z "$major" ] || [ -z "$minor" ]; then
        echo -e "${YELLOW}⚠ Could not determine the Docker Compose version; ${COMPOSE_MIN_VERSION} or newer is required.${NC}"
        return 0
    fi
    if [ "$major" -gt "$min_major" ] || { [ "$major" -eq "$min_major" ] && [ "$minor" -ge "$min_minor" ]; }; then
        return 0
    fi

    echo -e "${YELLOW}✗ Docker Compose ${raw} is too old — ${COMPOSE_MIN_VERSION} or newer is required.${NC}"
    echo "${COMPOSE_FILE} marks its env_file entries optional using the long-form"
    echo "'- path: ... / required: false' syntax, which your client cannot parse."
    echo "Update Docker Desktop, or install a current Compose v2 plugin:"
    echo "  https://docs.docker.com/compose/install/"
    exit 1
}

# Compose interpolates ${DEER_FLOW_ROOT} into host-side paths
# (DEER_FLOW_HOST_BASE_DIR, THREADS_HOST_PATH) that AIO/provisioner sandbox
# modes bind-mount. Unset, those render as /backend/.deer-flow — a plausible
# looking absolute path on the wrong root, so mounts silently miss the checkout.
ensure_deer_flow_root() {
    if [ -z "$DEER_FLOW_ROOT" ]; then
        export DEER_FLOW_ROOT="$PROJECT_ROOT"
    fi
}

# Read-only with respect to configuration; safe for logs/stop/restart.
compose_preflight() {
    require_compose_file
    require_compose_version
    ensure_deer_flow_root
}

# Only `start` may create files. Compose env_file entries fail closed on Windows
# when .env is missing ("The specified file cannot be found" /
# "Le fichier spécifique est introuvable").
ensure_env_files() {
    ensure_from_example "$PROJECT_ROOT/.env" "$PROJECT_ROOT/.env.example" ".env"
    ensure_from_example "$PROJECT_ROOT/frontend/.env" "$PROJECT_ROOT/frontend/.env.example" "frontend/.env"
}

# start runs Compose from docker/ without --env-file, so ${VAR} interpolation in
# docker-compose-dev.yaml sees the shell only, never the checkout .env. Export
# the .env values that interpolation consumes; a value already set in the shell
# (even empty) wins, as it does for Compose. AUTH_TRUSTED_PROXIES,
# DEER_FLOW_CREDENTIALS_KEY and PROVISIONER_API_KEY belong here because their
# `environment:` entries (defaulting to nginx and to empty) outrank the same keys
# loaded through env_file and would replace the operator's values. An empty
# PROVISIONER_API_KEY makes the provisioner reject every /api/* request.
# The DooD overlay also consumes DEER_FLOW_TOOL_OUTPUT_OWNER_UID; it defaults
# only when unset, so an explicit empty value must reach interpolation.
#
# Compose parses .env itself: a stub project rendered with --env-file reports
# each value, so `export KEY=value`, `KEY = value`, quotes and inline comments
# resolve as they do for env_file and for a direct `--env-file .env` run.
# Passing --env-file to the real command instead would change every other
# ${VAR} in the dev compose files as well.
load_proxy_env_from_dotenv() {
    local env_file="$PROJECT_ROOT/.env"
    local var
    local stub
    local rendered
    local wanted=()

    if [ ! -f "$env_file" ]; then
        return
    fi

    for var in HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy AUTH_TRUSTED_PROXIES DEER_FLOW_CREDENTIALS_KEY PROVISIONER_API_KEY DEER_FLOW_TOOL_OUTPUT_OWNER_UID; do
        # A dotenv entry spells out its key, so a file that never names the key
        # cannot set it, and the common case needs no Compose call.
        if [ -z "${!var+x}" ] && grep -qF -- "$var" "$env_file"; then
            wanted+=("$var")
        fi
    done
    if [ "${#wanted[@]}" -eq 0 ]; then
        return
    fi

    stub=$'services:\n  probe:\n    image: scratch\n    environment:\n'
    for var in "${wanted[@]}"; do
        stub+="      DOTENV_${var}: \${${var}-}"$'\n'
        if [ "$var" = DEER_FLOW_TOOL_OUTPUT_OWNER_UID ]; then
            # A commented-out or bare key is not an explicit empty assignment.
            stub+="      DOTENV_${var}_SET: \${${var}+yes}"$'\n'
        fi
    done
    if ! rendered="$(printf '%s' "$stub" | "${COMPOSE_BIN[@]}" --env-file "$env_file" --project-directory "$DOCKER_DIR" -f - config --format json 2>&1)"; then
        echo -e "${YELLOW}✗ docker compose could not read $env_file:${NC}" >&2
        printf '%s\n' "$rendered" >&2
        exit 1
    fi

    # Keep the existing empty-as-unset behavior for keys feeding `:-` or `:+`.
    # The DooD owner mapping uses `-`: export empty only if Compose says it is set.
    for var in "${wanted[@]}"; do
        if [ "$var" = DEER_FLOW_TOOL_OUTPUT_OWNER_UID ]; then
            if ! _compose_probe_field "$rendered" "DOTENV_${var}_SET" || [ "$_DOTENV_FIELD" != yes ]; then
                continue
            fi
        fi
        if _compose_probe_field "$rendered" "DOTENV_${var}" && { [ -n "$_DOTENV_FIELD" ] || [ "$var" = DEER_FLOW_TOOL_OUTPUT_OWNER_UID ]; }; then
            if ! _decode_compose_json_string "$_DOTENV_FIELD"; then
                echo -e "${YELLOW}✗ ${var} in $env_file contains a NUL character. Export it in the shell instead.${NC}" >&2
                exit 1
            fi
            export "${var}=${_DOTENV_VALUE}"
        fi
    done
}

# Set _DOTENV_FIELD to the raw JSON string that the stub rendered for one
# environment entry. `config --format json` prints one entry per line.
_compose_probe_field() {
    local rendered="$1"
    local name="$2"
    local line

    while IFS= read -r line; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        case "$line" in
            "\"$name\": \""*)
                line="${line#"\"$name\": \""}"
                line="${line%,}"
                _DOTENV_FIELD="${line%\"}"
                return 0
                ;;
        esac
    done <<EOF
$rendered
EOF
    return 1
}

# Set _DOTENV_VALUE to the value Compose resolved. `config` writes every `$` as
# `$$` so its output stays literal, and the JSON string escapes `"`, `\`, `&`,
# `<`, `>`, control characters and U+2028/U+2029. Undo both, so a key keeps its
# dollar signs and the surrounding whitespace the Gateway and the provisioner
# strip. A NUL, which no environment variable can hold, fails.
_decode_compose_json_string() {
    local dollar='$'
    local rest="${1//"$dollar$dollar"/$dollar}"
    local char
    local code

    _DOTENV_VALUE=""
    while [[ "$rest" == *\\* ]]; do
        _DOTENV_VALUE+="${rest%%\\*}"
        rest="${rest#*\\}"
        char="${rest:0:1}"
        rest="${rest:1}"
        case "$char" in
            \" | \\ | /) _DOTENV_VALUE+="$char" ;;
            b) _DOTENV_VALUE+=$'\b' ;;
            f) _DOTENV_VALUE+=$'\f' ;;
            n) _DOTENV_VALUE+=$'\n' ;;
            r) _DOTENV_VALUE+=$'\r' ;;
            t) _DOTENV_VALUE+=$'\t' ;;
            u)
                code="${rest:0:4}"
                rest="${rest:4}"
                [[ "$code" == [0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f] ]] || return 1
                code=$((16#$code))
                # NUL and lone UTF-16 surrogates have no byte form to export.
                if [ "$code" -eq 0 ] || { [ "$code" -ge 55296 ] && [ "$code" -le 57343 ]; }; then
                    return 1
                fi
                # Encode the code point as UTF-8 through octal printf escapes,
                # which Bash 3.2 supports where `\u` does not.
                if [ "$code" -lt 128 ]; then
                    printf -v char "\\$(printf '%03o' "$code")"
                elif [ "$code" -lt 2048 ]; then
                    printf -v char "\\$(printf '%03o' $((192 | code >> 6)))\\$(printf '%03o' $((128 | code & 63)))"
                else
                    printf -v char "\\$(printf '%03o' $((224 | code >> 12)))\\$(printf '%03o' $((128 | (code >> 6) & 63)))\\$(printf '%03o' $((128 | code & 63)))"
                fi
                _DOTENV_VALUE+="$char"
                ;;
            *) return 1 ;;
        esac
    done
    _DOTENV_VALUE+="$rest"
}

detect_sandbox_mode() {
    bash "$SCRIPT_DIR/sandbox-mode.sh" "$PROJECT_ROOT/config.yaml"
}

# Cleanup function for Ctrl+C
cleanup() {
    echo ""
    echo -e "${YELLOW}Operation interrupted by user${NC}"
    exit 130
}

# Set up trap for Ctrl+C
trap cleanup INT TERM

docker_available() {
    # Check that the docker CLI exists
    if ! command -v docker >/dev/null 2>&1; then
        return 1
    fi

    # Check that the Docker daemon is reachable
    if ! docker info >/dev/null 2>&1; then
        return 1
    fi

    return 0
}

# Initialize: pre-pull the sandbox image so first Pod startup is fast
init() {
    echo "=========================================="
    echo "  DeerFlow Init — Pull Sandbox Image"
    echo "=========================================="
    echo ""

    # Detect sandbox mode from config.yaml
    local sandbox_mode
    sandbox_mode="$(detect_sandbox_mode)"

    # Skip image pull for local sandbox mode (no container image needed)
    if [ "$sandbox_mode" = "local" ]; then
        echo -e "${GREEN}Detected local sandbox mode — no Docker image required.${NC}"
        echo ""

        if docker_available; then
            echo -e "${GREEN}✓ Docker environment is ready.${NC}"
            echo ""
            echo -e "${YELLOW}Next step: make docker-start${NC}"
        else
            echo -e "${YELLOW}Docker does not appear to be installed, or the Docker daemon is not reachable.${NC}"
            echo "Local sandbox mode itself does not require Docker, but Docker-based workflows (e.g., docker-start) will fail until Docker is available."
            echo ""
            echo -e "${YELLOW}Install and start Docker, then run: make docker-init && make docker-start${NC}"
        fi

        return 0
    fi

    # Pull the image the sandbox will actually start. Only direct AIO mode
    # reads sandbox.image; provisioner-created Pods use the provisioner's own
    # SANDBOX_IMAGE (docker/docker-compose-dev.yaml), not config.yaml. The
    # fallback matches AioSandboxProvider.DEFAULT_IMAGE, which is still :latest
    # (frozen on an old pre-1.9.3 digest — see #3921/#3983).
    SANDBOX_IMAGE=""
    if [ "$sandbox_mode" = "aio" ]; then
        # A configured image this lookup cannot resolve must fail before we
        # contact the default public registry, not silently fall back to it.
        if ! SANDBOX_IMAGE="$(bash "$SCRIPT_DIR/sandbox-image.sh" "$PROJECT_ROOT/config.yaml")"; then
            echo -e "${YELLOW}✗ Could not resolve sandbox.image from $PROJECT_ROOT/config.yaml; refusing to fall back to the default public image.${NC}" >&2
            return 1
        fi
    fi
    if [ -z "$SANDBOX_IMAGE" ]; then
        SANDBOX_IMAGE="enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:latest"
    fi

    # Ask Docker whether this exact reference is cached: a Repository:Tag
    # listing cannot match digest-pinned or untagged (implicit :latest) refs.
    if ! docker image inspect -- "$SANDBOX_IMAGE" >/dev/null 2>&1; then
        echo -e "${BLUE}Pulling sandbox image: $SANDBOX_IMAGE ...${NC}"
        echo ""

        if ! docker pull -- "$SANDBOX_IMAGE" 2>&1; then
            echo ""
            echo -e "${YELLOW}⚠ Failed to pull the required sandbox image: $SANDBOX_IMAGE${NC}"
            echo ""
            echo "This is expected if:"
            echo "  1. You are behind a corporate proxy or firewall"
            echo "  2. The registry requires authentication"
            echo ""
            echo "The Docker development environment can still be started with 'make docker-start',"
            echo "but sandbox runs that need this image will fail until it can be pulled."
            echo "If you need this sandbox mode:"
            echo "  - Ensure you have network access to the registry"
            echo "  - Or configure a reachable sandbox image in config.yaml"
            echo ""
            # Fail the command so automation does not mistake this for a ready image.
            return 1
        fi

        if ! docker image inspect -- "$SANDBOX_IMAGE" >/dev/null 2>&1; then
            echo -e "${YELLOW}⚠ Docker reported a successful pull, but $SANDBOX_IMAGE is still not present locally.${NC}" >&2
            return 1
        fi
    else
        echo -e "${GREEN}Sandbox image already exists locally: $SANDBOX_IMAGE${NC}"
    fi

    echo ""
    echo -e "${GREEN}✓ Sandbox image is ready.${NC}"
    if [ "$sandbox_mode" = "provisioner" ]; then
        echo -e "${YELLOW}Note: provisioner Pods use the provisioner's SANDBOX_IMAGE; this local Docker cache check does not guarantee Pod readiness.${NC}"
    fi
    echo ""
    echo -e "${YELLOW}Next step: make docker-start${NC}"
}

# Start Docker development environment
start() {
    local sandbox_mode
    local services

    if [ "$#" -gt 0 ]; then
        echo -e "${YELLOW}Unknown option for start: $1${NC}"
        echo "Usage: $0 start"
        exit 1
    fi

    echo "=========================================="
    echo "  Starting DeerFlow Docker Development"
    echo "=========================================="
    echo ""

    # Validate the toolchain before creating any config files below.
    compose_preflight

    sandbox_mode="$(detect_sandbox_mode)"

    services="redis frontend gateway nginx"
    if [ "$sandbox_mode" = "provisioner" ]; then
        services="redis frontend gateway provisioner nginx"
        COMPOSE_CMD="$COMPOSE_CMD --profile provisioner"
    fi

    # Only aio mode (AioSandboxProvider without provisioner_url) needs the host
    # Docker socket. Mount it via the opt-in docker-compose.dood.yaml overlay so
    # the default (local) and provisioner modes never expose the host daemon.
    # Mounting the socket = root-equivalent host control; see SECURITY.md.
    if [ "$sandbox_mode" = "aio" ]; then
        local docker_socket="${DEER_FLOW_DOCKER_SOCKET:-/var/run/docker.sock}"
        if [ ! -S "$docker_socket" ]; then
            # On Windows (Git Bash / MSYS), Docker Desktop mounts the default
            # /var/run/docker.sock into containers even though no host socket file exists.
            if [ "$docker_socket" = "/var/run/docker.sock" ] && [[ "$(uname -s)" =~ ^(MINGW|MSYS|CYGWIN) ]] && docker info >/dev/null 2>&1; then
                :
            else
                echo -e "${YELLOW}⚠ Docker socket not found at $docker_socket — AioSandboxProvider (DooD) will not work.${NC}"
                exit 1
            fi
        fi
        echo -e "${YELLOW}Mounting host Docker socket into gateway (DooD = host root-equivalent). See SECURITY.md.${NC}"
        COMPOSE_CMD="$COMPOSE_CMD -f docker-compose.dood.yaml"
    fi

    echo -e "${BLUE}Runtime: Gateway embedded agent runtime${NC}"
    echo -e "${BLUE}Detected sandbox mode: $sandbox_mode${NC}"
    if [ "$sandbox_mode" = "provisioner" ]; then
        echo -e "${BLUE}Provisioner enabled (Kubernetes mode).${NC}"
    else
        echo -e "${BLUE}Provisioner disabled (not required for this sandbox mode).${NC}"
    fi
    echo ""
    
    # Set by compose_preflight above; shown because the provisioner turns it into
    # host-side bind-mount paths.
    echo -e "${BLUE}Using DEER_FLOW_ROOT=$DEER_FLOW_ROOT${NC}"
    echo ""

    # Ensure config.yaml exists before starting.
    if [ ! -f "$PROJECT_ROOT/config.yaml" ]; then
        if [ -f "$PROJECT_ROOT/config.example.yaml" ]; then
            cp "$PROJECT_ROOT/config.example.yaml" "$PROJECT_ROOT/config.yaml"
            echo ""
            echo -e "${YELLOW}============================================================${NC}"
            echo -e "${YELLOW}  config.yaml has been created from config.example.yaml.${NC}"
            echo -e "${YELLOW}  Please edit config.yaml to set your API keys and model   ${NC}"
            echo -e "${YELLOW}  configuration before starting DeerFlow.                  ${NC}"
            echo -e "${YELLOW}============================================================${NC}"
            echo ""
            echo -e "${YELLOW}  Recommended: run 'make setup' before starting Docker.    ${NC}"
            echo -e "${YELLOW}  Edit the file:  $PROJECT_ROOT/config.yaml${NC}"
            echo -e "${YELLOW}  Then run:        make docker-start${NC}"
            echo ""
            exit 0
        else
            echo -e "${YELLOW}✗ config.yaml not found and no config.example.yaml to copy from.${NC}"
            exit 1
        fi
    fi

    # Ensure extensions_config.json exists as a file before mounting.
    # Docker creates a directory when bind-mounting a non-existent host path.
    if [ ! -f "$PROJECT_ROOT/extensions_config.json" ]; then
        if [ -f "$PROJECT_ROOT/extensions_config.example.json" ]; then
            cp "$PROJECT_ROOT/extensions_config.example.json" "$PROJECT_ROOT/extensions_config.json"
            echo -e "${BLUE}Created extensions_config.json from example${NC}"
        else
            echo "{}" > "$PROJECT_ROOT/extensions_config.json"
            echo -e "${BLUE}Created empty extensions_config.json${NC}"
        fi
    fi

    ensure_env_files
    load_proxy_env_from_dotenv

    echo "Building and starting containers..."
    cd "$DOCKER_DIR" && $COMPOSE_CMD up --build -d --remove-orphans $services
    echo ""
    echo "=========================================="
    echo "  DeerFlow Docker is starting!"
    echo "=========================================="
    echo ""
    echo "  🌐 Application: http://localhost:2026"
    echo "  📡 API Gateway: http://localhost:2026/api/*"
    echo "  🤖 Runtime:     Gateway embedded"
    echo "  API:            /api/langgraph/* → Gateway"
    echo ""
    echo "  📋 View logs: make docker-logs"
    echo "  🛑 Stop:      make docker-stop"
    echo ""
}

# View Docker logs. The dev stack (make docker-start) is the default;
# `--prod` tails the production stack started by `make up` (scripts/deploy.sh).
logs() {
    local service=""
    local is_prod=0
    local env_file_args=()

    while [ $# -gt 0 ]; do
        case "$1" in
            --prod)
                is_prod=1
                ;;
            --frontend|--gateway|--nginx|--redis|--provisioner)
                if [ -n "$service" ]; then
                    echo -e "${YELLOW}Only one service option is allowed (got --$service and $1).${NC}"
                    exit 1
                fi
                service="${1#--}"
                ;;
            *)
                echo -e "${YELLOW}Unknown option: $1${NC}"
                echo "Usage: $0 logs [--prod] [--frontend|--gateway|--nginx|--redis|--provisioner]"
                exit 1
                ;;
        esac
        shift
    done

    if [ "$is_prod" = 1 ]; then
        # Target the same project deploy.sh started. Relative paths: this
        # runs with cwd=$DOCKER_DIR.
        COMPOSE_FILE="docker-compose.yaml"
        COMPOSE_PROJECT="deer-flow"

        # Match deploy.sh: resolve relative selectors from the checkout root
        # and let Compose use the same file for interpolation and env_file.
        local compose_env_file="${DEER_FLOW_COMPOSE_ENV_FILE:-$PROJECT_ROOT/.env}"
        if command -v cygpath >/dev/null 2>&1; then
            compose_env_file="$(cd "$PROJECT_ROOT" && cygpath -au -- "$compose_env_file")"
        elif [[ "$compose_env_file" != /* ]]; then
            compose_env_file="$PROJECT_ROOT/$compose_env_file"
        fi
        if [ -n "${DEER_FLOW_COMPOSE_ENV_FILE:-}" ] && { [ ! -f "$compose_env_file" ] || [ ! -r "$compose_env_file" ]; }; then
            printf 'DEER_FLOW_COMPOSE_ENV_FILE must name a readable file: %s\n' "$compose_env_file" >&2
            return 1
        fi
        export DEER_FLOW_COMPOSE_ENV_FILE="$compose_env_file"
        if [ -f "$compose_env_file" ]; then
            env_file_args=(--env-file "$compose_env_file")
        fi

        # deploy.sh exports these before every compose invocation so the
        # volume specs in docker-compose.yaml interpolate; without them even
        # `logs` fails to parse the file on checkouts without a .env.
        export DEER_FLOW_HOME="${DEER_FLOW_HOME:-$PROJECT_ROOT/backend/.deer-flow}"
        export DEER_FLOW_CONFIG_PATH="${DEER_FLOW_CONFIG_PATH:-$DEER_FLOW_HOME/config.yaml}"
        export DEER_FLOW_EXTENSIONS_CONFIG_PATH="${DEER_FLOW_EXTENSIONS_CONFIG_PATH:-$DEER_FLOW_HOME/extensions_config.json}"
        export DEER_FLOW_REPO_ROOT="${DEER_FLOW_REPO_ROOT:-$PROJECT_ROOT}"
        export BETTER_AUTH_SECRET="${BETTER_AUTH_SECRET:-placeholder}"
        export DEER_FLOW_INTERNAL_AUTH_TOKEN="${DEER_FLOW_INTERNAL_AUTH_TOKEN:-placeholder}"
    elif [ -z "$service" ]; then
        # The dev and production stacks use different compose projects, so
        # `make docker-logs` after `make up` would exit with empty output;
        # point at the production entry point instead of staying silent.
        if [ -z "$(cd "$DOCKER_DIR" && $COMPOSE_CMD ps -q 2>/dev/null)" ]; then
            echo -e "${YELLOW}No dev containers are running.${NC}"
            echo "Started the production stack with 'make up'? View its logs with 'make prod-logs'."
        fi
    fi

    compose_preflight

    if [ "$is_prod" = 1 ]; then
        source "$SCRIPT_DIR/compose-dotenv.sh"
        local postgres_mode
        postgres_mode="$(compose_postgres_mode "$compose_env_file" "${COMPOSE_BIN[@]}")" || return 1
        if [ "$postgres_mode" = 1 ]; then
            COMPOSE_CMD="$COMPOSE_CMD -f docker-compose.postgres.yaml"
            # Logs only parse the service definitions.
            export DEER_FLOW_POSTGRES_PASSWORD=placeholder
        fi
    elif [ "$service" = "provisioner" ] || { [ -z "$service" ] && [ "$(detect_sandbox_mode)" = "provisioner" ]; }; then
        COMPOSE_CMD="$COMPOSE_CMD --profile provisioner"
    fi

    if [ -n "$service" ]; then
        echo -e "${BLUE}Viewing $service logs...${NC}"
    elif [ "$is_prod" = 1 ]; then
        echo -e "${BLUE}Viewing production stack logs...${NC}"
    else
        echo -e "${BLUE}Viewing all logs...${NC}"
    fi

    cd "$DOCKER_DIR" && $COMPOSE_CMD "${env_file_args[@]}" logs -f $service
}

# Stop Docker development environment
stop() {
    compose_preflight
    echo "Stopping Docker development services..."
    # Include profile-gated services so a running provisioner is removed too.
    cd "$DOCKER_DIR" && $COMPOSE_CMD --profile provisioner down
    echo "Cleaning up sandbox containers..."
    bash "$SCRIPT_DIR/cleanup-containers.sh" deer-flow-sandbox 2>/dev/null || true
    echo -e "${GREEN}✓ Docker services stopped${NC}"
}

# Restart Docker development environment
restart() {
    local sandbox_mode

    compose_preflight
    sandbox_mode="$(detect_sandbox_mode)"
    if [ "$sandbox_mode" = "provisioner" ]; then
        COMPOSE_CMD="$COMPOSE_CMD --profile provisioner"
    fi
    echo "========================================"
    echo "  Restarting DeerFlow Docker Services"
    echo "========================================"
    echo ""
    echo -e "${BLUE}Restarting containers...${NC}"
    cd "$DOCKER_DIR" && $COMPOSE_CMD restart
    echo ""
    echo -e "${GREEN}✓ Docker services restarted${NC}"
    echo ""
    echo "  🌐 Application: http://localhost:2026"
    echo "  📋 View logs: make docker-logs"
    echo ""
}

# Show help
help() {
    echo "DeerFlow Docker Management Script"
    echo ""
    echo "Usage: $0 <command> [options]"
    echo ""
    echo "Commands:"
    echo "  init              - Pull the sandbox image (speeds up first Pod startup)"
    echo "  start             - Start Docker services (auto-detects sandbox mode from config.yaml)"
    echo "  restart           - Restart all running Docker services"
    echo "  logs [option] - View Docker logs (dev stack by default, production with --prod)"
    echo "                  --prod       View production stack logs (containers from 'make up')"
    echo "                  --frontend   View frontend logs only"
    echo "                  --gateway    View gateway logs only"
    echo "                  --nginx      View nginx logs only"
    echo "                  --redis      View redis logs only"
    echo "                  --provisioner View provisioner logs only"
    echo "  stop          - Stop Docker development services"
    echo "  help          - Show this help message"
    echo ""
}

main() {
    # Main command dispatcher
    case "$1" in
        init)
            init
            ;;
        start)
            shift
            start "$@"
            ;;
        restart)
            restart
            ;;
        logs)
            shift
            logs "$@"
            ;;
        stop)
            stop
            ;;
        help|--help|-h|"")
            help
            ;;
        *)
            echo -e "${YELLOW}Unknown command: $1${NC}"
            echo ""
            help
            exit 1
            ;;
    esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
