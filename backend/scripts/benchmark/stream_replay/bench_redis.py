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


async def measure(client: Redis, url: str, args: argparse.Namespace) -> dict:
    prefix = f"deerflow:bench:{uuid4().hex}"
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
        before = await client.info("stats")
        for _ in range(args.rounds):
            start = time.perf_counter_ns()
            await catch_up()
            elapsed_ms.append((time.perf_counter_ns() - start) / 1e6)
        after = await client.info("stats")
        return {
            "median_ms": statistics.median(elapsed_ms),
            "samples_ms": elapsed_ms,
            "redis_output_bytes_per_round": (after["total_net_output_bytes"] - before["total_net_output_bytes"]) / args.rounds,
            "redis_input_bytes_per_round": (after["total_net_input_bytes"] - before["total_net_input_bytes"]) / args.rounds,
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
    async with Redis.from_url(url, decode_responses=True) as client:
        version = (await client.info("server"))["redis_version"]
        result = await measure(client, url, args)
    print(json.dumps({"revision": revision, "redis_version": version, **vars(args), **result}))


if __name__ == "__main__":
    asyncio.run(main())
