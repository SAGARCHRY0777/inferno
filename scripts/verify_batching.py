"""Verify dynamic batching + metrics under concurrency (dummy model, no ML deps).

Usage: python scripts/verify_batching.py [gateway_url]   (default http://127.0.0.1:8000)

Fires N concurrent jobs, collects each result's realized batch_size, then reads
one live snapshot off the metrics WebSocket. Proves batch_size climbs above 1
under load and that the cluster metrics stream works. Exits non-zero if no batch
formed, or if any answer came from the result cache: a cache hit is never
queued, so it proves nothing about batching.
"""

import asyncio
import json
import random
import sys

import httpx
import websockets

GATEWAY = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
BASE = f"{GATEWAY}/api/v1"
WS = GATEWAY.replace("http", "ws", 1)
N = 120


async def one(client: httpx.AsyncClient, i: int) -> dict:
    # random tail: an exact repeat is served from the result cache and never queued
    payload = f"msg-{i} {random.random()}"
    r = await client.post(
        f"{BASE}/infer",
        json={"model_name": "dummy-echo", "input_type": "text", "payload": payload},
    )
    r.raise_for_status()
    ws_url = f"{WS}{r.json()['result_ws']}"
    async with websockets.connect(ws_url) as ws:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
    return msg["data"]


async def metrics_snapshot() -> dict:
    async with websockets.connect(f"{WS}/api/v1/ws/metrics") as ws:
        # The first frame is the hub's cached snapshot, which can predate this
        # run (it printed all zeros); the next one is a fresh ~1 Hz tick.
        await asyncio.wait_for(ws.recv(), timeout=10)
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        return msg["data"]


async def main() -> None:
    async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=200)) as client:
        results = await asyncio.gather(*(one(client, i) for i in range(N)))
    cached = sum(1 for r in results if r.get("cached") or r.get("worker_id") == "cache")
    sizes = [r["batch_size"] for r in results]
    batched = [s for s in sizes if s > 1]
    print(f"jobs={N} cached={cached} max_batch={max(sizes)} avg_batch={sum(sizes)/len(sizes):.1f} "
          f"batched_share={len(batched)/N:.0%}")
    snap = await metrics_snapshot()
    lat = snap["latency_ms"]
    print(
        f"metrics: rps={snap['requests_per_sec']:.1f} "
        f"p50={lat['p50']:.1f} p90={lat['p90']:.1f} p99={lat['p99']:.1f} "
        f"depth={snap['queue_depth']} workers={snap['workers_active']} gpus={len(snap['gpus'])}"
    )
    print("recent_batch_sizes:", snap["recent_batch_sizes"][-15:])
    if cached:
        sys.exit(f"VERIFY FAILED: {cached}/{N} answers came from the result cache, not a batch")
    if max(sizes) <= 1:
        sys.exit("VERIFY FAILED: no batching observed")
    print("VERIFY OK")


if __name__ == "__main__":
    asyncio.run(main())
