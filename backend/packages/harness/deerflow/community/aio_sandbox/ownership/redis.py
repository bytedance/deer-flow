"""Compatibility shim: the redis ownership store now lives in ``deerflow.sandbox.ownership.redis``.

Like the canonical module, importing this shim requires the optional ``redis``
package; it is only imported lazily when ``sandbox.ownership.type == "redis"``.
"""

from redis import Redis as Redis
from redis.cluster import ClusterNode as ClusterNode
from redis.cluster import RedisCluster as RedisCluster
from redis.exceptions import RedisClusterException as RedisClusterException
from redis.exceptions import RedisError as RedisError

from deerflow.config.sandbox_config import parse_cluster_node as parse_cluster_node
from deerflow.config.sandbox_config import validate_cluster_redis_url as validate_cluster_redis_url
from deerflow.sandbox.ownership.base import OwnershipBackendError as OwnershipBackendError
from deerflow.sandbox.ownership.base import RenewOutcome as RenewOutcome
from deerflow.sandbox.ownership.base import SandboxOwnershipStore as SandboxOwnershipStore
from deerflow.sandbox.ownership.redis import RedisOwnershipStore as RedisOwnershipStore
from deerflow.sandbox.ownership.redis import make_ownership_redis_client as make_ownership_redis_client

__all__ = [
    "ClusterNode",
    "OwnershipBackendError",
    "Redis",
    "RedisCluster",
    "RedisClusterException",
    "RedisError",
    "RedisOwnershipStore",
    "RenewOutcome",
    "SandboxOwnershipStore",
    "make_ownership_redis_client",
    "parse_cluster_node",
    "validate_cluster_redis_url",
]
