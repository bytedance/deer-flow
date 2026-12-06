#!/usr/bin/env bash
# Trust and install this local example with the official DeerFlow manager.
# Explicit initialization can create the schema and seed a read-only connection.
# An explicit reinstall can replace the single WeKnora connection, without dropping state.
# Grants to a runtime role are opt-in. This wrapper does not start services.
set -euo pipefail

usage() {
  echo "Usage: bash install.sh [{--init-db|--init-db-only} [--postgres-container NAME] [--runtime-role ROLE] [--replace-connection]]"
}

# Validate the installed extension inventory before changing the deployment.
check_conflicts() {
  python3 -c '
import json
import re
import sys

LEGACY = {"knowledge-center", "knowledge-management", "knowledge-platform", "weknora"}


def legacy_key(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value.strip()).lower().removeprefix("deerflow-extension-")


def main() -> int:
    try:
        inventory = json.load(sys.stdin)
        if not isinstance(inventory, list):
            raise ValueError
        conflicts = set()
        for item in inventory:
            if not isinstance(item, dict) or type(item.get("enabled")) is not bool:
                raise ValueError
            keys = ("name", "package", "entry_point")
            if any(not isinstance(item.get(key), str) for key in keys):
                raise ValueError
            if item["enabled"]:
                candidates = [item["name"], item["package"], item["entry_point"].split(":", 1)[0].split(".", 1)[0]]
                conflicts.update(key for value in candidates if (key := legacy_key(value)) in LEGACY)
    except (ValueError, TypeError):
        print("Cannot verify configured extensions; install not started.", file=sys.stderr)
        return 2
    if conflicts:
        print("Disable the enabled legacy knowledge entries explicitly first: " + ", ".join(sorted(conflicts)), file=sys.stderr)
        return 2
    return 0


raise SystemExit(main())
'
}

# Use Compose's dotenv parser rather than sourcing the deployment's .env as shell code.
load_docker_registration_env() {
  local env_file="${DEER_FLOW_COMPOSE_ENV_FILE:-$project/.env}" rendered values tenant_id base_url
  [[ "$env_file" == /* ]] || env_file="$project/$env_file"
  [[ -f "$env_file" ]] || return 0
  if [[ "${WEKNORA_TENANT_ID+x}" == x && ( -z "${WEKNORA_TENANT_ID:-}" || "${WEKNORA_BASE_URL+x}" == x ) ]]; then
    return 0
  fi
  if [[ -z "${WEKNORA_TENANT_ID:-}" ]] && ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?WEKNORA_TENANT_ID[[:space:]]*[:=]' "$env_file"; then
    return 0
  fi
  if ! rendered="$(docker compose --env-file "$env_file" --project-directory "$project" -f - config --format json 2>/dev/null <<'COMPOSE'
services:
  probe:
    image: scratch
    environment:
      WEKNORA_TENANT_ID: "${WEKNORA_TENANT_ID:-}"
      WEKNORA_BASE_URL: "${WEKNORA_BASE_URL:-}"
COMPOSE
)"; then
    echo "Could not read WeKnora registration settings with Docker Compose." >&2
    return 2
  fi
  if ! values="$(python3 -c '
import json
import sys

env = json.load(sys.stdin)["services"]["probe"]["environment"]
values = [env.get(key) or "" for key in ("WEKNORA_TENANT_ID", "WEKNORA_BASE_URL")]
if any(not isinstance(value, str) or any(char in value for char in "\r\n\0") for value in values):
    raise SystemExit(1)
print(*values, sep="\n")
' <<< "$rendered" 2>/dev/null)"; then
    echo "Invalid WeKnora registration values in the Compose environment." >&2
    return 2
  fi
  # Command substitution strips the final newline when the base URL is empty.
  {
    IFS= read -r tenant_id
    IFS= read -r base_url || base_url=
  } <<< "$values"
  export WEKNORA_TENANT_ID="$tenant_id" WEKNORA_BASE_URL="$base_url"
}

init_db=false
init_db_only=false
replace_connection=false
postgres_container=
runtime_role=
if [[ "${1:-}" == "--init-db" || "${1:-}" == "--init-db-only" ]]; then
  init_db=true
  [[ "$1" != "--init-db-only" ]] || init_db_only=true
  shift
  while [[ "$#" -gt 0 ]]; do
    case "$1" in
      --postgres-container)
        [[ -z "$postgres_container" && "${2:-}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || { usage >&2; exit 2; }
        postgres_container="$2"
        ;;
      --runtime-role)
        [[ -z "$runtime_role" && -n "${2:-}" ]] || { usage >&2; exit 2; }
        runtime_role="$2"
        ;;
      --replace-connection)
        "$replace_connection" && { usage >&2; exit 2; }
        replace_connection=true
        shift
        continue
        ;;
      *) usage >&2; exit 2 ;;
    esac
    shift 2
  done
fi
if [[ "$#" != 0 ]]; then
  usage >&2
  exit 2
fi
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd -- "${DEER_FLOW_PROJECT_ROOT:-$source_dir/../..}"
project="$(pwd -P)"
if [[ ! -f "$project/backend/pyproject.toml" || ! -f "$project/backend/uv.lock" ]]; then
  echo "Select a DeerFlow checkout with a managed backend lockfile." >&2
  exit 2
fi
case "${KNOWLEDGE_PLATFORM_DATABASE_URL:-}" in
  postgresql://*|postgres://*) ;;
  *) echo "Set KNOWLEDGE_PLATFORM_DATABASE_URL to your intended PostgreSQL deployment before installing." >&2; exit 2;;
esac
if "$init_db"; then
  if [[ ! "${PGDATABASE:-}" =~ ^[A-Za-z0-9_.-]+$ || -z "${PGUSER:-}" ]]; then
    echo "--init-db requires explicit PGDATABASE and PGUSER for the migration connection." >&2
    exit 2
  fi
  python3 - "$runtime_role" <<'CHECK_DATABASE' || exit 2
import os
import re
import sys
from urllib.parse import parse_qsl, unquote, urlsplit

try:
    target = urlsplit(os.environ["KNOWLEDGE_PLATFORM_DATABASE_URL"])
    options = {key.lower() for key, _ in parse_qsl(target.query, keep_blank_values=True)}
except ValueError:
    raise SystemExit("Invalid KNOWLEDGE_PLATFORM_DATABASE_URL for initialization.") from None
if unquote(target.path.removeprefix("/")) != os.environ["PGDATABASE"] or "dbname" in options:
    raise SystemExit("PGDATABASE must match the explicit database in KNOWLEDGE_PLATFORM_DATABASE_URL (no dbname override).")
role = sys.argv[1]
if role and (
    not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,62}", role)
    or role.lower() == "public"
    or role.lower().startswith("pg_")
    or role == os.environ["PGUSER"]
    or "user" in options
    or unquote(target.username or "") != role
):
    raise SystemExit("--runtime-role must match the explicit application username in KNOWLEDGE_PLATFORM_DATABASE_URL, not the migration role, PUBLIC or a reserved role.")
CHECK_DATABASE

  migrations_dir="$source_dir/deerflow_extension_knowledge_suite/platform/migrations"
  migration="$migrations_dir/001_initial.sql"
  if [[ ! -r "$migration" ]]; then
    echo "Missing the packaged Knowledge Suite initial migration." >&2
    exit 2
  fi
  if [[ -n "$postgres_container" ]]; then
    load_docker_registration_env
  fi
  seed=
  if "$replace_connection" && [[ -z "${WEKNORA_TENANT_ID:-}" ]]; then
    echo "--replace-connection requires WEKNORA_TENANT_ID and WEKNORA_BASE_URL." >&2
    exit 2
  fi
  if [[ -n "${WEKNORA_TENANT_ID:-}" ]]; then
    if ! (LC_ALL=C; [[ "$WEKNORA_TENANT_ID" =~ ^[1-9][0-9]{0,19}$ ]]); then
      echo "WEKNORA_TENANT_ID must be a positive ASCII decimal ID of at most 20 digits." >&2
      exit 2
    fi
    if ! python3 - "$replace_connection" <<'CHECK_WEKNORA'
import ipaddress
import os
import re
import sys
from urllib.parse import urlsplit

url = os.getenv("WEKNORA_BASE_URL", "")
try:
    if not re.fullmatch(r"https?://[^\s@/?#\\\x00-\x1f\x7f]+/?", url):
        raise SystemExit(1)
    endpoint = urlsplit(url)
    if not endpoint.hostname or endpoint.port == 0:
        raise SystemExit(1)
    if sys.argv[1] == "true":
        # Replacing a working connection needs an unambiguous host that
        # HTTP clients will not reject or reinterpret as another address.
        if endpoint.netloc.startswith("["):
            if not re.fullmatch(r"\[[0-9A-Fa-f:.]+\](?::[0-9]+)?", endpoint.netloc):
                raise SystemExit(1)
            ipaddress.IPv6Address(endpoint.hostname)
        else:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+(?::[0-9]+)?", endpoint.netloc):
                raise SystemExit(1)
            hostname = endpoint.hostname.removesuffix(".")
            labels = hostname.split(".")
            if len(hostname) > 253 or any(
                not re.fullmatch(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?", label)
                for label in labels
            ):
                raise SystemExit(1)
            if re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", labels[-1]):
                ipaddress.IPv4Address(hostname)
            for label in labels:
                if label.startswith("xn--"):
                    label.encode("ascii").decode("idna")
except (ValueError, UnicodeError):
    raise SystemExit(1) from None
CHECK_WEKNORA
    then
      echo "Automatic WeKnora registration requires a valid HTTP(S) WEKNORA_BASE_URL with no path or credentials." >&2
      exit 2
    fi
    if "$replace_connection"; then
      replacement="$migrations_dir/replace-weknora-connection.sql"
      [[ -r "$replacement" ]] || { echo "Missing the Knowledge Suite WeKnora replacement SQL." >&2; exit 2; }
    else
      seed="$migrations_dir/seed-weknora-connection.sql"
      [[ -r "$seed" ]] || { echo "Missing the Knowledge Suite WeKnora seed SQL." >&2; exit 2; }
    fi
  fi

  psql_args=(-X --no-password --set=ON_ERROR_STOP=1
             "--dbname=$PGDATABASE" "--username=$PGUSER" --file=-)
  if [[ -n "$postgres_container" ]]; then
    migrate=(docker exec -i "$postgres_container" psql --host=/var/run/postgresql "${psql_args[@]}")
  elif [[ -n "${PGHOST:-}" ]]; then
    migrate=(psql "--host=$PGHOST" "${psql_args[@]}")
  else
    echo "--init-db requires an explicit PGHOST or --postgres-container NAME." >&2
    exit 2
  fi
  if ! command -v "${migrate[0]}" >/dev/null; then
    printf 'Database initialization requires %s on PATH.\n' "${migrate[0]}" >&2
    exit 2
  fi
fi
if ! "$init_db_only"; then
  export DEER_FLOW_PROJECT_ROOT="$project"
  cd -- "$project/backend"
  cli=(uv run --frozen --no-group extensions deerflow extensions)
  "${cli[@]}" list --json | check_conflicts
fi
if "$replace_connection" && ! "$init_db_only"; then
  # Do not change a retained database policy if the official install fails.
  "${cli[@]}" install "$source_dir" --yes --required
fi
if "$init_db"; then
  migration_args=(--single-transaction)
  if [[ -n "$runtime_role" ]]; then
    migration_args+=(--set="runtime_role=$runtime_role")
  fi
  if "$replace_connection"; then
    migration_args+=(--set="tenant_id=$WEKNORA_TENANT_ID" --set="base_url=$WEKNORA_BASE_URL")
  fi
  migration_sql() {
    cat -- "$migration" || return
    if [[ -n "$runtime_role" ]]; then
      # psql quotes the role as an identifier. A failed grant rolls back initialization.
      cat <<'GRANTS' || return
GRANT USAGE ON SCHEMA knowledge_platform TO :"runtime_role";
GRANT SELECT, UPDATE ON TABLE knowledge_platform.state TO :"runtime_role";
GRANTS
    fi
    if "$replace_connection"; then
      cat -- "$replacement" || return
    fi
  }
  if migration_sql | "${migrate[@]}" "${migration_args[@]}"; then
    :
  else
    status=$?
    if "$replace_connection" && ! "$init_db_only"; then
      echo "Package installed, but the connection was not replaced. After resolving the database error, retry with --init-db-only --replace-connection." >&2
    fi
    exit "$status"
  fi
  if [[ -n "$seed" ]]; then
    # The seed SQL only updates the untouched initial policy and stores no Key values.
    "${migrate[@]}" --set="tenant_id=$WEKNORA_TENANT_ID" \
      --set="base_url=$WEKNORA_BASE_URL" --set=management_enabled=false < "$seed"
  fi
fi
if "$init_db_only" || "$replace_connection"; then
  exit 0
fi
exec "${cli[@]}" install "$source_dir" --yes --required
