"""Configuration, read from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip())
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    interval: int
    history_len: int
    busy_threshold: float
    host: str
    port: int
    stale_after: float
    proc_root: str
    sysfs_root: str
    fan_interval: int
    fan_source: str

    @classmethod
    def from_env(cls) -> "Config":
        # Utilisation is a delta between two reads of /proc/stat, so the
        # interval doubles as the averaging window. Below ~1s the jiffy
        # resolution makes the numbers jumpy.
        interval = max(1, _int("POLL_INTERVAL", 2))

        return cls(
            interval=interval,
            history_len=max(2, _int("HISTORY_LEN", 60)),
            busy_threshold=float(_int("BUSY_THRESHOLD", 80)),
            host=os.environ.get("LISTEN_HOST", "0.0.0.0"),
            port=_int("LISTEN_PORT", 8787),
            # Three missed samples means sampling has stalled.
            stale_after=interval * 3 + 5,
            # Overridable so odd layouts can be tested off-hardware.
            proc_root=os.environ.get("PROC_ROOT", "/proc"),
            sysfs_root=os.environ.get("SYSFS_ROOT", "/sys"),
            # IPMI costs about a second a call, so fans get a slower cadence
            # of their own rather than riding the CPU sampling loop.
            fan_interval=max(2, _int("FAN_INTERVAL", 10)),
            # auto | hwmon | ipmi | off
            fan_source=os.environ.get("FAN_SOURCE", "auto").strip().lower(),
        )
