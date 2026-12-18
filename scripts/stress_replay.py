"""Replay the dashboard's x500 stress button (useStressTest.ts) and read the metrics WS.

500 POST /infer, dummy-echo, random-tail payloads, waves of 40 (Promise.all per
wave), 6 connections like a browser's per-host HTTP/1.1 limit. Repeated
back-to-back for DURATION seconds so the 10 s rolling window fills, as in the
dashboard screenshot. Prints one metrics frame per second and a summary.

Usage: python scripts/stress_replay.py http://localhost:8000 25
"""

import asyncio
import json
import random
import sys
import time

import httpx
import websockets

GW = sys.argv[1]
DURATION = float(sys.argv[2]) if len(sys.argv) > 2 else 20.0
SAMPLES = ["Inferno batches requests beautifully under load.", "A stress test of batching."]


async def click_x500(client):
    for i in range(0, 500, 40):
        jobs = [{"model_name": "dummy-echo", "input_type": "text",
                 "payload": f"{random.choice(SAMPLES)} {random.random()}"}
                for _ in range(min(40, 500 - i))]
        await asyncio.gather(*(client.post(f"{GW}/api/v1/infer", json=j) for j in jobs))


async def load(stop):
    clicks = 0
    async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=6)) as c:
        while not stop.is_set():
            await click_x500(c)
            clicks += 1
    return clicks


async def main():
    stop = asyncio.Event()
    frames = []
    async with websockets.connect(GW.replace("http", "ws", 1) + "/api/v1/ws/metrics") as ws:
        await ws.recv()  # cached frame, may predate the run
        task = asyncio.create_task(load(stop))
        t0 = time.monotonic()
        while time.monotonic() - t0 < DURATION:
            d = json.loads(await ws.recv())["data"]
            frames.append(d)
            print(f"t={time.monotonic()-t0:5.1f}s rps={d['requests_per_sec']:6.1f} "
                  f"p50={d['latency_ms']['p50']:.1f} p99={d['latency_ms']['p99']:.1f} "
                  f"depth={d['queue_depth']} max_batch={max(d['recent_batch_sizes'] or [0])}")
        stop.set()
        clicks = await task
    full = frames[10:]  # after the 10 s window has filled
    print(f"clicks={clicks} jobs={clicks*500}")
    if full:
        rps = [f["requests_per_sec"] for f in full]
        p99 = [f["latency_ms"]["p99"] for f in full]
        batch = max(max(f["recent_batch_sizes"] or [0]) for f in full)
        print(f"steady: rps {min(rps)} - {max(rps)} | p99 {min(p99)} - {max(p99)}"
              f" | max batch {batch}")


asyncio.run(main())
