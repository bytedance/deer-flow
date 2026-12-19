"""Compatibility shim: the ownership stores now live in ``deerflow.sandbox.ownership``."""

# NOTE: like the canonical package, this shim MUST NOT import ``.redis`` eagerly.
# ``redis`` is an optional extra; importing this package (or ``.factory``) in a
# memory-only install must succeed without importing ``redis``.

from deerflow.sandbox.ownership import MemoryOwnershipStore as MemoryOwnershipStore
from deerflow.sandbox.ownership import OwnershipBackendError as OwnershipBackendError
from deerflow.sandbox.ownership import RenewOutcome as RenewOutcome
from deerflow.sandbox.ownership import SandboxOwnershipStore as SandboxOwnershipStore
from deerflow.sandbox.ownership import compute_lease_ttl as compute_lease_ttl
from deerflow.sandbox.ownership import generate_owner_id as generate_owner_id
from deerflow.sandbox.ownership import make_sandbox_ownership_store as make_sandbox_ownership_store
from deerflow.sandbox.ownership import resolve_ownership_config as resolve_ownership_config

# Keep the submodule attributes the old package exposed (``ownership.factory``
# etc.): importing a submodule binds it on the package, and out-of-tree code
# may rely on attribute access after importing the package. ``redis`` stays out
# of this list for the lazy-import invariant above.
from . import base as base
from . import factory as factory
from . import memory as memory


def __getattr__(name: str):
    # The old factory's relative import bound ``.redis`` on this package when a
    # redis store was built; the canonical factory now binds its own package
    # instead. Restore the attribute (PEP 562) only once the canonical redis
    # submodule has fully loaded: attribute probes such as
    # ``hasattr(ownership, "redis")`` must keep returning False on a memory-only
    # install instead of loading the optional redis SDK (or raising
    # ModuleNotFoundError). Explicit ``import ...ownership.redis`` still works
    # through the import machinery, which does not go through ``__getattr__``.
    #
    # Two module identities are possible and both are baseline-compatible on
    # the public surface: this hook returns the canonical module, while an
    # explicit legacy submodule import binds the shim module on the package
    # (shadowing the hook). The shim re-exports every public symbol; module
    # identity, dunder metadata (__name__, __file__, __spec__) and private
    # names differ between the two.
    if name == "redis":
        import sys

        canonical = sys.modules.get("deerflow.sandbox.ownership.redis")
        # A sys.modules entry appears before the module body finishes executing;
        # returning it mid-import would expose a partially initialized module to
        # a concurrent probe. Treat "still initializing" as absent, matching the
        # False that probes saw before the first redis import completed.
        if canonical is not None and not getattr(getattr(canonical, "__spec__", None), "_initializing", False):
            # Re-check the entry after reading the flag: a failed import removes
            # the sys.modules entry before clearing _initializing, and this
            # narrows the lock-free window in which that interleaving could
            # return the failed module. A microsecond-scale residue remains,
            # inherent to probing without the import lock.
            if sys.modules.get("deerflow.sandbox.ownership.redis") is canonical:
                return canonical
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    # Advertise ``redis`` whenever the canonical submodule is in sys.modules,
    # even while attribute access still gates on initialization (a documented,
    # deliberate divergence). Check the snapshot, not a second globals() read,
    # so a concurrent dict change cannot duplicate or drop the entry.
    import sys

    names = list(globals())
    if "redis" not in names and "deerflow.sandbox.ownership.redis" in sys.modules:
        names.append("redis")
    return sorted(names)


__all__ = [
    "MemoryOwnershipStore",
    "OwnershipBackendError",
    "RenewOutcome",
    "SandboxOwnershipStore",
    "compute_lease_ttl",
    "generate_owner_id",
    "make_sandbox_ownership_store",
    "resolve_ownership_config",
]
