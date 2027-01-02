"""Probe a disposable Gateway with a running interactive Run on a test thread.

The probe queues input, cancels that Run and can launch real model calls.
--begin-drain also stops admission until the Gateway is restarted. Supply the
admin session's access_token and csrf_token cookies via DEERFLOW_ACCESS_TOKEN
and DEERFLOW_CSRF_TOKEN, never as command-line arguments.
In the open control (--expect accepted), resume without a breakpoint can
return its normal no_pending_approval conflict instead of admitting a Run.
"""

import argparse
import json
import os
from urllib.parse import quote
from uuid import uuid4

import httpx


def input_body(mode):
    return {"request_id": uuid4().hex, "mode": mode, "text": "Drain probe"}


def probe(client, args):
    runs = f"/api/threads/{quote(args.thread_id, safe='')}/runs"

    def history():
        return client.get(runs).raise_for_status().json()

    initial = history()
    active = [row for row in initial if row["status"] == "running"]
    if len(active) != 1:
        raise SystemExit("Start one long-running interactive Run on a disposable thread first.")
    run = f"{runs}/{active[0]['run_id']}"
    inputs = f"{run}/inputs"
    seed = client.post(inputs, json=input_body("queue")).raise_for_status().json()
    if args.begin_drain:
        client.post("/api/lifecycle/drain").raise_for_status()
    rejected = args.expect == "rejected"
    ready = client.get("/health/ready")
    ok = ready.status_code == (503 if rejected else 200) and ready.json()["status"] == ("draining" if rejected else "ready")
    print(f"Readiness: {ready.status_code}; initial thread Runs: {len(initial)}")
    print(f"{'Request':42} HTTP  New thread Runs")
    seen = {row["run_id"] for row in initial}

    def check(label, path, **kwargs):
        nonlocal ok
        with client.stream("POST", path, **kwargs) as response:
            status = response.status_code
            if rejected:
                valid = status == 503 and response.headers.get("Retry-After") == "5"
                if valid:
                    response.read()
                    valid = response.json()["detail"]["code"] == "gateway_draining"
            else:
                valid = response.is_success
                if status == 409 and label.endswith(" resume"):
                    response.read()
                    valid = response.json()["detail"]["code"] == "no_pending_approval"
        current = {row["run_id"] for row in history()}
        added = current - seen
        seen.update(current)
        print(f"{label:42} {status:4}  {len(added):+d}", flush=True)
        ok &= valid and (not rejected or not added)

    for mode in ("steer", "queue"):
        check(mode, inputs, json=input_body(mode))
    check("multipart queue", inputs, data={"input": json.dumps(input_body("queue"))}, files={"files": ("probe.txt", b"probe", "text/plain")})
    client.post(f"{run}/cancel?wait=true").raise_for_status()
    check("retry after cancel", f"{inputs}/{seed['id']}/retry")
    for kind, payload in (("input", {"input": {"messages": [{"role": "user", "content": "Reply OK"}]}}), ("resume", {"command": {"resume": "OK"}})):
        payload["multitask_strategy"] = "interrupt"
        for suffix in ("/wait", "/stream", ""):
            check(f"thread runs{suffix} {kind}", runs + suffix, json=payload)
            if suffix:
                check(f"auto runs{suffix} {kind}", "/api/runs" + suffix, json=payload)
                check(f"specified runs{suffix} {kind}", "/api/runs" + suffix, json={**payload, "config": {"configurable": {"thread_id": args.thread_id}}})
    return 0 if ok else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8001")
    parser.add_argument("--thread-id", required=True)
    parser.add_argument("--expect", choices=("accepted", "rejected"), default="rejected")
    parser.add_argument("--begin-drain", action="store_true")
    args = parser.parse_args()
    try:
        cookies = {"access_token": os.environ["DEERFLOW_ACCESS_TOKEN"], "csrf_token": os.environ["DEERFLOW_CSRF_TOKEN"]}
        with httpx.Client(base_url=args.base_url, cookies=cookies, headers={"X-CSRF-Token": cookies["csrf_token"]}, timeout=60, trust_env=False) as client:
            return probe(client, args)
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        raise SystemExit(f"Probe setup or request failed ({type(exc).__name__}); check the session, Gateway and test thread.") from None


if __name__ == "__main__":
    raise SystemExit(main())
