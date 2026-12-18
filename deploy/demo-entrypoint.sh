#!/bin/bash
# Boot the all-in-one demo: Redis -> dummy worker -> gateway (serving the UI).
set -e

# In-container Redis (ephemeral; fine for a stateless demo).
redis-server --daemonize yes --save "" --appendonly no

# Wait until Redis accepts connections so the gateway's startup (which connects
# immediately) never races ahead of it.
until redis-cli ping >/dev/null 2>&1; do sleep 0.2; done

# Dummy-echo worker (the model the stress test + demo submit use) and the gateway
# on the host-provided port (it also serves the UI), both in the background. The
# container exits with whichever stops first, so the host restarts it. Exec-ing
# the gateway instead left a dead worker invisible: /health stayed 200 while
# every /infer timed out.
python -m backend.worker.main &
uvicorn backend.gateway.app:app --host 0.0.0.0 --port "${PORT:-8000}" &

# As PID 1, bash would ignore the host's SIGTERM; pass it on so both drain.
trap 'kill -TERM $(jobs -p) 2>/dev/null; wait' TERM INT
wait -n
