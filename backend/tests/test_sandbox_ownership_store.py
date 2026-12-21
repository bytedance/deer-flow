"""Contract tests for the sandbox ownership store (#4206).

The behavioural contract tests are **backend-agnostic**: they run against each
store implementation through the same fixture, so the memory and redis backends
cannot drift apart on the semantics the provider depends on. Redis-specific and
promotion-compatibility tests (shim identity, lazy imports, wire format) sit
alongside them and name their own backend.

Redis coverage is opt-in and self-skipping, mirroring the stream-bridge
integration tier: point at a server with ``DEER_FLOW_TEST_REDIS_URL`` (defaults
to redis://localhost:6379/15 — DB 15 to avoid clobbering real data). There is no
fake-redis tier on purpose — the redis backend's exclusion lives in Lua scripts
that a hand-rolled fake would not execute, so a fake would pin the mock rather
than the script. When no server is reachable these skip and the memory backend
still covers the contract.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack
from unittest.mock import MagicMock

import pytest

from deerflow.config.sandbox_config import SandboxOwnershipConfig
from deerflow.config.stream_bridge_config import StreamBridgeConfig
from deerflow.sandbox.ownership import (
    MemoryOwnershipStore,
    OwnershipBackendError,
    RenewOutcome,
    compute_lease_ttl,
    generate_owner_id,
    make_sandbox_ownership_store,
    resolve_ownership_config,
)

REDIS_TEST_URL = os.environ.get("DEER_FLOW_TEST_REDIS_URL", "redis://localhost:6379/15")


def _redis_available() -> bool:
    try:
        import redis
    except ImportError:
        return False
    try:
        client = redis.Redis.from_url(REDIS_TEST_URL, socket_connect_timeout=0.5)
        try:
            client.ping()
        finally:
            client.close()
        return True
    except Exception:
        return False


requires_redis = pytest.mark.skipif(not _redis_available(), reason=f"Redis not reachable at {REDIS_TEST_URL}")


class _StoreFactory:
    """Builds stores for one backend that all share the same keyspace."""

    def __init__(self, kind: str, ttl_seconds: float = 60.0):
        self.kind = kind
        self.ttl = ttl_seconds
        self._shared_leases: dict = {}
        self._key_prefix = f"deerflow:test:{uuid.uuid4().hex}"
        self._made: list = []

    def make(self, owner_id: str, *, ttl_seconds: float | None = None):
        ttl = self.ttl if ttl_seconds is None else ttl_seconds
        if self.kind == "memory":
            store = MemoryOwnershipStore(owner_id=owner_id, ttl_seconds=ttl)
            # Share one dict so separate store objects model separate instances
            # talking to one backend, as redis clients naturally do.
            store._leases = self._shared_leases
        else:
            from deerflow.sandbox.ownership.redis import RedisOwnershipStore

            store = RedisOwnershipStore(
                owner_id=owner_id,
                redis_url=REDIS_TEST_URL,
                ttl_seconds=ttl,
                key_prefix=self._key_prefix,
            )
        self._made.append(store)
        return store

    def cleanup(self):
        if self.kind == "redis" and self._made:
            client = self._made[0]._redis
            for key in client.scan_iter(f"{self._key_prefix}:*"):
                client.delete(key)
        for store in self._made:
            store.close()


@pytest.fixture(params=["memory", pytest.param("redis", marks=[requires_redis, pytest.mark.integration])])
def stores(request):
    factory = _StoreFactory(request.param)
    try:
        yield factory
    finally:
        factory.cleanup()


# ── The #4206 invariant: a peer cannot claim a live owner's container ─────────


def test_claim_is_exclusive_across_instances(stores):
    a = stores.make("A")
    b = stores.make("B")

    assert a.claim("s1") is True
    assert b.claim("s1") is False, "a peer claimed a container A already owns — #4206"
    assert a.owner("s1") == "A"


def test_failed_claim_does_not_steal_the_lease(stores):
    a = stores.make("A")
    b = stores.make("B")
    a.claim("s1")

    b.claim("s1")

    assert a.owner("s1") == "A"


def test_claim_refreshes_our_own_lease(stores):
    a = stores.make("A")
    assert a.claim("s1") is True
    assert a.claim("s1") is True


def test_claim_succeeds_once_a_lease_expires(stores):
    """The crash path: a dead owner's container must become adoptable."""
    a = stores.make("A", ttl_seconds=0.2)
    b = stores.make("B")
    assert a.claim("s1") is True
    assert b.claim("s1") is False

    time.sleep(0.35)

    assert a.owner("s1") is None
    assert b.claim("s1") is True


# ── take(): ownership transfers when a thread moves instance ─────────────────


def test_take_transfers_ownership_from_a_live_peer(stores):
    a = stores.make("A")
    b = stores.make("B")
    a.claim("s1")

    assert b.take("s1") is True

    assert b.owner("s1") == "B"


def test_take_makes_the_previous_owners_renew_report_lost(stores):
    """How the previous owner learns to stop tracking the container."""
    a = stores.make("A")
    b = stores.make("B")
    a.claim("s1")
    b.take("s1")

    assert a.renew("s1") is RenewOutcome.LOST
    assert b.renew("s1") is RenewOutcome.RENEWED


# ── The destroy window: take() must not overrun a teardown ──────────────────


def test_take_is_refused_while_a_peer_is_destroying(stores):
    """#4206's remaining window: an unconditional take would overwrite a
    destroyer's claim, and the peer's container stop would then land on a
    container this instance had already handed to an agent."""
    a = stores.make("A")
    b = stores.make("B")
    assert a.claim("s1", for_destroy=True) is True

    assert b.take("s1") is False, "took over a container that is being destroyed"


def test_take_is_allowed_once_the_teardown_marker_is_released(stores):
    a = stores.make("A")
    b = stores.make("B")
    a.claim("s1", for_destroy=True)
    a.release("s1")

    assert b.take("s1") is True


def test_a_destroyers_own_claim_is_idempotent(stores):
    a = stores.make("A")
    assert a.claim("s1", for_destroy=True) is True
    assert a.claim("s1", for_destroy=True) is True


def test_claim_for_destroy_is_still_refused_against_a_peer(stores):
    a = stores.make("A")
    b = stores.make("B")
    a.claim("s1")

    assert b.claim("s1", for_destroy=True) is False


def test_a_stale_teardown_marker_expires(stores):
    """A destroyer that dies mid-stop must not block the container forever."""
    a = stores.make("A", ttl_seconds=0.2)
    b = stores.make("B")
    a.claim("s1", for_destroy=True)
    assert b.take("s1") is False

    time.sleep(0.35)

    assert b.take("s1") is True


def test_renew_does_not_keep_a_teardown_alive(stores):
    """A teardown marker is not a normal lease; renewal must not extend it."""
    a = stores.make("A")
    a.claim("s1", for_destroy=True)

    assert a.renew("s1") is RenewOutcome.LOST


# ── renew(): distinguishes lapsed from stolen ───────────────────────────────


def test_renew_reports_lapsed_not_lost_for_an_expired_lease(stores):
    """Collapsing these is what dropped every live sandbox on a Redis restart.

    Nobody took the lease — it is simply gone — so the caller is free to
    re-establish it. Reporting LOST would make the provider evict a container it
    is actively using.
    """
    a = stores.make("A", ttl_seconds=0.2)
    a.claim("s1")

    time.sleep(0.35)

    assert a.renew("s1") is RenewOutcome.LAPSED
    assert a.owner("s1") is None


def test_renew_does_not_reacquire_on_its_own(stores):
    """The caller decides; renew() never silently re-takes."""
    a = stores.make("A", ttl_seconds=0.2)
    a.claim("s1")
    time.sleep(0.35)

    a.renew("s1")

    assert a.owner("s1") is None, "renew() re-acquired a lapsed lease by itself"


def test_renew_extends_the_lease(stores):
    a = stores.make("A", ttl_seconds=0.4)
    b = stores.make("B")
    a.claim("s1")

    for _ in range(3):
        time.sleep(0.15)
        assert a.renew("s1") is RenewOutcome.RENEWED

    assert b.claim("s1") is False, "a renewed lease must keep peers out"


def test_renew_of_unknown_sandbox_is_lapsed(stores):
    a = stores.make("A")
    assert a.renew("never-claimed") is RenewOutcome.LAPSED


# ── release(): only ever drops our own ──────────────────────────────────────


def test_release_frees_the_container_for_a_peer(stores):
    a = stores.make("A")
    b = stores.make("B")
    a.claim("s1")

    a.release("s1")

    assert a.owner("s1") is None
    assert b.claim("s1") is True


def test_release_does_not_clear_a_peers_lease(stores):
    a = stores.make("A")
    b = stores.make("B")
    a.claim("s1")

    b.release("s1")

    assert a.owner("s1") == "A", "B released a lease it does not hold"


def test_release_of_unowned_sandbox_is_a_noop(stores):
    a = stores.make("A")
    a.release("never-claimed")


# ── owner(): read-only ──────────────────────────────────────────────────────


def test_owner_returns_none_when_unowned(stores):
    a = stores.make("A")
    assert a.owner("nobody") is None


def test_owner_does_not_take_ownership(stores):
    """Unlike claim(), a read must leave ownership untouched."""
    a = stores.make("A")
    b = stores.make("B")

    assert b.owner("s1") is None

    assert a.claim("s1") is True, "owner() took the lease as a side effect"


@pytest.mark.parametrize("value", [b"\xff\xfe", 42], ids=["undecodable", "non-text"])
def test_owner_reports_an_unreadable_lease_as_a_backend_error(value):
    """A value that is not a lease must fail closed as ``OwnershipBackendError``.

    Callers treat that error as "unknown ownership, defer this container", and
    reconcile one container at a time. A decode or attribute error escaping
    instead aborts the sweep for every other container.
    """
    from deerflow.sandbox.ownership.redis import RedisOwnershipStore

    client = MagicMock()
    client.get.return_value = value
    store = RedisOwnershipStore(owner_id="A", redis_url="redis://unused", ttl_seconds=60, client=client)

    with pytest.raises(OwnershipBackendError):
        store.owner("s1")


def test_owner_reports_a_decode_error_from_get_as_a_backend_error():
    """With ``decode_responses=True`` redis-py decodes inside ``get()``.

    A corrupt lease then fails before the value handling below is reached; the
    error still has to surface as ``OwnershipBackendError`` so callers fail
    closed instead of letting ``UnicodeDecodeError`` escape.
    """
    from deerflow.sandbox.ownership.redis import RedisOwnershipStore

    client = MagicMock()
    client.get.side_effect = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    store = RedisOwnershipStore(owner_id="A", redis_url="redis://unused", ttl_seconds=60, client=client)

    with pytest.raises(OwnershipBackendError):
        store.owner("s1")


# ── Factory / config ────────────────────────────────────────────────────────


def test_memory_store_declares_it_cannot_see_peers():
    store = make_sandbox_ownership_store(SandboxOwnershipConfig(type="memory"), owner_id="A")
    assert store.supports_cross_process is False


def test_default_config_is_memory():
    store = make_sandbox_ownership_store(None, owner_id="A")
    assert isinstance(store, MemoryOwnershipStore)


def test_unknown_type_raises():
    config = SandboxOwnershipConfig()
    object.__setattr__(config, "type", "bogus")
    with pytest.raises(ValueError, match="Unknown sandbox ownership type"):
        make_sandbox_ownership_store(config, owner_id="A")


def test_cluster_factory_uses_all_seeds_credentials_and_bounded_primary_reads(monkeypatch):
    from redis import RedisCluster
    from redis.cluster import NodesManager
    from redis.connection import SSLConnection
    from redis.exceptions import SlotNotCoveredError

    # Keep redis-py's real URL parsing, TLS setup and node construction.
    # Replace only the two startup network reads (slot map and command table).
    def partial_topology(manager):
        manager.default_node = next(iter(manager.startup_nodes.values()))

    monkeypatch.setattr(NodesManager, "initialize", partial_topology)
    monkeypatch.setattr(RedisCluster, "command", lambda self: {})
    monkeypatch.setenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", "rediss://operator:p%40ss@seed-a:7000/0")
    config = SandboxOwnershipConfig(type="redis", redis_mode="cluster", redis_cluster_nodes=["seed-b:7001", "[::1]:7002"])
    store = make_sandbox_ownership_store(config)
    try:
        client = store._redis
        assert isinstance(client, RedisCluster)
        assert {(n.host, n.port) for n in client.startup_nodes} == {("seed-a", 7000), ("seed-b", 7001), ("::1", 7002)}
        options = client.nodes_manager.connection_kwargs
        assert options["connection_class"] is SSLConnection
        assert (options["username"], options["password"]) == ("operator", "p@ss")
        assert options["decode_responses"] is True
        assert options["socket_timeout"] == options["socket_connect_timeout"] == 5
        assert not client.read_from_replicas
        assert not getattr(client, "load_balancing_strategy", None)
        # Discovery supplied no slots. This SDK exception is outside RedisError.
        with pytest.raises(OwnershipBackendError) as error:
            store.claim("unmapped")
        assert isinstance(error.value.__cause__, SlotNotCoveredError)
        close = MagicMock()
        monkeypatch.setattr(client, "close", close)
    finally:
        store.close()
    close.assert_called_once()


@pytest.mark.parametrize("node", ["", "seed", "seed:0", "seed:65536", "seed:not-a-port", "redis://seed:7000", "user@seed:7000", "::1:7000"])
def test_cluster_seed_must_be_a_host_and_port(node):
    with pytest.raises(ValueError, match="host:port"):
        SandboxOwnershipConfig(type="redis", redis_mode="cluster", redis_cluster_nodes=[node])


@pytest.mark.parametrize(
    "settings",
    [
        {"type": "memory", "redis_mode": "cluster"},
        {"type": "redis", "redis_cluster_nodes": ["seed:7000"]},
        {"type": "redis", "redis_mode": "cluster", "redis_url": "redis://seed/2"},
        {"type": "redis", "redis_mode": "cluster", "redis_url": "redis://seed/0?db=2"},
        {"type": "redis", "redis_mode": "cluster", "redis_url": "unix:///tmp/redis.sock"},
        {"type": "redis", "redis_mode": "cluster", "redis_url": "redis://seed/0?socket_timeout=0"},
        {"type": "redis", "redis_mode": "cluster", "redis_url": "redis://seed/0?read_from_replicas=true"},
    ],
)
def test_invalid_cluster_configuration_is_rejected(settings):
    with pytest.raises(ValueError):
        SandboxOwnershipConfig(**settings)


def test_cluster_requires_an_explicit_seed_url(monkeypatch):
    for variable in ("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", "DEER_FLOW_STREAM_BRIDGE_REDIS_URL", "REDIS_URL"):
        monkeypatch.delenv(variable, raising=False)
    config = SandboxOwnershipConfig(type="redis", redis_mode="cluster")
    with pytest.raises(ValueError, match="seed redis_url"):
        make_sandbox_ownership_store(config)
    monkeypatch.setenv("REDIS_URL", "redis://seed/5")
    with pytest.raises(ValueError, match="database 0"):
        make_sandbox_ownership_store(config)


@pytest.mark.integration
@pytest.mark.skipif(not os.getenv("TEST_REDIS_CLUSTER_URL"), reason="TEST_REDIS_CLUSTER_URL is unset")
def test_ownership_across_two_cluster_primaries():
    from redis import RedisCluster

    seed = os.environ["TEST_REDIS_CLUSTER_URL"]
    prefix = f"deerflow:test:{uuid.uuid4().hex}"
    config = SandboxOwnershipConfig(type="redis", redis_mode="cluster", redis_url=seed, key_prefix=prefix)
    with ExitStack() as stack:
        topology = stack.enter_context(RedisCluster.from_url(seed))
        by_primary = {}
        for index in range(256):
            sandbox_id = str(index)
            primary = topology.get_node_from_key(f"{prefix}:{sandbox_id}")
            by_primary.setdefault(primary.name, sandbox_id)
            if len(by_primary) == 2:
                break
        assert len(by_primary) == 2, "test requires keys on two distinct Redis primaries"
        a = make_sandbox_ownership_store(config, owner_id="A")
        stack.callback(a.close)
        b = make_sandbox_ownership_store(config, owner_id="B")
        stack.callback(b.close)
        for sandbox_id in by_primary.values():
            assert a.claim(sandbox_id)
            assert a.renew(sandbox_id) is RenewOutcome.RENEWED
            assert b.take(sandbox_id)
            assert a.renew(sandbox_id) is RenewOutcome.LOST
            a.release(sandbox_id)
            assert a.owner(sandbox_id) == "B"
            assert b.claim(sandbox_id, for_destroy=True)
            assert not a.take(sandbox_id)
            b.release(sandbox_id)
            assert a.renew(sandbox_id) is RenewOutcome.LAPSED


def test_ttl_derives_from_renewal_interval_not_idle_timeout():
    """The coupling that let leases lapse under idle_timeout: 0 must stay broken."""
    config = SandboxOwnershipConfig(renewal_interval_seconds=30, ttl_multiplier=4)
    assert compute_lease_ttl(config) == 120


def test_ttl_tolerates_missed_renewals():
    """A single slow renewal cycle must not expire a live owner's lease."""
    config = SandboxOwnershipConfig()
    assert compute_lease_ttl(config) > config.renewal_interval_seconds * 2


def test_ttl_multiplier_below_two_is_rejected():
    with pytest.raises(ValueError):
        SandboxOwnershipConfig(ttl_multiplier=1.0)


@pytest.mark.parametrize("field", ["renewal_interval_seconds", "ttl_multiplier"])
@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_lease_timing_rejects_non_finite_values(field, value):
    with pytest.raises(ValueError, match="finite"):
        SandboxOwnershipConfig(**{field: value})


def test_lease_timing_rejects_finite_values_with_infinite_product():
    with pytest.raises(ValueError, match="lease TTL must be finite"):
        SandboxOwnershipConfig(
            renewal_interval_seconds=1e308,
            ttl_multiplier=4.0,
        )


def test_redis_lease_timing_rejects_ttl_above_signed_64_bit_milliseconds():
    ttl_seconds_above_limit = 2**63 / 1000

    with pytest.raises(ValueError, match="signed 64-bit millisecond range"):
        SandboxOwnershipConfig(
            type="redis",
            renewal_interval_seconds=ttl_seconds_above_limit / 4,
            ttl_multiplier=4.0,
        )


def test_redis_lease_timing_rejects_ttl_without_absolute_expiry_headroom():
    ttl_seconds_at_safe_limit = 2**62 / 1000

    with pytest.raises(ValueError, match="absolute-expiry headroom"):
        SandboxOwnershipConfig(
            type="redis",
            renewal_interval_seconds=ttl_seconds_at_safe_limit / 4,
            ttl_multiplier=4.0,
        )


def test_redis_lease_timing_rejects_ttl_below_one_millisecond():
    with pytest.raises(ValueError, match="at least 1 millisecond"):
        SandboxOwnershipConfig(
            type="redis",
            renewal_interval_seconds=0.0004,
            ttl_multiplier=2,
        )


def test_redis_lease_timing_allows_one_millisecond_ttl():
    config = SandboxOwnershipConfig(
        type="redis",
        renewal_interval_seconds=0.0005,
        ttl_multiplier=2,
    )

    assert compute_lease_ttl(config) * 1000 == pytest.approx(1)


def test_redis_lease_timing_allows_operational_ttl():
    config = SandboxOwnershipConfig(
        type="redis",
        renewal_interval_seconds=60 * 60,
        ttl_multiplier=24,
    )

    assert compute_lease_ttl(config) == 24 * 60 * 60


@pytest.mark.parametrize(
    ("renewal_interval_seconds", "expected_ttl_milliseconds"),
    [
        pytest.param(0.0009, 2, id="lower-bound"),
        pytest.param((2**62 - 1024) / 2000, 2**62 - 1024, id="upper-bound"),
    ],
)
def test_redis_store_rounds_validated_ttl_up_near_range_boundaries(renewal_interval_seconds, expected_ttl_milliseconds):
    from deerflow.sandbox.ownership.redis import RedisOwnershipStore

    config = SandboxOwnershipConfig(
        type="redis",
        renewal_interval_seconds=renewal_interval_seconds,
        ttl_multiplier=2,
    )
    ttl_seconds = compute_lease_ttl(config)

    store = RedisOwnershipStore(
        owner_id="A",
        redis_url="redis://unused",
        ttl_seconds=ttl_seconds,
        client=MagicMock(),
    )

    assert store._ttl_ms == expected_ttl_milliseconds
    assert store._ttl_ms >= ttl_seconds * 1000


def test_owner_ids_are_unique_per_instance():
    """Two workers on one host must not share an owner id."""
    assert generate_owner_id() != generate_owner_id()


def test_owner_id_shape_is_hostname_and_hex():
    """The ``hostname:hex`` shape is part of the lease value format peers read."""
    import re
    import socket

    owner_id = generate_owner_id()
    assert re.fullmatch(r".+:[0-9a-f]{32}", owner_id), owner_id
    assert owner_id.startswith(f"{socket.gethostname()}:")


def test_stream_bridge_redis_env_implies_redis_ownership(monkeypatch):
    """A deployment already using redis for the stream bridge is multi-instance.

    Defaulting it to memory ownership would leave #4206 open on exactly the
    deployments that hit it.
    """
    monkeypatch.setenv("DEER_FLOW_STREAM_BRIDGE_REDIS_URL", "redis://somewhere:6379/0")
    resolved = resolve_ownership_config(None)
    assert resolved.type == "redis"
    assert resolved.redis_url == "redis://somewhere:6379/0"


def test_stream_bridge_redis_in_config_yaml_implies_redis_ownership(monkeypatch):
    """The config.yaml-native way of using redis must trigger the inference too.

    The stream bridge's own resolver reads `app_config.stream_bridge` *before*
    the env var, so inferring only from the env var missed every deployment that
    configures the bridge in config.yaml — i.e. exactly the multi-instance
    deployments this inference exists for.
    """
    monkeypatch.delenv("DEER_FLOW_STREAM_BRIDGE_REDIS_URL", raising=False)
    monkeypatch.delenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", raising=False)

    resolved = resolve_ownership_config(None, stream_bridge=StreamBridgeConfig(type="redis", redis_url="redis://in-yaml:6379/0"))

    assert resolved.type == "redis"
    assert resolved.redis_url == "redis://in-yaml:6379/0"


def test_inferred_ownership_uses_stream_bridge_cluster_seeds():
    bridge = StreamBridgeConfig(type="redis", redis_url="redis://seed:7000", redis_mode="cluster", redis_cluster_nodes=["backup:7001"])
    inferred = resolve_ownership_config(None, stream_bridge=bridge)
    assert inferred.redis_url == bridge.redis_url
    assert inferred.cluster_nodes == ["backup:7001"]
    explicit = SandboxOwnershipConfig(type="redis", redis_url="redis://standalone")
    assert resolve_ownership_config(explicit, stream_bridge=bridge) is explicit


def test_dedicated_ownership_url_does_not_inherit_stream_cluster_nodes(monkeypatch):
    monkeypatch.setenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", "redis://ownership:6379/1")
    monkeypatch.setenv("DEER_FLOW_STREAM_BRIDGE_REDIS_URL", "redis://stream:7000")
    bridge = StreamBridgeConfig(type="redis", redis_mode="cluster", redis_cluster_nodes=["backup:7001"])
    inferred = resolve_ownership_config(None, stream_bridge=bridge)
    assert inferred.redis_url == "redis://ownership:6379/1"
    assert inferred.cluster_nodes is None


def test_memory_stream_bridge_does_not_imply_redis_ownership(monkeypatch):
    """The other direction: a single-process bridge must not force redis."""
    monkeypatch.delenv("DEER_FLOW_STREAM_BRIDGE_REDIS_URL", raising=False)
    monkeypatch.delenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", raising=False)

    resolved = resolve_ownership_config(None, stream_bridge=StreamBridgeConfig(type="memory"))

    assert resolved.type == "memory"


def test_explicit_config_wins_over_env(monkeypatch):
    monkeypatch.setenv("DEER_FLOW_STREAM_BRIDGE_REDIS_URL", "redis://somewhere:6379/0")
    resolved = resolve_ownership_config(SandboxOwnershipConfig(type="memory"))
    assert resolved.type == "memory"


def test_no_env_defaults_to_memory(monkeypatch):
    monkeypatch.delenv("DEER_FLOW_STREAM_BRIDGE_REDIS_URL", raising=False)
    monkeypatch.delenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", raising=False)
    assert resolve_ownership_config(None).type == "memory"


# ── Redis-specific: failure surfaces as OwnershipBackendError ───────────────


def test_redis_backend_error_is_wrapped_not_leaked():
    """Callers fail closed on OwnershipBackendError; a raw RedisError would escape that.

    Deliberately **not** marked `integration`/`requires_redis`: it points at a
    dead port, so it needs no server — only the `redis` package, which is pinned
    in the dev group. Gating it on a live Redis would mean the fail-closed
    contract was never exercised in CI, which is the one place it matters.
    """
    from deerflow.sandbox.ownership.redis import RedisOwnershipStore

    store = RedisOwnershipStore(
        owner_id="A",
        redis_url="redis://127.0.0.1:1/0",  # nothing listening
        ttl_seconds=60,
        key_prefix=f"deerflow:test:{uuid.uuid4().hex}",
    )
    with pytest.raises(OwnershipBackendError):
        store.claim("s1")
    with pytest.raises(OwnershipBackendError):
        store.claim("s1", for_destroy=True)
    with pytest.raises(OwnershipBackendError):
        store.take("s1")
    with pytest.raises(OwnershipBackendError):
        store.renew("s1")
    with pytest.raises(OwnershipBackendError):
        store.release("s1")
    with pytest.raises(OwnershipBackendError):
        store.owner("s1")


def test_non_destroy_claim_does_not_unwind_our_own_teardown(stores):
    """A `for_destroy=False` claim must not downgrade our own `del:` marker.

    The stop it marks is already in flight and cannot be recalled, so turning the
    lease back into `own:` would let a `take()` hand out a container that is
    about to die — the #4206 failure, self-inflicted. No caller does this today
    (the non-destroy callers run against an absent or unowned key), but the
    contract has to forbid it rather than rely on that staying true.

    Runs against both backends on purpose: the redis rule lives in Lua and the
    memory rule in Python, so a fix applied to one only would drift silently.
    """
    a = stores.make("A")

    assert a.claim("s1", for_destroy=True) is True
    assert a.claim("s1") is False, "a non-destroy claim unwound our own in-flight teardown"
    # Still a teardown: the marker survived the refused claim intact.
    assert a.renew("s1") is RenewOutcome.LOST
    b = stores.make("B")
    assert b.take("s1") is False, "the teardown marker stopped refusing takes"

    # Refreshing the teardown itself is still allowed — that is the heartbeat.
    assert a.claim("s1", for_destroy=True) is True


def test_concurrent_claims_serialize_to_one_winner(stores):
    """The exclusion must hold under contention, not just in sequence.

    The rest of this suite drives sequential calls, so it pins the predicate and
    not the atomicity the predicate depends on — redis carries it in Lua, the
    memory store in a process lock. Eight instances race for one container; the
    read-modify-write is only atomic if exactly one wins.
    """
    barrier = threading.Barrier(8)
    results = {}
    lock = threading.Lock()

    def contend(name):
        store = stores.make(name)
        barrier.wait(timeout=5)
        won = store.claim("s1")
        with lock:
            results[name] = won

    threads = [threading.Thread(target=contend, args=(f"W{i}",), daemon=True) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive(), "a contending claim never finished"

    winners = [name for name, won in results.items() if won]
    assert len(winners) == 1, f"claim is not atomic under contention: {len(winners)} winners ({winners})"


@pytest.mark.integration
@requires_redis
def test_redis_store_declares_cross_process_support():
    from deerflow.sandbox.ownership.redis import RedisOwnershipStore

    store = RedisOwnershipStore(owner_id="A", redis_url=REDIS_TEST_URL, ttl_seconds=60, key_prefix=f"deerflow:test:{uuid.uuid4().hex}")
    try:
        assert store.supports_cross_process is True
    finally:
        store.close()


# ── Promotion to deerflow.sandbox.ownership (RFC #9270 PR 2a.2) ──────────────
#
# The canonical home is ``deerflow.sandbox.ownership``; the community paths stay
# as thin re-export shims. These tests pin the compatibility guarantees of that
# move: object identity through the shims, lazy redis loading on both paths, and
# the rolling-upgrade wire bytes (keys, values, TTLs, Lua) that old and new
# Gateway versions must agree on while both run against one Redis.


def test_legacy_ownership_paths_reexport_the_canonical_symbols() -> None:
    """Every old path must expose the same objects, not copies.

    A copied class would split ``except OwnershipBackendError`` handlers and
    isinstance checks between providers importing different paths. The redis
    submodule is imported lazily on purpose here: ``redis`` is pinned in the dev
    group, and this suite already imports it at collection time.
    """
    import deerflow.community.aio_sandbox.ownership as legacy
    import deerflow.community.aio_sandbox.ownership.base as legacy_base
    import deerflow.community.aio_sandbox.ownership.factory as legacy_factory
    import deerflow.community.aio_sandbox.ownership.memory as legacy_memory
    import deerflow.sandbox.ownership as canonical
    import deerflow.sandbox.ownership.base as canonical_base
    import deerflow.sandbox.ownership.factory as canonical_factory
    import deerflow.sandbox.ownership.memory as canonical_memory

    assert legacy.__all__ == canonical.__all__
    for name in canonical.__all__:
        assert getattr(legacy, name) is getattr(canonical, name), name
    # The old package bound its submodules as attributes on import; out-of-tree
    # code may use ``ownership.factory.resolve_ownership_redis_url`` after
    # importing only the package.
    assert legacy.base is legacy_base
    assert legacy.factory is legacy_factory
    assert legacy.memory is legacy_memory
    # Importing only the aio_sandbox package must still bind the ownership shim
    # as an attribute, as the provider's old relative import used to do.
    import deerflow.community.aio_sandbox as aio_package

    assert aio_package.ownership is legacy
    for name in legacy_base.__all__:
        assert getattr(legacy_base, name) is getattr(canonical_base, name), name
    for name in legacy_factory.__all__:
        assert getattr(legacy_factory, name) is getattr(canonical_factory, name), name
    for name in legacy_memory.__all__:
        assert getattr(legacy_memory, name) is getattr(canonical_memory, name), name

    from deerflow.community.aio_sandbox.ownership.redis import OwnershipBackendError as LegacyRedisError
    from deerflow.community.aio_sandbox.ownership.redis import RedisOwnershipStore as LegacyRedisStore
    from deerflow.community.aio_sandbox.ownership.redis import RenewOutcome as LegacyRedisOutcome
    from deerflow.community.aio_sandbox.ownership.redis import make_ownership_redis_client as legacy_client_factory
    from deerflow.sandbox.ownership.redis import RedisOwnershipStore as CanonicalRedisStore
    from deerflow.sandbox.ownership.redis import make_ownership_redis_client as canonical_client_factory

    assert LegacyRedisStore is CanonicalRedisStore
    assert legacy_client_factory is canonical_client_factory
    # The old submodules also exposed the contract types they import; out-of-tree
    # code may take the store and the enum from the same module.
    assert LegacyRedisError is canonical_base.OwnershipBackendError
    assert LegacyRedisOutcome is canonical_base.RenewOutcome
    from deerflow.community.aio_sandbox.ownership.memory import RenewOutcome as LegacyMemoryOutcome
    from deerflow.community.aio_sandbox.ownership.memory import SandboxOwnershipStore as LegacyMemoryStoreBase

    assert LegacyMemoryOutcome is canonical_base.RenewOutcome
    assert LegacyMemoryStoreBase is canonical_base.SandboxOwnershipStore
    # The old redis submodule also exposed the client types and URL helpers it
    # imports; out-of-tree code may filter RedisError or annotate with Redis.
    import redis as redis_package
    from redis.cluster import ClusterNode, RedisCluster
    from redis.exceptions import RedisClusterException, RedisError

    import deerflow.community.aio_sandbox.ownership.redis as legacy_redis
    from deerflow.config.sandbox_config import parse_cluster_node, validate_cluster_redis_url

    assert legacy_redis.Redis is redis_package.Redis
    assert legacy_redis.RedisCluster is RedisCluster
    assert legacy_redis.ClusterNode is ClusterNode
    assert legacy_redis.RedisError is RedisError
    assert legacy_redis.RedisClusterException is RedisClusterException
    assert legacy_redis.parse_cluster_node is parse_cluster_node
    assert legacy_redis.validate_cluster_redis_url is validate_cluster_redis_url
    from deerflow.community.aio_sandbox.ownership.factory import SandboxOwnershipConfig as LegacyFactoryConfig
    from deerflow.community.aio_sandbox.ownership.factory import StreamBridgeConfig as LegacyFactoryBridgeConfig

    assert LegacyFactoryConfig is SandboxOwnershipConfig
    assert LegacyFactoryBridgeConfig is StreamBridgeConfig


def test_legacy_ownership_package_binds_redis_after_a_factory_build(monkeypatch) -> None:
    """Building a redis store through the old factory must bind ``ownership.redis``.

    The baseline factory's relative import bound the submodule on the old
    package as a side effect; the canonical factory binds its own package, so
    the shim restores the attribute via PEP 562. Drive the real factory
    with the client constructor replaced at the canonical module boundary.
    """
    import deerflow.community.aio_sandbox.ownership as legacy
    import deerflow.sandbox.ownership.redis as canonical_redis

    # Earlier tests may have imported the legacy redis submodule explicitly,
    # whose package-dict binding shadows __getattr__ for this whole process.
    # Remove it so this test actually exercises the hook, and restore it even
    # if the factory build or an assertion fails.
    shadowing = legacy.__dict__.pop("redis", None)
    try:
        monkeypatch.setattr(canonical_redis, "make_ownership_redis_client", lambda url, nodes: MagicMock())
        store = legacy.make_sandbox_ownership_store(SandboxOwnershipConfig(type="redis"), owner_id="A")
        try:
            assert legacy.redis.RedisOwnershipStore is canonical_redis.RedisOwnershipStore
        finally:
            store.close()
    finally:
        legacy.__dict__.pop("redis", None)
        if shadowing is not None:
            legacy.__dict__["redis"] = shadowing


# Runs in a fresh interpreter: this suite imports redis at collection time
# (_redis_available), so an in-process sys.modules block would be a cached no-op.
# The child resolves deerflow through PYTHONPATH / the editable install (not the
# parent's runtime sys.path); the __file__ assertion below pins it to the same
# tree the suite runs against.
_LAZY_REDIS_PROBE = """
import sys
import warnings

# The shims must stay silent: no DeprecationWarning until the RFC's deprecation
# phase decides otherwise.
warnings.simplefilter("error", DeprecationWarning)

import deerflow

# The child must exercise the same deerflow tree as the parent suite, not an
# editable install of a different checkout.
assert deerflow.__file__ == sys.argv[1], deerflow.__file__

assert "redis" not in sys.modules
sys.modules["redis"] = None  # a None entry makes any redis import raise ImportError

# Importing the sandbox package itself must not pull in the promoted modules.
import deerflow.sandbox

for name in ("deerflow.sandbox.ownership", "deerflow.sandbox.warm_pool"):
    assert name not in sys.modules, name

import deerflow.sandbox.ownership as canonical
import deerflow.sandbox.ownership.factory as canonical_factory
import deerflow.community.aio_sandbox.ownership as legacy
import deerflow.community.aio_sandbox.ownership.factory as legacy_factory

for name in ("deerflow.sandbox.ownership.redis", "deerflow.community.aio_sandbox.ownership.redis"):
    assert name not in sys.modules, name

from deerflow.config.sandbox_config import SandboxOwnershipConfig

store = canonical.make_sandbox_ownership_store(SandboxOwnershipConfig(type="memory"), owner_id="A")
assert store.take("s1") is True
store.close()
assert legacy.make_sandbox_ownership_store is canonical.make_sandbox_ownership_store

# Attribute probes must not load the optional redis SDK: with the canonical
# redis submodule not imported, hasattr/getattr keep the pre-promotion False/None
# semantics on a memory-only install instead of importing (or raising).
assert not hasattr(canonical, "redis")
assert getattr(canonical, "redis", None) is None
assert not hasattr(legacy, "redis")
assert getattr(legacy, "redis", None) is None
for name in ("deerflow.sandbox.ownership.redis", "deerflow.community.aio_sandbox.ownership.redis"):
    assert name not in sys.modules, name

# Once the canonical redis submodule has loaded (as a successful redis store
# build does), both packages expose it as an attribute again. Simulate the
# loaded state without the redis package: a stand-in module in sys.modules plus
# the parent-package binding the import machinery would have produced.
import types

canonical_redis_stub = types.ModuleType("deerflow.sandbox.ownership.redis")
sys.modules["deerflow.sandbox.ownership.redis"] = canonical_redis_stub
canonical.redis = canonical_redis_stub
try:
    assert canonical.redis is canonical_redis_stub
    assert legacy.redis is canonical_redis_stub
    assert hasattr(legacy, "redis")
    assert "redis" in dir(legacy)

    # A sys.modules entry exists before the module body finishes executing.
    # While the canonical module is still initializing, probes must see the
    # pre-import False/None instead of a partially initialized module.
    canonical_redis_stub.__spec__ = types.SimpleNamespace(_initializing=True)
    legacy.__dict__.pop("redis", None)
    canonical.__dict__.pop("redis", None)
    assert not hasattr(legacy, "redis")
    assert getattr(legacy, "redis", None) is None
    # dir() advertises the attribute whenever the submodule is in sys.modules;
    # only attribute access gates on initialization.
    assert "redis" in dir(legacy)
finally:
    del sys.modules["deerflow.sandbox.ownership.redis"]
    canonical.__dict__.pop("redis", None)
    legacy.__dict__.pop("redis", None)
assert not hasattr(legacy, "redis")
assert "redis" not in dir(legacy)

try:
    canonical_factory.make_sandbox_ownership_store(SandboxOwnershipConfig(type="redis"), owner_id="A")
except ImportError as exc:
    assert "redis package is not installed" in str(exc), str(exc)
else:
    raise AssertionError("redis ownership store built without the redis package")

for module in ("deerflow.sandbox.ownership.redis", "deerflow.community.aio_sandbox.ownership.redis"):
    try:
        __import__(module)
    except ImportError as exc:
        # The canonical module raises the friendly install hint; the shim's own
        # top-level redis import fails first under the sys.modules block, which
        # is the same "redis is required here" outcome.
        assert "redis package is not installed" in str(exc) or "None in sys.modules" in str(exc), str(exc)
    else:
        raise AssertionError(module + " imported without the redis package")

import deerflow.sandbox.warm_pool as warm_pool
import deerflow.community.warm_pool_lifecycle as warm_pool_shim

assert warm_pool_shim.WarmPoolLifecycleMixin is warm_pool.WarmPoolLifecycleMixin
print("LAZY-REDIS-OK")
"""


def test_ownership_and_warm_pool_imports_stay_redis_lazy() -> None:
    """Memory-only installs must import both ownership paths without redis.

    CI has no naturally redis-less environment (the dev group pins redis), so
    this subprocess probe is the only guard of the lazy-import invariant.
    """
    import deerflow

    result = subprocess.run([sys.executable, "-c", _LAZY_REDIS_PROBE, deerflow.__file__], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "LAZY-REDIS-OK" in result.stdout


# Second fresh-process probe, WITHOUT the sys.modules sentinel: redis IS
# installed here (the dev group pins it), which is the environment where the
# regression actually loaded the SDK. hasattr/getattr must leave it unloaded.
_INSTALLED_REDIS_PROBE = """
import sys

import deerflow

assert deerflow.__file__ == sys.argv[1], deerflow.__file__
assert "redis" not in sys.modules

import deerflow.community.aio_sandbox.ownership as legacy
import deerflow.sandbox.ownership as canonical
from deerflow.config.sandbox_config import SandboxOwnershipConfig

store = legacy.make_sandbox_ownership_store(SandboxOwnershipConfig(type="memory"), owner_id="A")
assert store.take("s1") is True
store.close()

assert not hasattr(legacy, "redis")
assert getattr(legacy, "redis", None) is None
assert not hasattr(canonical, "redis")
assert getattr(canonical, "redis", None) is None
assert "redis" not in sys.modules
assert "deerflow.sandbox.ownership.redis" not in sys.modules
assert "deerflow.community.aio_sandbox.ownership.redis" not in sys.modules
assert "redis" not in dir(legacy)

# Explicit submodule imports still work with redis installed, and bind the
# legacy shim module on the package (the import machinery shadows the hook).
import deerflow.community.aio_sandbox.ownership.redis as legacy_redis

assert legacy.redis is legacy_redis
assert legacy_redis.RedisOwnershipStore is canonical.redis.RedisOwnershipStore
assert "redis" in sys.modules
assert dir(legacy).count("redis") == 1
print("INSTALLED-REDIS-PROBE-OK")
"""


def test_ownership_attribute_probes_do_not_load_installed_redis() -> None:
    """With redis installed, attribute probes must not import the SDK.

    Complements the sentinel probe above: that one proves the absent-extra
    behavior, this one pins the installed-extra half of the same invariant.
    """
    import deerflow

    result = subprocess.run([sys.executable, "-c", _INSTALLED_REDIS_PROBE, deerflow.__file__], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "INSTALLED-REDIS-PROBE-OK" in result.stdout


# The exact Lua the store registers. These texts are part of the rolling-upgrade
# contract: old and new Gateway versions run against one Redis, so a "harmless"
# rewrite of a script (or of the key/value/TTL formats below) is a wire change.
# Pinning the constants is deliberate — comparing the shim against the canonical
# module alone would be tautological because the shims re-export the same objects.
_GOLDEN_TAKE_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if current ~= false and string.sub(current, 1, 4) == 'del:' then
    return 0
end
redis.call('SET', KEYS[1], 'own:' .. ARGV[1], 'PX', ARGV[2])
return 1
"""

_GOLDEN_CLAIM_SCRIPT = """
local current = redis.call('GET', KEYS[1])
local mine_own = 'own:' .. ARGV[1]
local mine_del = 'del:' .. ARGV[1]
if ARGV[3] == '0' and current == mine_del then
    return 0
end
if current == false or current == mine_own or current == mine_del then
    local value = mine_own
    if ARGV[3] == '1' then
        value = mine_del
    end
    redis.call('SET', KEYS[1], value, 'PX', ARGV[2])
    return 1
end
return 0
"""

_GOLDEN_RENEW_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if current == false then
    return -1
end
if current == 'own:' .. ARGV[1] then
    redis.call('PEXPIRE', KEYS[1], ARGV[2])
    return 1
end
return 0
"""

_GOLDEN_RELEASE_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if current == 'own:' .. ARGV[1] or current == 'del:' .. ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class _RecordingScript:
    """Records the keys/args a store passes to one registered Lua script.

    This records the wire bytes; it does not execute Lua (see the module
    docstring: there is no fake-redis tier on purpose).
    """

    def __init__(self, calls: list, script_text: str):
        self._calls = calls
        self.script_text = script_text

    def __call__(self, *, keys, args):
        self._calls.append((self.script_text, tuple(keys), tuple(args)))
        return 1


class _RecordingRedisClient:
    def __init__(self) -> None:
        self.calls: list = []

    def register_script(self, script: str) -> _RecordingScript:
        return _RecordingScript(self.calls, script)


def test_redis_store_wire_bytes_match_the_rolling_upgrade_contract() -> None:
    """The store→client contract must stay byte-identical across the move.

    Pins the script texts, keys and args (values, TTLs) a store hands to the
    redis client, so a "harmless" rewrite of the Lua or the key/value/TTL
    formats fails here instead of breaking lease interop with old-version
    Gateways mid-rollout. This records the contract above the SDK; the literal
    wire bytes are pinned by the live-Redis interop test below. The golden
    constants, not the shim comparison, carry the regression weight: the shims
    re-export the same objects, so comparing the two paths alone would be
    tautological.
    """
    from deerflow.community.aio_sandbox.ownership.redis import RedisOwnershipStore as LegacyStore
    from deerflow.sandbox.ownership.redis import RedisOwnershipStore as CanonicalStore

    def drive(store_cls) -> list:
        client = _RecordingRedisClient()
        store = store_cls(owner_id="owner-1", redis_url="redis://unused", ttl_seconds=0.0009, client=client)
        assert store._ttl_ms == 1  # ceil to milliseconds, never shorten
        assert store.take("s1") is True
        assert store.claim("s1") is True
        assert store.claim("s1", for_destroy=True) is True
        assert store.renew("s1") is RenewOutcome.RENEWED
        store.release("s1")
        return client.calls

    legacy_calls = drive(LegacyStore)
    canonical_calls = drive(CanonicalStore)
    assert legacy_calls == canonical_calls

    assert canonical_calls == [
        (_GOLDEN_TAKE_SCRIPT, ("deerflow:sandbox:owner:s1",), ("owner-1", 1)),
        (_GOLDEN_CLAIM_SCRIPT, ("deerflow:sandbox:owner:s1",), ("owner-1", 1, "0")),
        (_GOLDEN_CLAIM_SCRIPT, ("deerflow:sandbox:owner:s1",), ("owner-1", 1, "1")),
        (_GOLDEN_RENEW_SCRIPT, ("deerflow:sandbox:owner:s1",), ("owner-1", 1)),
        (_GOLDEN_RELEASE_SCRIPT, ("deerflow:sandbox:owner:s1",), ("owner-1",)),
    ]


def test_redis_store_key_and_value_formats_are_stable() -> None:
    """The key prefix rtrim and the 4-char ``own:``/``del:`` strip are wire format."""
    from deerflow.sandbox.ownership.redis import RedisOwnershipStore

    client = MagicMock()
    store = RedisOwnershipStore(owner_id="A", redis_url="redis://unused", ttl_seconds=60, key_prefix="custom:prefix:", client=client)
    assert store._key("s1") == "custom:prefix:s1"

    client.get.return_value = "own:peer-1"
    assert store.owner("s1") == "peer-1"
    client.get.return_value = "del:peer-1"
    assert store.owner("s1") == "peer-1"


@pytest.mark.integration
@requires_redis
def test_legacy_and_canonical_stores_interoperate_on_one_redis() -> None:
    """Rolling upgrade: leases written through one import path work through the other."""
    from deerflow.community.aio_sandbox.ownership.redis import RedisOwnershipStore as LegacyStore
    from deerflow.sandbox.ownership.redis import RedisOwnershipStore as CanonicalStore

    prefix = f"deerflow:test:{uuid.uuid4().hex}"
    made: list = []
    try:
        legacy = LegacyStore(owner_id="A", redis_url=REDIS_TEST_URL, ttl_seconds=60, key_prefix=prefix)
        made.append(legacy)
        canonical = CanonicalStore(owner_id="B", redis_url=REDIS_TEST_URL, ttl_seconds=60, key_prefix=prefix)
        made.append(canonical)
        assert legacy.claim("s1") is True
        # The raw bytes an old-version Gateway wrote must be exactly the format
        # the new one reads: own:<owner_id> with a millisecond TTL.
        raw = legacy._redis.get(f"{prefix}:s1")
        assert raw == "own:A"
        assert 0 < legacy._redis.pttl(f"{prefix}:s1") <= 60_000

        assert canonical.renew("s1") is RenewOutcome.LOST  # peer's lease, seen cross-path
        assert canonical.take("s1") is True
        assert legacy.renew("s1") is RenewOutcome.LOST
        assert canonical.claim("s1", for_destroy=True) is True
        assert legacy._redis.get(f"{prefix}:s1") == "del:B"  # teardown marker on the wire
        assert legacy.take("s1") is False  # teardown marker refuses cross-path takeover
        canonical.release("s1")
        assert legacy.renew("s1") is RenewOutcome.LAPSED
    finally:
        if made:
            client = made[0]._redis
            try:
                for key in client.scan_iter(f"{prefix}:*"):
                    client.delete(key)
            except Exception:
                pass  # keys carry a 60s TTL; closing the clients must still run
        for store in made:
            store.close()
