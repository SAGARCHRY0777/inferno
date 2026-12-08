"""Tests for the wedged-inference watchdog.

The watchdog's real action is ``os._exit``, which would take the test runner
down with it, so the trigger path is verified by monkeypatching ``os._exit`` and
asserting the watchdog would have fired. The no-trigger paths are exercised for
real.
"""

from __future__ import annotations

import threading
import time

import pytest
from pydantic import ValidationError

from backend.core.config import TimeoutSettings
from backend.worker import watchdog as wd


def test_guard_does_not_fire_for_a_fast_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A batch well inside the deadline must never trip the watchdog."""

    fired: list[int] = []
    monkeypatch.setattr(wd.os, "_exit", lambda code: fired.append(code))

    dog = wd.InferenceWatchdog(timeout_s=5.0, worker_id="w-test")
    dog.start()
    try:
        with dog.guard(batch_size=4):
            time.sleep(0.05)
        time.sleep(0.7)  # let at least one poll tick elapse
    finally:
        dog.stop()

    assert fired == []


def test_guard_fires_when_a_batch_overruns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A forward pass past the deadline must end the process."""

    fired: list[int] = []
    done = threading.Event()

    def fake_exit(code: int) -> None:
        fired.append(code)
        done.set()

    monkeypatch.setattr(wd.os, "_exit", fake_exit)

    dog = wd.InferenceWatchdog(timeout_s=0.2, worker_id="w-test")
    dog.start()
    try:
        with dog.guard(batch_size=32):
            # Simulates a wedged C call: we just wait for the watchdog to notice.
            assert done.wait(timeout=5.0), "watchdog did not fire before the deadline"
    finally:
        dog.stop()

    assert fired == [wd.WEDGED_EXIT_CODE]


def test_idle_worker_is_never_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no batch in flight the watchdog must stay silent indefinitely."""

    fired: list[int] = []
    monkeypatch.setattr(wd.os, "_exit", lambda code: fired.append(code))

    dog = wd.InferenceWatchdog(timeout_s=0.2, worker_id="w-test")
    dog.start()
    try:
        time.sleep(1.0)  # several poll intervals with no guard entered
    finally:
        dog.stop()

    assert fired == []


def test_guard_resets_between_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Elapsed time must be measured per batch, not cumulatively."""

    fired: list[int] = []
    monkeypatch.setattr(wd.os, "_exit", lambda code: fired.append(code))

    dog = wd.InferenceWatchdog(timeout_s=1.0, worker_id="w-test")
    dog.start()
    try:
        # Five batches, each well under the deadline but summing past it.
        for _ in range(5):
            with dog.guard(batch_size=1):
                time.sleep(0.3)
    finally:
        dog.stop()

    assert fired == []


def test_reclaim_waits_out_the_watchdog() -> None:
    """A healthy batch may run up to inference_timeout_s; reclaim must wait longer.

    'Idle' in XPENDING is time since delivery, so a reclaim window shorter than
    the watchdog XCLAIMs a slow-but-alive batch and runs it twice.
    """

    t = TimeoutSettings()
    assert t.reclaim_min_idle_ms > t.inference_timeout_s * 1000
    with pytest.raises(ValidationError, match="reclaim_min_idle_ms"):
        TimeoutSettings(reclaim_min_idle_ms=90_000, inference_timeout_s=120)
