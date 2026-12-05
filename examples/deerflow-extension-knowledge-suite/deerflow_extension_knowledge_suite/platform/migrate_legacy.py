"""One-time conversion of operator backups. Never imported by the runtime plugin."""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import psycopg
import yaml

from .models import OPERATIONS, DatabaseState, Grant, PlatformPolicy, resource_key
from .postgres import RevisionConflict, StorageUnavailable
from .store import Store, _PolicyTree


def _bounded_file(path: Path, limit: int) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Legacy export exceeds the size limit")
    return data


def _browse_ceiling(item: dict) -> dict:
    # Ceiling only: an operator must still grant browse explicitly after migration.
    operations = item.get("operations")
    if isinstance(operations, list):
        return {**item, "operations": list(dict.fromkeys([*operations, "browse"]))}
    return item


def convert(config_path: Path, policy_path: Path, read_key_refs: dict[str, str]) -> DatabaseState:
    config = yaml.safe_load(_bounded_file(config_path, 4 * 1024 * 1024))
    (platform,) = [p["config"] for p in config["plugins"] if p.get("name") == "knowledge-platform"]
    with closing(sqlite3.connect(policy_path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT data FROM platform_policy WHERE id = 1").fetchone()
    if row is None:
        raise ValueError("Legacy policy has no snapshot")
    legacy_policy = json.loads(row[0])
    if "defaults" in legacy_policy:
        legacy_policy["defaults"] = _browse_ceiling(legacy_policy["defaults"])
    for layer in ("connections", "spaces"):
        if layer in legacy_policy:
            legacy_policy[layer] = {key: _browse_ceiling(item) for key, item in legacy_policy[layer].items()}
    policy = PlatformPolicy.model_validate(legacy_policy)
    mapped, previous = [], {}
    for outer in platform["connections"]:
        if outer["provider"] != "weknora" or outer.get("provider_factory", "deerflow_extension_knowledge_management.weknora:WeKnoraManagement") != "deerflow_extension_knowledge_management.weknora:WeKnoraManagement":
            raise ValueError("Only the known legacy WeKnora provider can be migrated")
        connection_id = outer["id"]
        (source,) = [item for item in outer["provider_config"]["connections"] if item["id"] == connection_id]
        mapped.append(
            {
                "id": connection_id,
                "base_url": source["base_url"],
                "tenant_id": source["tenant_id"],
                "api_key_env": source["api_key_env"],
                "read_api_key_env": read_key_refs[connection_id],
                "resources": [_browse_ceiling(item) for item in outer["resources"]],
            }
        )
        for grant in source["grants"]:
            if not set(grant["operations"]) <= OPERATIONS:
                raise ValueError("Unknown operation in a legacy grant")
            for base in grant["knowledge_base_ids"]:
                key = resource_key("weknora", connection_id, base)
                previous.setdefault(key, {}).setdefault(grant["user_id"], set()).update(grant["operations"])
    if set(read_key_refs) != {item["id"] for item in mapped}:
        raise ValueError("Supply one explicit read credential reference per connection")
    initial = DatabaseState.model_validate({"connections": mapped, "policy": policy})
    tree = _PolicyTree(policy, Store._resources(initial))
    grants = []
    for space in policy.spaces:
        state = tree.resolve(space)
        for resource in sorted(state.resources):
            for user_id, operations in sorted(previous.get(resource, {}).items()):
                role = state.members.get(user_id)
                if not role:
                    continue
                if role == "viewer":
                    operations = operations & {"capabilities", "status"}
                if operations:
                    # Migrating an import/status grant must not grant the new browsing privilege.
                    grants.append(Grant(space=space, resource=resource, user_id=user_id, operations=operations))
    return DatabaseState.model_validate({"connections": initial.connections, "policy": policy, "grants": grants})


def apply(dsn: str, incoming: DatabaseState) -> int:
    store = Store(dsn)
    revision, existing = store._snapshot()
    if existing == incoming:
        return revision
    if revision != 0 or existing not in (DatabaseState(), DatabaseState(authorization_mode="tenant_roles")):
        raise RevisionConflict("Target contains existing policy; it was not overwritten")
    return store._save(incoming, revision)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="read-only copy of legacy YAML")
    parser.add_argument("--policy", type=Path, required=True, help="read-only SQLite snapshot")
    parser.add_argument("--read-key-ref", action="append", required=True, metavar="CONNECTION=ENV_NAME")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--target-dsn-env", help="explicit environment name; required for --apply")
    args = parser.parse_args()
    try:
        entries = [item.split("=", 1) for item in args.read_key_ref]
        refs = dict(entries)
        if len(refs) != len(entries):
            raise ValueError("Duplicate read key reference")
        incoming = convert(args.config, args.policy, refs)
        summary = {
            "connections": len(incoming.connections),
            "resources": sum(len(x.resources) for x in incoming.connections),
            "spaces": len(incoming.policy.spaces),
            "grants": len(incoming.grants),
            "browse_grants_added": 0,
        }
        if args.apply:
            if not args.target_dsn_env:
                parser.error("--apply requires --target-dsn-env")
            summary["revision"] = apply(os.environ[args.target_dsn_env], incoming)
        print(json.dumps(summary, sort_keys=True))
    except (LookupError, OSError, TypeError, ValueError, yaml.YAMLError, sqlite3.Error, psycopg.Error, StorageUnavailable, RevisionConflict) as exc:
        print(f"Migration did not apply: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
