"""Measure RedisStreamBridge catch-up on a disposable, otherwise idle Redis server."""

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import time
from uuid import uuid4

from redis.asyncio import Redis

from deerflow.runtime.stream_bridge.base import END_SENTINEL, StreamEvent
from deerflow.runtime.stream_bridge.redis import RedisStreamBridge


async def replay(bridge: RedisStreamBridge, cursor: str, events: int) -> None:
    """Consume one replay, verifying every message and the terminal marker."""
    received = 0
    async for item in bridge.subscribe("run", last_event_id=cursor):
        if item is END_SENTINEL:
            if received != events:
                raise AssertionError(f"Expected {events} events, received {received}")
            return
        if not isinstance(item, StreamEvent) or item.event != "messages" or item.data != {"index": received}:
            raise AssertionError(f"Unexpected replay event at index {received}")
        received += 1
    raise AssertionError("Missing END")


def bytes_per_round(before: list[dict], after: list[dict], client_name: str, rounds: int) -> tuple[float | None, float | None]:
    """Count only the warmed subscriber pool, excluding the observer and other clients."""
    start = {row["id"]: row for row in before if row["name"] == client_name}
    end = {row["id"]: row for row in after if row["name"] == client_name}
    if not start or start.keys() != end.keys():
        raise ValueError("Subscriber connections missing or changed during measurement")
    if "tot-net-in" not in next(iter(start.values())):
        return None, None  # Older Redis versions expose only server-wide totals.

    def delta(field: str) -> float:
        return sum(int(end[key][field]) - int(start[key][field]) for key in start) / rounds

    return delta("tot-net-in"), delta("tot-net-out")


async def main_thread_cpu_ms(observer: Redis) -> float:
    """Read cumulative CPU time for the entire Redis main thread."""
    cpu = await observer.info("cpu")
    return 1000 * (cpu["used_cpu_user_main_thread"] + cpu["used_cpu_sys_main_thread"])


async def measure(client: Redis, observer: Redis, prefix: str, url: str, args: argparse.Namespace) -> dict:
    """Time warmed subscriber groups and sample Redis outside the timed loop."""
    bridge = RedisStreamBridge(redis_url=url, client=client, key_prefix=prefix, queue_maxsize=args.events + 1)

    async def catch_up() -> None:
        async with asyncio.timeout(30), asyncio.TaskGroup() as group:
            for _ in range(args.subscribers):
                group.create_task(replay(bridge, cursor, args.events))

    try:
        # The subscriber has already consumed this frame. Its size should not
        # determine the cost of replaying the subsequent small messages.
        await bridge.publish("run", "values", {"text": "x" * args.head_bytes})
        cursor = (await client.xrange(bridge._stream_key("run"), count=1))[0][0]
        for index in range(args.events):
            await bridge.publish("run", "messages", {"index": index})
        await bridge.publish_end("run")
        for _ in range(3):
            await catch_up()

        elapsed_ms = []
        before = await observer.client_list()
        cpu_start = await main_thread_cpu_ms(observer)
        for _ in range(args.rounds):
            start = time.perf_counter_ns()
            await catch_up()
            elapsed_ms.append((time.perf_counter_ns() - start) / 1e6)
        cpu_elapsed = await main_thread_cpu_ms(observer) - cpu_start
        redis_input, redis_output = bytes_per_round(before, await observer.client_list(), prefix, args.rounds)
        return {
            "median_ms": statistics.median(elapsed_ms),
            "samples_ms": elapsed_ms,
            "redis_main_cpu_ms_per_round": cpu_elapsed / args.rounds,
            "redis_output_bytes_per_round": redis_output,
            "redis_input_bytes_per_round": redis_input,
        }
    finally:
        await bridge.cleanup("run")
        await bridge.close()


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=255)
    parser.add_argument("--head-bytes", type=int, default=262144)
    parser.add_argument("--subscribers", type=int, default=1)
    parser.add_argument("--rounds", type=int, default=25)
    args = parser.parse_args()
    if min(args.events, args.subscribers, args.rounds) < 1 or args.head_bytes < 0:
        parser.error("events, subscribers and rounds must be positive; head-bytes cannot be negative")
    url = os.environ.get("DEER_FLOW_TEST_REDIS_URL")
    if not url:
        parser.error("Set DEER_FLOW_TEST_REDIS_URL to a disposable Redis instance")
    revision = (await asyncio.to_thread(subprocess.check_output, ["git", "rev-parse", "HEAD"], text=True)).strip()
    prefix = f"deerflow:bench:{uuid4().hex}"
    async with Redis.from_url(url, decode_responses=True, client_name=prefix) as client, Redis.from_url(url, decode_responses=True) as observer:
        version = (await observer.info("server"))["redis_version"]
        result = await measure(client, observer, prefix, url, args)
    print(json.dumps({"revision": revision, "redis_version": version, **vars(args), **result}))


if __name__ == "__main__":
    asyncio.run(main())
