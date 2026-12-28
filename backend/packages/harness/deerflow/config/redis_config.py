"""Redis topology shared by the stream bridge and sandbox ownership.

Keep this module independent of the optional redis package.
"""

import ipaddress
import re
from typing import Literal, Self
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, Field, model_validator


def parse_cluster_node(address: str) -> tuple[str, int]:
    match = re.fullmatch(r"(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9._-]+):([0-9]{1,5})", address)
    if not match or not 1 <= int(match[2]) <= 65535:
        raise ValueError("redis_cluster_nodes entries must be host:port or [IPv6]:port")
    host = match[1]
    if host.startswith("["):
        host = str(ipaddress.IPv6Address(host[1:-1]))
    return host, int(match[2])


def validate_cluster_redis_url(url: str) -> None:
    seed = urlsplit(url)
    if seed.scheme not in {"redis", "rediss"} or not seed.hostname or seed.port == 0 or seed.fragment:
        raise ValueError("cluster redis_url requires a redis:// or rediss:// seed host")
    options = parse_qs(seed.query, keep_blank_values=True)
    if seed.path not in {"", "/", "/0"} or any(db != "0" for db in options.get("db", [])):
        raise ValueError("Redis Cluster supports database 0 only")
    # redis-py gives URL query parameters precedence over client kwargs.
    if options.keys() & {"decode_responses", "socket_timeout", "socket_connect_timeout", "read_from_replicas", "load_balancing_strategy"}:
        raise ValueError("cluster redis_url cannot override read routing, decoding or socket timeouts")


class RedisTopologyConfig(BaseModel):
    """Both backends can opt into Redis Cluster without changing standalone keys."""

    type: Literal["memory", "redis"] = "memory"
    redis_url: str | None = None
    redis_mode: Literal["standalone", "cluster"] = Field(default="standalone", description="startup-only: Redis topology. Cluster mode requires a Redis seed URL (database 0).")
    redis_cluster_nodes: list[str] = Field(default_factory=list, description="startup-only: Additional Redis Cluster discovery seeds (host:port or [IPv6]:port).")

    @model_validator(mode="after")
    def validate_redis_topology(self) -> Self:
        if self.redis_mode == "cluster":
            if self.type != "redis":
                raise ValueError("redis_mode: cluster requires type: redis")
            if self.redis_url is not None:
                validate_cluster_redis_url(self.redis_url)
            for node in self.redis_cluster_nodes:
                parse_cluster_node(node)
        elif self.redis_cluster_nodes:
            raise ValueError("redis_cluster_nodes requires redis_mode: cluster")
        return self

    @property
    def cluster_nodes(self) -> list[str] | None:
        """An empty list enables cluster discovery from the seed URL alone."""
        return self.redis_cluster_nodes if self.redis_mode == "cluster" else None
