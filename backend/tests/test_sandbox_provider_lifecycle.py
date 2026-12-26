"""Concurrency regression tests for the sandbox provider singleton lifecycle.

These guard the fix for the unsynchronized check-then-create in
``get_sandbox_provider`` and the unlocked ``reset``/``shutdown``/``set`` paths:
before the lock was added, concurrent cold-start callers could each construct a
separate provider and overwrite the global, and a ``reset``/``shutdown`` racing
a ``get`` could hand a caller ``None`` or a torn-down instance.

Each test resets the process-global singleton on entry and in a ``finally`` on
exit, so tests never leak a provider into one another.
"""

import threading
import time
from unittest.mock import Mock

import pytest

import deerflow.sandbox.sandbox_provider as sandbox_provider
from deerflow.community.boxd_sandbox import BoxdSandboxProvider
from deerflow.community.boxlite import BoxliteProvider
from deerflow.community.e2b_sandbox import E2BSandboxProvider
from deerflow.community.opensandbox import OpenSandboxProvider
from deerflow.community.tenki import TenkiSandboxProvider
from deerflow.community.vefaas_sandbox import VeFaaSSandboxProvider
from deerflow.sandbox.local import LocalSandboxProvider
from deerflow.sandbox.recovery import SandboxFailureEvidence, SandboxInstanceRef, supports_instance_recovery
from deerflow.sandbox.sandbox import Sandbox
from deerflow.sandbox.sandbox_provider import SandboxProvider


@pytest.mark.anyio
@pytest.mark.parametrize("provider_type", [LocalSandboxProvider, BoxdSandboxProvider, BoxliteProvider, E2BSandboxProvider, OpenSandboxProvider, TenkiSandboxProvider, VeFaaSSandboxProvider])
async def test_legacy_provider_explicitly_rejects_instance_api(provider_type):
    provider = provider_type.__new__(provider_type)
    ref = SandboxInstanceRef("sandbox", Mock(spec=Sandbox))
    assert not supports_instance_recovery(provider)
    with pytest.raises(NotImplementedError):
        provider.acquire_instance("thread", user_id="user")
    with pytest.raises(NotImplementedError):
        await provider.acquire_instance_async("thread", user_id="user")
    with pytest.raises(NotImplementedError):
        provider.report_failure(ref, SandboxFailureEvidence.SUSPECT)
    with pytest.raises(NotImplementedError):
        provider.release_instance(ref)


class SlowSandboxProvider(SandboxProvider):
    """Provider whose constructor is slow, to widen the check-then-create gap."""

    instances_created = 0
    instances_lock = threading.Lock()

    def __init__(self) -> None:
        time.sleep(0.05)
        with self.instances_lock:
            type(self).instances_created += 1

    def acquire(self, thread_id: str | None = None) -> str:
        return "sandbox-id"

    def get(self, sandbox_id: str) -> Sandbox | None:
        return None

    def release(self, sandbox_id: str) -> None:
        pass


class ShutdownSandboxProvider(SlowSandboxProvider):
    """Provider that also exposes ``shutdown``/``reset``, to exercise the paths
    that run a provider callback outside ``_provider_lock``.

    Every constructed instance registers itself in ``registry`` so a test can
    assert which instances were later torn down.
    """

    registry: list["ShutdownSandboxProvider"] = []
    registry_lock = threading.Lock()

    def __init__(self) -> None:
        super().__init__()
        self.shutdown_calls = 0
        self.reset_calls = 0
        with self.registry_lock:
            type(self).registry.append(self)

    def shutdown(self) -> None:
        # A non-trivial teardown: the fix runs this outside the lock, so a
        # concurrent get() must not be blocked or torn by it.
        time.sleep(0.02)
        self.shutdown_calls += 1

    def reset(self) -> None:
        self.reset_calls += 1


class _SandboxConfig:
    use = "tests.test_sandbox_provider_lifecycle:SlowSandboxProvider"


class _AppConfig:
    sandbox = _SandboxConfig()


def _patch_provider_resolution(monkeypatch, cls=SlowSandboxProvider) -> None:
    monkeypatch.setattr(sandbox_provider, "get_app_config", lambda: _AppConfig())
    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *args: cls)


def test_get_sandbox_provider_installs_one_singleton_under_concurrent_access(monkeypatch):
    """Eight threads racing on a cold start must all observe the *same* installed
    instance.

    Construction runs outside ``_provider_lock`` (so plugin ``__init__``/import
    never runs under a non-reentrant lock), so racing callers may each build a
    candidate; the contract is that exactly one is installed and every caller
    sees it. The losers are torn down — see
    ``test_losing_cold_start_racer_shuts_down_its_orphan``.
    """
    sandbox_provider.reset_sandbox_provider()
    SlowSandboxProvider.instances_created = 0
    _patch_provider_resolution(monkeypatch)

    n_threads = 8
    providers: list[SandboxProvider] = []
    providers_lock = threading.Lock()
    # Barrier makes all threads enter get_sandbox_provider() at the same moment,
    # so the race is triggered deterministically rather than probabilistically.
    barrier = threading.Barrier(n_threads)

    def get_provider() -> None:
        barrier.wait()
        provider = sandbox_provider.get_sandbox_provider()
        with providers_lock:
            providers.append(provider)

    threads = [threading.Thread(target=get_provider) for _ in range(n_threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    try:
        # Every caller sees the one installed singleton, whichever candidate won.
        assert len({id(provider) for provider in providers}) == 1
        installed = sandbox_provider.get_sandbox_provider()
        assert all(p is installed for p in providers)
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_reset_racing_get_of_live_singleton_never_returns_none_or_torn(monkeypatch):
    """A reset racing concurrent gets of a *live* singleton must never hand back
    ``None`` or a half-built instance: every returned value is a real provider.

    The singleton is populated *before* the barrier so the resetter tears down a
    live instance while the getters read it — the interleaving that the unlocked
    get-read path could turn into a ``None``/torn return.
    """
    sandbox_provider.reset_sandbox_provider()
    SlowSandboxProvider.instances_created = 0
    _patch_provider_resolution(monkeypatch)

    # Populate the singleton up front so the reset races a live instance.
    sandbox_provider.get_sandbox_provider()

    results: list[object] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(5)

    def getter() -> None:
        barrier.wait()
        provider = sandbox_provider.get_sandbox_provider()
        with results_lock:
            results.append(provider)

    def resetter() -> None:
        barrier.wait()
        sandbox_provider.reset_sandbox_provider()

    threads = [threading.Thread(target=getter) for _ in range(4)]
    threads.append(threading.Thread(target=resetter))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    try:
        # Whatever each getter saw — the original singleton or a freshly rebuilt
        # one after the reset — it must be a real provider, never None and never
        # a partially constructed object.
        assert results, "every getter recorded a result"
        assert all(isinstance(p, SlowSandboxProvider) for p in results)
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_shutdown_racing_get_of_live_singleton_never_returns_none_or_torn(monkeypatch):
    """Same guarantee as the reset case, for ``shutdown_sandbox_provider()``.

    Uses a provider with a real (non-trivial) ``shutdown()`` so the teardown
    runs outside the lock while getters read the global concurrently.
    """
    sandbox_provider.reset_sandbox_provider()
    SlowSandboxProvider.instances_created = 0
    _patch_provider_resolution(monkeypatch, cls=ShutdownSandboxProvider)

    sandbox_provider.get_sandbox_provider()  # live singleton before the race

    results: list[object] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(5)

    def getter() -> None:
        barrier.wait()
        provider = sandbox_provider.get_sandbox_provider()
        with results_lock:
            results.append(provider)

    def shutter() -> None:
        barrier.wait()
        sandbox_provider.shutdown_sandbox_provider()

    threads = [threading.Thread(target=getter) for _ in range(4)]
    threads.append(threading.Thread(target=shutter))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    try:
        assert results
        assert all(isinstance(p, ShutdownSandboxProvider) for p in results)
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_set_racing_get_never_returns_none_or_torn(monkeypatch):
    """``set_sandbox_provider()`` racing concurrent gets must never expose a
    ``None`` global: every getter sees a fully constructed provider."""
    sandbox_provider.reset_sandbox_provider()
    SlowSandboxProvider.instances_created = 0
    _patch_provider_resolution(monkeypatch)

    sandbox_provider.get_sandbox_provider()  # live singleton before the race
    injected = SlowSandboxProvider()

    results: list[object] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(5)

    def getter() -> None:
        barrier.wait()
        provider = sandbox_provider.get_sandbox_provider()
        with results_lock:
            results.append(provider)

    def setter() -> None:
        barrier.wait()
        sandbox_provider.set_sandbox_provider(injected)

    threads = [threading.Thread(target=getter) for _ in range(4)]
    threads.append(threading.Thread(target=setter))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    try:
        assert results
        assert all(isinstance(p, SlowSandboxProvider) for p in results)
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_losing_cold_start_racer_shuts_down_its_orphan(monkeypatch):
    """When two cold-start callers race, the loser must shut down the instance it
    built so a side-effectful constructor (idle-checker thread, etc.) does not
    leak — the core consequence in issue #3721.

    With ``ShutdownSandboxProvider`` every constructed-but-discarded instance has
    its ``shutdown()`` invoked, so exactly ``(constructed - 1)`` of them are torn
    down (the single winner is kept).
    """
    sandbox_provider.reset_sandbox_provider()
    ShutdownSandboxProvider.instances_created = 0
    ShutdownSandboxProvider.registry = []
    _patch_provider_resolution(monkeypatch, cls=ShutdownSandboxProvider)

    n_threads = 8
    providers: list[ShutdownSandboxProvider] = []
    providers_lock = threading.Lock()
    barrier = threading.Barrier(n_threads)

    def get_provider() -> None:
        barrier.wait()
        provider = sandbox_provider.get_sandbox_provider()
        with providers_lock:
            providers.append(provider)

    threads = [threading.Thread(target=get_provider) for _ in range(n_threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    try:
        winner = sandbox_provider.get_sandbox_provider()
        # Exactly one instance is installed and returned to every caller.
        assert len({id(p) for p in providers}) == 1
        assert all(p is winner for p in providers)
        # The winner is never torn down...
        assert winner.shutdown_calls == 0
        # ...and every loser that was constructed had shutdown() called on it
        # exactly once.
        losers = [inst for inst in ShutdownSandboxProvider.registry if inst is not winner]
        assert len(losers) == ShutdownSandboxProvider.instances_created - 1
        assert all(inst.shutdown_calls == 1 for inst in losers)
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_failed_shutdown_remains_reachable_with_its_execution_manager():
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider = ShutdownSandboxProvider()
    provider.shutdown = Mock(side_effect=[RuntimeError("cleanup failed"), None])
    sandbox_provider.set_sandbox_provider(provider, factory_path="acme.mod:ShutdownProvider")
    manager = get_sandbox_lease_manager(provider)
    try:
        with pytest.raises(RuntimeError, match="cleanup failed"):
            sandbox_provider.shutdown_sandbox_provider()
        assert sandbox_provider.get_initialized_sandbox_provider() is provider
        assert sandbox_provider.get_initialized_sandbox_provider_with_factory() == (provider, "acme.mod:ShutdownProvider")
        assert get_sandbox_lease_manager(provider) is manager
        sandbox_provider.shutdown_sandbox_provider()
        assert provider.shutdown.call_count == 2
        assert sandbox_provider.get_initialized_sandbox_provider() is None
        assert sandbox_provider.get_initialized_sandbox_provider_with_factory() == (None, None)
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_failed_shutdown_does_not_replace_a_concurrently_installed_provider():
    from deerflow.sandbox.lease import discard_sandbox_lease_manager

    old, replacement = ShutdownSandboxProvider(), ShutdownSandboxProvider()

    def stop():
        sandbox_provider.set_sandbox_provider(replacement, factory_path="acme.mod:ReplacementProvider")
        raise RuntimeError("old cleanup failed")

    old.shutdown = Mock(side_effect=stop)
    sandbox_provider.set_sandbox_provider(old, factory_path="acme.mod:OldProvider")
    try:
        with pytest.raises(RuntimeError, match="old cleanup failed"):
            sandbox_provider.shutdown_sandbox_provider()
        assert sandbox_provider.get_initialized_sandbox_provider() is replacement
        assert sandbox_provider.get_initialized_sandbox_provider_with_factory() == (replacement, "acme.mod:ReplacementProvider")
    finally:
        sandbox_provider.reset_sandbox_provider()
        discard_sandbox_lease_manager(old)


def test_sandbox_shutdown_ownership_nests_and_is_released_on_error():
    """Overlapping hosts keep ownership until the last one exits, even on failure."""
    assert sandbox_provider.host_owns_sandbox_shutdown() is False
    with sandbox_provider.hold_sandbox_shutdown_ownership():
        with pytest.raises(RuntimeError, match="startup failed"):
            with sandbox_provider.hold_sandbox_shutdown_ownership():
                assert sandbox_provider.host_owns_sandbox_shutdown() is True
                raise RuntimeError("startup failed")
        assert sandbox_provider.host_owns_sandbox_shutdown() is True
    assert sandbox_provider.host_owns_sandbox_shutdown() is False


def test_get_sandbox_provider_resolves_local_short_id(monkeypatch):
    sandbox_provider.reset_sandbox_provider()
    monkeypatch.setattr(
        sandbox_provider,
        "get_app_config",
        lambda: type("_Cfg", (), {"sandbox": type("_Sb", (), {"use": "local"})()})(),
    )
    try:
        provider = sandbox_provider.get_sandbox_provider()
        assert isinstance(provider, LocalSandboxProvider)
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_get_sandbox_provider_rejects_unknown_short_id(monkeypatch):
    sandbox_provider.reset_sandbox_provider()
    monkeypatch.setattr(
        sandbox_provider,
        "get_app_config",
        lambda: type("_Cfg", (), {"sandbox": type("_Sb", (), {"use": "does-not-exist"})()})(),
    )
    try:
        with pytest.raises(ValueError, match="Unknown sandbox provider"):
            sandbox_provider.get_sandbox_provider()
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_bind_sandbox_config_reuses_equivalent_specs_and_rejects_conflicts_without_secrets():
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox import (
        SandboxCapabilities,
        SandboxConfigBindingError,
        SandboxProviderDescriptor,
        bind_sandbox_config,
        check_sandbox_config_compatible,
        get_active_sandbox_binding,
    )

    sandbox_provider.reset_sandbox_provider()
    secret_key = "prov-secret-value-xyz"
    secret_env = "env-secret-value-abc"
    candidate_secret = "candidate-secret-999"

    # check_sandbox_config_compatible is pure and does not commit when unbound.
    preview = check_sandbox_config_compatible(SandboxConfig(use="aio"))
    assert preview.provider_id == "aio"
    assert get_active_sandbox_binding() is None

    bound = bind_sandbox_config(
        SandboxConfig(
            use="aio",
            provisioner_api_key=secret_key,
            environment={"TOKEN": secret_env},
        )
    )
    assert get_active_sandbox_binding() == bound
    assert sandbox_provider.get_initialized_sandbox_provider() is None

    # Canonical class path and legacy alias reuse the active binding lazily.
    reused_canonical = bind_sandbox_config(
        SandboxConfig(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            provisioner_api_key=secret_key,
            environment={"TOKEN": secret_env},
        )
    )
    reused_alias = bind_sandbox_config(
        SandboxConfig(
            use="deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider",
            provisioner_api_key=secret_key,
            environment={"TOKEN": secret_env},
        )
    )
    assert reused_canonical is bound
    assert reused_alias is bound
    assert sandbox_provider.get_initialized_sandbox_provider() is None

    # Incompatible provider or differing effective config fails without secrets or mutation.
    for incompatible in (
        SandboxConfig(use="local"),
        SandboxConfig(
            use="aio",
            provisioner_api_key=candidate_secret,
            environment={"TOKEN": candidate_secret},
        ),
    ):
        for fn in (bind_sandbox_config, check_sandbox_config_compatible):
            with pytest.raises(SandboxConfigBindingError) as exc_info:
                fn(incompatible)
            msg = str(exc_info.value)
            assert "aio" in msg
            assert "reset_sandbox_provider()" in msg
            assert secret_key not in msg and secret_env not in msg and candidate_secret not in msg
            assert get_active_sandbox_binding() is bound

    # Custom descriptor with legacy_option_mappings reuses equivalent legacy vs options spellings.
    sandbox_provider.reset_sandbox_provider()
    custom_desc = SandboxProviderDescriptor(
        id="acme-custom",
        display_name="Acme Custom",
        factory="acme.sandbox:CustomProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, False, "none"),
        legacy_option_mappings={"region_name": "region"},
        accepted_option_keys=frozenset({"region"}),
    )
    bound_custom = bind_sandbox_config({"use": "acme-custom", "region_name": "us-east-1"}, descriptor=custom_desc)
    reused_custom = bind_sandbox_config({"use": "acme.sandbox:CustomProvider", "options": {"region": "us-east-1"}}, descriptor=custom_desc)
    assert reused_custom is bound_custom


def test_get_sandbox_provider_uses_bound_spec_across_hot_reload_and_config_resets(monkeypatch):
    from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
    from deerflow.config.sandbox_config import SandboxConfig

    sandbox_provider.reset_sandbox_provider()
    bound = sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:SlowSandboxProvider"))

    # reset_app_config() and set_app_config() must never clear the active sandbox binding.
    reset_app_config()
    assert sandbox_provider.get_active_sandbox_binding() is bound
    set_app_config(AppConfig(sandbox=SandboxConfig(use="local")))
    assert sandbox_provider.get_active_sandbox_binding() is bound

    # Even when get_app_config() now reflects an edited/different config, cold start uses bound A.
    resolved_paths: list[str] = []

    def fake_resolve(path, base_cls):
        resolved_paths.append(path)
        return SlowSandboxProvider

    monkeypatch.setattr(sandbox_provider, "get_app_config", lambda: AppConfig(sandbox=SandboxConfig(use="local")))
    monkeypatch.setattr(sandbox_provider, "resolve_class", fake_resolve)
    try:
        provider = sandbox_provider.get_sandbox_provider()
        assert isinstance(provider, SlowSandboxProvider)
        assert resolved_paths == ["tests.test_sandbox_provider_lifecycle:SlowSandboxProvider"]
        assert sandbox_provider.get_active_sandbox_binding() is bound
    finally:
        reset_app_config()
        sandbox_provider.reset_sandbox_provider()


def test_set_sandbox_provider_clears_binding_and_fast_path_wins_until_reset():
    from deerflow.config.sandbox_config import SandboxConfig

    sandbox_provider.reset_sandbox_provider()
    sandbox_provider.bind_sandbox_config(SandboxConfig(use="local"))
    assert sandbox_provider.get_active_sandbox_binding() is not None

    injected = SlowSandboxProvider()
    sandbox_provider.set_sandbox_provider(injected, factory_path="acme.mod:InjectedProvider")
    assert sandbox_provider.get_active_sandbox_binding() is None

    # A subsequent host bind records the spec, while get_sandbox_provider() keeps returning injected.
    bound_b = sandbox_provider.bind_sandbox_config(SandboxConfig(use="aio"))
    assert sandbox_provider.get_active_sandbox_binding() is bound_b
    assert sandbox_provider.get_sandbox_provider() is injected

    sandbox_provider.reset_sandbox_provider()
    assert sandbox_provider.get_active_sandbox_binding() is None
    assert sandbox_provider.get_initialized_sandbox_provider() is None


@pytest.mark.parametrize("race_mode", ["reset_only", "reset_and_rebind", "reset_and_rebind_orphan_shutdown_fails"])
def test_cold_start_racing_reset_and_incompatible_rebind(monkeypatch, caplog, race_mode):
    from deerflow.config.sandbox_config import SandboxConfig

    sandbox_provider.reset_sandbox_provider()
    sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider"))

    entered = threading.Event()
    release = threading.Event()
    created: list[ShutdownSandboxProvider] = []

    class ParkedProvider(ShutdownSandboxProvider):
        def __init__(self) -> None:
            self.shutdown_calls = 0
            self.reset_calls = 0
            created.append(self)
            entered.set()
            assert release.wait(5.0)

        def shutdown(self) -> None:
            self.shutdown_calls += 1
            if race_mode == "reset_and_rebind_orphan_shutdown_fails":
                raise RuntimeError("orphan cleanup boom")

    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *args: ParkedProvider)

    outcome: dict[str, object] = {}

    def cold_starter() -> None:
        try:
            outcome["provider"] = sandbox_provider.get_sandbox_provider()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=cold_starter)
    worker.start()
    try:
        assert entered.wait(5.0)
        sandbox_provider.reset_sandbox_provider()
        spec_b = None
        if race_mode != "reset_only":
            spec_b = sandbox_provider.bind_sandbox_config(SandboxConfig(use="local"))
        release.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()

        if race_mode == "reset_only":
            assert isinstance(outcome.get("error"), sandbox_provider.SandboxConfigBindingError)
            assert created[0].shutdown_calls == 1
            assert sandbox_provider.get_active_sandbox_binding() is None
            assert sandbox_provider.get_initialized_sandbox_provider() is None
        else:
            assert isinstance(outcome.get("error"), sandbox_provider.SandboxConfigBindingError)
            assert created[0].shutdown_calls == 1
            assert sandbox_provider.get_active_sandbox_binding() is spec_b
            assert sandbox_provider.get_initialized_sandbox_provider() is None
            if race_mode == "reset_and_rebind_orphan_shutdown_fails":
                assert "Failed to shut down losing sandbox provider candidate" in caplog.text
            # Conflict diagnostic must point at active 'local' vs candidate, not a generic rolled-back message.
            assert "local" in str(outcome["error"])
    finally:
        release.set()
        worker.join(timeout=5.0)
        sandbox_provider.reset_sandbox_provider()


def test_shutdown_sandbox_provider_binding_only_and_failed_shutdown_cas_guard(monkeypatch):
    from deerflow.config.sandbox_config import SandboxConfig

    sandbox_provider.reset_sandbox_provider()
    sandbox_provider.bind_sandbox_config(SandboxConfig(use="aio"))
    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *args: pytest.fail("must not allocate provider"))
    sandbox_provider.shutdown_sandbox_provider()
    assert sandbox_provider.get_active_sandbox_binding() is None
    assert sandbox_provider.get_initialized_sandbox_provider() is None

    # Failed shutdown restores both provider AND binding for retry.
    provider = ShutdownSandboxProvider()
    provider.shutdown = Mock(side_effect=[RuntimeError("cleanup failed"), None])
    sandbox_provider.set_sandbox_provider(provider, factory_path="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider")
    spec_a = sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider"))
    with pytest.raises(RuntimeError, match="cleanup failed"):
        sandbox_provider.shutdown_sandbox_provider()
    assert sandbox_provider.get_initialized_sandbox_provider() is provider
    assert sandbox_provider.get_active_sandbox_binding() is spec_a

    # Retry succeeds and clears both.
    sandbox_provider.shutdown_sandbox_provider()
    assert sandbox_provider.get_initialized_sandbox_provider() is None
    assert sandbox_provider.get_active_sandbox_binding() is None

    # Concurrent rebind (even without building a provider) blocks restoring the failed provider/binding.
    old = ShutdownSandboxProvider()
    spec_b_holder: list[object] = []

    def stop_and_rebind() -> None:
        spec_b_holder.append(sandbox_provider.bind_sandbox_config(SandboxConfig(use="local")))
        raise RuntimeError("old cleanup failed")

    old.shutdown = Mock(side_effect=stop_and_rebind)
    sandbox_provider.set_sandbox_provider(old, factory_path="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider")
    sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider"))
    with pytest.raises(RuntimeError, match="old cleanup failed"):
        sandbox_provider.shutdown_sandbox_provider()
    assert sandbox_provider.get_initialized_sandbox_provider() is None
    assert sandbox_provider.get_active_sandbox_binding() is spec_b_holder[0]


def test_extract_bindable_sandbox_config_ignores_spec_mocks_and_accepts_real_configs():
    from unittest.mock import MagicMock

    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig

    spec_app_mock = MagicMock(spec=AppConfig)
    spec_app_mock.sandbox = MagicMock(spec=SandboxConfig)
    assert sandbox_provider.extract_bindable_sandbox_config(spec_app_mock) is None

    # A MagicMock AppConfig carrying a real SandboxConfig still extracts the real SandboxConfig.
    real_sb = SandboxConfig(use="aio")
    spec_app_mock.sandbox = real_sb
    assert sandbox_provider.extract_bindable_sandbox_config(spec_app_mock) is real_sb

    real_app = AppConfig(sandbox=real_sb)
    assert sandbox_provider.extract_bindable_sandbox_config(real_app) is real_app.sandbox


def test_shutdown_prevents_inflight_cold_start_from_resurrecting_binding_and_resets_token_on_failure(monkeypatch):
    from deerflow.config.sandbox_config import SandboxConfig

    sandbox_provider.reset_sandbox_provider()
    sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider"))

    entered = threading.Event()
    release = threading.Event()
    created: list[ShutdownSandboxProvider] = []

    class ParkedProvider(ShutdownSandboxProvider):
        def __init__(self) -> None:
            self.shutdown_calls = 0
            self.reset_calls = 0
            created.append(self)
            entered.set()
            assert release.wait(5.0)

        def shutdown(self) -> None:
            self.shutdown_calls += 1

    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *args: ParkedProvider)

    outcome: dict[str, object] = {}

    def cold_starter() -> None:
        try:
            outcome["provider"] = sandbox_provider.get_sandbox_provider()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=cold_starter)
    worker.start()
    try:
        assert entered.wait(5.0)
        # Binding-only shutdown while cold start is in flight must prevent resurrecting the binding.
        sandbox_provider.shutdown_sandbox_provider()
        assert sandbox_provider.get_active_sandbox_binding() is None
        release.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()

        assert isinstance(outcome.get("error"), sandbox_provider.SandboxConfigBindingError)
        assert len(created) == 1 and created[0].shutdown_calls == 1
        assert sandbox_provider.get_active_sandbox_binding() is None
        assert sandbox_provider.get_initialized_sandbox_provider() is None
    finally:
        release.set()
        worker.join(timeout=5.0)
        sandbox_provider.reset_sandbox_provider()

    # Failed shutdown restores the binding token with rolled_back=False so retry and subsequent lookups stay healthy.
    provider = ShutdownSandboxProvider()
    provider.shutdown = Mock(side_effect=[RuntimeError("close boom"), None])
    sandbox_provider.set_sandbox_provider(provider, factory_path="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider")
    spec = sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider"))
    with pytest.raises(RuntimeError, match="close boom"):
        sandbox_provider.shutdown_sandbox_provider()
    assert sandbox_provider.get_active_sandbox_binding() is spec
    assert sandbox_provider._active_binding_token is not None
    assert sandbox_provider._active_binding_token.rolled_back is False
    sandbox_provider.shutdown_sandbox_provider()
    assert sandbox_provider.get_active_sandbox_binding() is None


def test_losing_cold_start_racer_falls_back_to_reset_when_provider_has_no_shutdown(monkeypatch):
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    sandbox_provider.reset_sandbox_provider()
    sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:SlowSandboxProvider"))

    entered = threading.Event()
    release = threading.Event()
    created: list[object] = []

    class ResetOnlyProvider(SandboxProvider):
        def __init__(self) -> None:
            self.reset_calls = 0
            created.append(self)
            get_sandbox_lease_manager(self)
            entered.set()
            assert release.wait(5.0)

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            return "id"

        def get(self, sandbox_id: str):
            return None

        def release(self, sandbox_id: str) -> None:
            pass

        def reset(self) -> None:
            self.reset_calls += 1

    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *args: ResetOnlyProvider)
    outcome: dict[str, object] = {}

    def cold_starter() -> None:
        try:
            outcome["provider"] = sandbox_provider.get_sandbox_provider()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=cold_starter)
    worker.start()
    try:
        assert entered.wait(5.0)
        sandbox_provider.reset_sandbox_provider()
        sandbox_provider.bind_sandbox_config(SandboxConfig(use="local"))
        release.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()

        assert isinstance(outcome.get("error"), sandbox_provider.SandboxConfigBindingError)
        assert len(created) == 1
        assert created[0].reset_calls == 1
    finally:
        release.set()
        worker.join(timeout=5.0)
        sandbox_provider.reset_sandbox_provider()


@pytest.mark.parametrize("barrier_action", ["shutdown", "rollback", "reset"])
def test_unbound_inflight_cold_start_cannot_resurrect_after_shutdown_or_rollback(monkeypatch, barrier_action):
    """Even when ``get_sandbox_provider()`` started unbound (``bound=None``), a concurrent shutdown, rollback, or reset blocks resurrection."""
    from deerflow.config.sandbox_config import SandboxConfig

    sandbox_provider.reset_sandbox_provider()
    assert sandbox_provider.get_active_sandbox_binding() is None

    entered = threading.Event()
    release = threading.Event()
    created: list[ShutdownSandboxProvider] = []

    class ParkedProvider(ShutdownSandboxProvider):
        def __init__(self) -> None:
            self.shutdown_calls = 0
            self.reset_calls = 0
            created.append(self)
            entered.set()
            assert release.wait(5.0)

        def shutdown(self) -> None:
            self.shutdown_calls += 1

    monkeypatch.setattr(sandbox_provider, "get_app_config", lambda: _AppConfig())
    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *args: ParkedProvider)

    outcome: dict[str, object] = {}

    def cold_starter() -> None:
        try:
            outcome["provider"] = sandbox_provider.get_sandbox_provider()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=cold_starter)
    worker.start()
    try:
        assert entered.wait(5.0)
        if barrier_action == "shutdown":
            sandbox_provider.shutdown_sandbox_provider()
        elif barrier_action == "reset":
            sandbox_provider.reset_sandbox_provider()
        else:
            spec = sandbox_provider.bind_sandbox_config(SandboxConfig(use="local"))
            assert sandbox_provider._rollback_sandbox_binding(spec) is True
        assert sandbox_provider.get_active_sandbox_binding() is None

        release.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()

        assert isinstance(outcome.get("error"), sandbox_provider.SandboxConfigBindingError)
        assert len(created) == 1 and created[0].shutdown_calls == 1
        assert sandbox_provider.get_active_sandbox_binding() is None
        assert sandbox_provider.get_initialized_sandbox_provider() is None
    finally:
        release.set()
        worker.join(timeout=5.0)
        sandbox_provider.reset_sandbox_provider()


def test_failed_shutdown_does_not_restore_provider_after_concurrent_reset():
    """A concurrent ``reset_sandbox_provider()`` during a failing ``shutdown()`` must not be undone by CAS restore."""
    from deerflow.config.sandbox_config import SandboxConfig

    sandbox_provider.reset_sandbox_provider()
    old = ShutdownSandboxProvider()

    def stop_with_concurrent_reset() -> None:
        sandbox_provider.reset_sandbox_provider()
        raise RuntimeError("old shutdown failed")

    old.shutdown = Mock(side_effect=stop_with_concurrent_reset)
    sandbox_provider.set_sandbox_provider(old, factory_path="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider")
    sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider"))

    with pytest.raises(RuntimeError, match="old shutdown failed"):
        sandbox_provider.shutdown_sandbox_provider()

    assert sandbox_provider.get_initialized_sandbox_provider() is None
    assert sandbox_provider.get_active_sandbox_binding() is None


def test_shutdown_sandbox_provider_discards_lease_manager_for_provider_without_shutdown():
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    sandbox_provider.reset_sandbox_provider()
    provider = SlowSandboxProvider()
    assert not hasattr(provider, "shutdown")
    sandbox_provider.set_sandbox_provider(provider)
    manager_before = get_sandbox_lease_manager(provider)

    sandbox_provider.shutdown_sandbox_provider()
    assert sandbox_provider.get_initialized_sandbox_provider() is None
    assert get_sandbox_lease_manager(provider) is not manager_before


def test_cold_start_racing_reset_and_same_config_rebind_returns_winning_provider(monkeypatch):
    """If another thread resets, rebinds the same config, and installs a winner provider while A is in flight, A returns the winner cleanly."""
    from deerflow.config.sandbox_config import SandboxConfig

    sandbox_provider.reset_sandbox_provider()
    sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider"))

    entered = threading.Event()
    release = threading.Event()
    loser_instances: list[ShutdownSandboxProvider] = []
    winner = ShutdownSandboxProvider()

    class ParkedLoser(ShutdownSandboxProvider):
        def __init__(self) -> None:
            self.shutdown_calls = 0
            self.reset_calls = 0
            loser_instances.append(self)
            entered.set()
            assert release.wait(5.0)

        def shutdown(self) -> None:
            self.shutdown_calls += 1

    call_count = 0

    def resolve_sequence(*_args):
        nonlocal call_count
        call_count += 1
        return ParkedLoser if call_count == 1 else (lambda: winner)

    monkeypatch.setattr(sandbox_provider, "resolve_class", resolve_sequence)
    outcome: dict[str, object] = {}

    def cold_starter() -> None:
        try:
            outcome["provider"] = sandbox_provider.get_sandbox_provider()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=cold_starter)
    worker.start()
    try:
        assert entered.wait(5.0)
        sandbox_provider.reset_sandbox_provider()
        sandbox_provider.bind_sandbox_config(SandboxConfig(use="tests.test_sandbox_provider_lifecycle:ShutdownSandboxProvider"))
        assert sandbox_provider.get_sandbox_provider() is winner
        release.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()

        assert "error" not in outcome
        assert outcome["provider"] is winner
        assert len(loser_instances) == 1 and loser_instances[0].shutdown_calls == 1
    finally:
        release.set()
        worker.join(timeout=5.0)
        sandbox_provider.reset_sandbox_provider()


def test_shutdown_unadopted_binding_restores_state_when_reset_only_provider_raises(monkeypatch):
    """A reset-only provider whose ``reset()`` raises must restore binding/provider state for retry."""
    from deerflow.config.sandbox_config import SandboxConfig

    class FailingResetProvider(SandboxProvider):
        def __init__(self) -> None:
            self.attempts = 0

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            return "id"

        def get(self, sandbox_id: str):
            return None

        def release(self, sandbox_id: str) -> None:
            pass

        def reset(self) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("reset boom")

    sandbox_provider.reset_sandbox_provider()
    provider = FailingResetProvider()
    factory_path = "tests.test_sandbox_provider_lifecycle:FailingResetProvider"
    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *args: lambda: provider)
    try:
        spec = sandbox_provider.bind_sandbox_config(SandboxConfig(use=factory_path))
        assert sandbox_provider._get_sandbox_provider_internal(mark_borrowed=False) is provider

        with pytest.raises(RuntimeError, match="reset boom"):
            sandbox_provider._shutdown_unadopted_sandbox_binding(spec)

        assert sandbox_provider.get_active_sandbox_binding() is spec
        assert sandbox_provider.get_initialized_sandbox_provider() is provider
        assert sandbox_provider._active_binding_token is not None
        assert sandbox_provider._active_binding_token.rolled_back is False

        assert sandbox_provider._shutdown_unadopted_sandbox_binding(spec) is True
        assert provider.attempts == 2
        assert sandbox_provider.get_active_sandbox_binding() is None
        assert sandbox_provider.get_initialized_sandbox_provider() is None
    finally:
        sandbox_provider.reset_sandbox_provider()
