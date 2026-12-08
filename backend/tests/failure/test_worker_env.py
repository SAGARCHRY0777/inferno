"""The failure suite's worker environment must reach the settings it names.

Settings use ``extra="ignore"``, so a misspelt ``INFERNO_*`` variable is dropped
without a word and the worker silently runs on the default. Needs no Redis.
"""

from __future__ import annotations

from backend.core.config import Settings


def test_worker_env_only_sets_real_settings(worker_env) -> None:
    groups = Settings.model_fields
    for name in worker_env:
        if not (name.startswith("INFERNO_") and "__" in name):
            continue
        group, field = name.removeprefix("INFERNO_").lower().split("__", 1)
        assert group in groups, f"{name}: no settings group {group!r}"
        assert field in groups[group].annotation.model_fields, f"{name}: no field {field!r}"
