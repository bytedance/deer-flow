#!/usr/bin/env bash
#
# config-upgrade.sh - Upgrade config.yaml to match config.example.yaml
#
# 1. Runs version-specific migrations (value replacements, renames, etc.)
# 2. Merges missing fields from the example into the user config
# 3. Backs up config.yaml to config.yaml.bak before modifying.

set -e

# Bash reads the resolver's path from a pipe. Native Windows Python otherwise
# uses the local code page for redirected output, corrupting non-ASCII paths.
export PYTHONIOENCODING=utf-8

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXAMPLE="$REPO_ROOT/config.example.yaml"

if command -v cygpath >/dev/null 2>&1; then
    REPO_ROOT_WIN="$(cygpath -w "$REPO_ROOT")"
else
    REPO_ROOT_WIN="$REPO_ROOT"
fi

# Upgrade the config.yaml the Gateway loads. Ask the harness resolver rather
# than copying its order: with both <checkout>/config.yaml and
# backend/config.yaml present, `make dev` reads the checkout copy. The import
# loads .env as the Gateway does; DEER_FLOW_PROJECT_ROOT then defaults to the
# checkout, as in serve.sh. Prints nothing when no config exists yet.
# Pass the payload on stdin instead of `python -c`: on Windows setups where
# python/uv resolve through pyenv-win shim layers, arguments cross a cmd.exe
# reparse boundary that mangles multi-line argv (observed as a bogus
# "IndentationError: unexpected indent" on '|| goto :error'). stdin is safe.
CONFIG="$(cd "$REPO_ROOT/backend" && REPO_ROOT_WIN_PATH="$REPO_ROOT_WIN" uv run --no-sync python - <<'DEERFLOW_UPGRADE_PY'
import os
import sys
from pathlib import Path

try:
    from deerflow.env import load_selected_env_file

    # Match the Gateway by loading DEER_FLOW_ENV_FILE before importing app_config.
    # Without a selector, load the checkout .env explicitly so dotenv does not
    # start its search inside the harness package. This also lets a configured
    # DEER_FLOW_PROJECT_ROOT take precedence over the setdefault below.
    if not load_selected_env_file():
        from dotenv import load_dotenv

        load_dotenv(os.path.join(os.environ['REPO_ROOT_WIN_PATH'], '.env'))

    import yaml

    from deerflow.config.app_config import AppConfig
except ModuleNotFoundError as exc:
    sys.exit(
        f"ERROR: Backend Python environment is missing '{exc.name}'. "
        "Sync host dependencies first with: cd backend && uv sync --locked"
    )

os.environ.setdefault('DEER_FLOW_PROJECT_ROOT', os.environ['REPO_ROOT_WIN_PATH'])
config_path = ''
try:
    config_path = AppConfig.resolve_config_path()
except FileNotFoundError as exc:
    # An explicit DEER_FLOW_CONFIG_PATH that does not exist stops the Gateway
    # too; never upgrade a fallback file in its place.
    if os.environ.get('DEER_FLOW_CONFIG_PATH'):
        sys.exit(f'ERROR {exc}')
except ValueError as exc:
    sys.exit(f'ERROR {exc}')
sys.stdout.write(f'{config_path}\n')
if config_path:
    # Line 2 reports whether the raw recursion limits are customized.
    # Use the same environment and normalization as the Gateway so the
    # migration interprets quoted numbers and variable references consistently.
    try:
        raw = yaml.safe_load(Path(config_path).read_text(encoding='utf-8')) or {}
        limits = 'custom' if AppConfig.has_custom_recursion_limits(raw) else 'default'
    except ValueError:
        # A referenced variable is unset here; the migration keeps the raw limits.
        limits = 'unresolved'
    sys.stdout.write(f'{limits}\n')
DEERFLOW_UPGRADE_PY
)"

# Native Windows Python can end both the config path and the verdict with CRLF.
CONFIG="${CONFIG//$'\r'/}"
CUSTOM_RECURSION_LIMITS="$(printf '%s\n' "$CONFIG" | sed -n '2p')"
CONFIG="$(printf '%s\n' "$CONFIG" | sed -n '1p')"

if [ ! -f "$EXAMPLE" ]; then
    echo "✗ config.example.yaml not found at $EXAMPLE"
    exit 1
fi

if [ -z "$CONFIG" ]; then
    echo "No config.yaml found — creating from example..."
    cp "$EXAMPLE" "$REPO_ROOT/config.yaml"
    echo "OK config.yaml created. Please review and set your API keys."
    exit 0
fi

# Use inline Python to do migrations + recursive merge with PyYAML
if command -v cygpath >/dev/null 2>&1; then
    CONFIG_WIN="$(cygpath -w "$CONFIG")"
    EXAMPLE_WIN="$(cygpath -w "$EXAMPLE")"
else
    CONFIG_WIN="$CONFIG"
    EXAMPLE_WIN="$EXAMPLE"
fi

cd "$REPO_ROOT/backend" && CONFIG_WIN_PATH="$CONFIG_WIN" EXAMPLE_WIN_PATH="$EXAMPLE_WIN" CUSTOM_RECURSION_LIMITS="$CUSTOM_RECURSION_LIMITS" uv run --no-sync python - <<'DEERFLOW_UPGRADE_PY'
import os
import sys, shutil, copy, re, secrets
from pathlib import Path

try:
    import yaml
except ModuleNotFoundError as exc:
    sys.exit(
        f"ERROR: Backend Python environment is missing '{exc.name}'. "
        "Sync host dependencies first with: cd backend && uv sync --locked"
    )

config_path = Path(os.environ['CONFIG_WIN_PATH'])
example_path = Path(os.environ['EXAMPLE_WIN_PATH'])

with open(config_path, encoding='utf-8') as f:
    raw_text = f.read()
    user = yaml.safe_load(raw_text) or {}

with open(example_path, encoding='utf-8') as f:
    example = yaml.safe_load(f) or {}

user_version = user.get('config_version', 0)
example_version = example.get('config_version', 0)

if user_version >= example_version:
    print(f'OK config.yaml is already up to date (version {user_version}).')
    sys.exit(0)

print(f'Upgrading config.yaml: version {user_version} -> {example_version}')
print()

# ── Migrations ───────────────────────────────────────────────────────────
# Each migration targets a specific version upgrade.
# 'replacements': list of (old_string, new_string) applied to the raw YAML text.
#   This handles value changes that a dict merge cannot catch.
# 'data_transform': callable applied to the parsed config after text migrations.

RAGFLOW_PROVIDER_KEYS = (
    'base_url',
    'api_key',
    'timeout',
    'page_size',
    'similarity_threshold',
    'vector_similarity_weight',
    'top_k',
    'max_chars_per_chunk',
    'max_total_chars',
)


def migrate_knowledge_provider_settings(data):
    # Move legacy RAGFlow settings to the provider tool and remove them from the generic block.
    knowledge_base = data.get('knowledge_base')
    tools = data.get('tools')
    target = None
    has_configured_knowledge_tool = False
    if isinstance(tools, list):
        has_configured_knowledge_tool = any(
            isinstance(tool, dict) and tool.get('group') == 'knowledge'
            for tool in tools
        )
        target = next(
            (
                tool
                for tool in tools
                if isinstance(tool, dict)
                and tool.get('name') == 'knowledge_search'
                and tool.get('use') == 'deerflow.community.ragflow.tools:knowledge_search_tool'
            ),
            None,
        )

    changes = []
    # Before the capability gate shipped, a tools-only knowledge configuration
    # was valid and enabled by the presence of the provider tool itself. Preserve
    # that provider-neutral behavior when the merge adds the example's
    # ``enabled: false`` gate. Explicit operator values still win.
    if not isinstance(knowledge_base, dict):
        if not has_configured_knowledge_tool:
            return changes
        knowledge_base = data['knowledge_base'] = {'enabled': True}
        changes.append('knowledge_base.enabled set to true (preserved configured knowledge tools)')

    if 'enabled' not in knowledge_base and has_configured_knowledge_tool:
        knowledge_base['enabled'] = True
        changes.append('knowledge_base.enabled set to true (preserved configured knowledge tools)')

    for key in RAGFLOW_PROVIDER_KEYS:
        if key not in knowledge_base:
            continue
        if target is None:
            changes.append(f'knowledge_base.{key} removed (no RAGFlow knowledge_search tool configured)')
        elif key in target:
            changes.append(f'knowledge_base.{key} removed (tools.knowledge_search.{key} preserved)')
        else:
            target[key] = knowledge_base[key]
            changes.append(f'knowledge_base.{key} -> tools.knowledge_search.{key}')
        del knowledge_base[key]
    return changes


MIGRATIONS = {
    1: {
        'description': 'Rename src.* module paths to deerflow.*',
        'replacements': [
            ('src.community.', 'deerflow.community.'),
            ('src.sandbox.', 'deerflow.sandbox.'),
            ('src.models.', 'deerflow.models.'),
            ('src.tools.', 'deerflow.tools.'),
        ],
    },
    46: {
        'description': 'Preserve configured knowledge providers and move RAGFlow settings to the knowledge_search tool',
        'data_transform': migrate_knowledge_provider_settings,
    },
}


def migrate_pii_token_secret(data):
    # token_secret became mandatory whenever pii_redaction is enabled (v47).
    # A v46 deployment that enabled redaction without a secret would fail
    # startup after the upgrade, so generate a random deployment-scoped
    # secret and persist it here; the .bak backup taken below covers the
    # original file.
    pii = data.get('pii_redaction')
    changes = []
    if not isinstance(pii, dict) or not pii.get('enabled'):
        return changes
    secret = pii.get('token_secret')
    if isinstance(secret, str) and secret.strip():
        return changes
    pii['token_secret'] = secrets.token_urlsafe(32)
    changes.append('pii_redaction.token_secret generated (required for enabled redaction; a random value was persisted to config.yaml)')
    return changes


MIGRATIONS[47] = {
    'description': 'Generate a token_secret for deployments with pii_redaction enabled (now mandatory)',
    'data_transform': migrate_pii_token_secret,
}


def migrate_lead_agent_turn_budget(data):
    # v72 adds lead_agent.max_turns (50 in config.example.yaml). An existing
    # installation that customized recursion_limit / max_recursion_limit keeps
    # its raw super-step policy by pinning max_turns to null until an operator
    # opts into the turn budget explicitly.
    #
    # "Customized" is decided by the loader (CUSTOM_RECURSION_LIMITS, set from
    # the probe above), never from this raw text: a quoted "100" or a $VAR
    # reference that resolves to a default is not a customized limit, and the
    # Gateway must not read the file differently after the upgrade. Only the
    # decision uses resolved values; what is written back keeps the references.
    verdict = os.environ.get('CUSTOM_RECURSION_LIMITS')
    if verdict not in ('custom', 'unresolved'):
        return []
    lead_agent = data.get('lead_agent')
    if not isinstance(lead_agent, dict):
        lead_agent = data['lead_agent'] = {}
    if 'max_turns' in lead_agent:
        return []
    lead_agent['max_turns'] = None
    if verdict == 'unresolved':
        return ['lead_agent.max_turns set to null (a variable referenced by recursion_limit or max_recursion_limit is unset here, so the raw limits are kept; set a positive max_turns to opt in)']
    return ['lead_agent.max_turns set to null (preserves custom recursion limits; set a positive max_turns to opt in)']


MIGRATIONS[72] = {
    'description': 'Keep custom recursion limits unchanged until the operator opts into lead_agent.max_turns',
    'data_transform': migrate_lead_agent_turn_budget,
}


def migrate_max_trigger_tokens(data):
    # v73 adds summarization.max_trigger_tokens (160000 in config.example.yaml).
    # A fraction trigger that an operator chose before has no upper limit, and
    # the merge below must not give it one. A type given as $VAR can be a
    # fraction, now or later; null has no effect on the other types.
    summarization = data.get('summarization')
    if not isinstance(summarization, dict) or 'max_trigger_tokens' in summarization:
        return []
    trigger = summarization.get('trigger')
    clauses = trigger if isinstance(trigger, list) else [trigger]
    types = [str(clause.get('type')) for clause in clauses if isinstance(clause, dict)]
    if not any(kind == 'fraction' or kind.startswith('$') for kind in types):
        return []
    summarization['max_trigger_tokens'] = None
    return ['summarization.max_trigger_tokens set to null (keeps the existing trigger; set a number of tokens to limit a fraction)']


MIGRATIONS[73] = {
    'description': 'Keep existing fraction triggers without an upper limit',
    'data_transform': migrate_max_trigger_tokens,
}

# Apply migrations in order for versions (user_version, example_version]
migrated = []
for version in range(user_version + 1, example_version + 1):
    migration = MIGRATIONS.get(version)
    if not migration:
        continue
    desc = migration.get('description', f'Migration to v{version}')
    for old, new in migration.get('replacements', []):
        if old in raw_text:
            raw_text = raw_text.replace(old, new)
            migrated.append(f'{old} -> {new}')

# Re-parse after text migrations
user = yaml.safe_load(raw_text) or {}

# Apply structured migrations to the parsed config.
for version in range(user_version + 1, example_version + 1):
    migration = MIGRATIONS.get(version)
    transform = migration.get('data_transform') if migration else None
    if transform:
        migrated.extend(transform(user))

if migrated:
    print(f'Applied {len(migrated)} migration(s):')
    for m in migrated:
        print(f'  ~ {m}')
    print()

# ── Merge missing fields ─────────────────────────────────────────────────

added = []

def merge(target, source, path=''):
    """Recursively merge source into target, adding missing keys only."""
    for key, value in source.items():
        key_path = f'{path}.{key}' if path else key
        if key not in target:
            target[key] = copy.deepcopy(value)
            added.append(key_path)
        elif isinstance(value, dict) and isinstance(target[key], dict):
            merge(target[key], value, key_path)

merge(user, example)

# Always update config_version
user['config_version'] = example_version

# ── Write ─────────────────────────────────────────────────────────────────

backup = config_path.with_suffix('.yaml.bak')
shutil.copy2(config_path, backup)
print(f'Backed up to {backup.name}')

with open(config_path, 'w', encoding='utf-8') as f:
    yaml.dump(user, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

if added:
    print(f'Added {len(added)} new field(s):')
    for a in added:
        print(f'  + {a}')

if not migrated and not added:
    print('No changes needed (version bumped only).')

print()
print(f'OK config.yaml upgraded to version {example_version}.')
print('  Please review the changes and set any new required values.')
DEERFLOW_UPGRADE_PY
