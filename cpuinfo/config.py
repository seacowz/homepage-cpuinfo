"""Configuration, read from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass


def _labels(name: str) -> dict:
    """Parse `NAME=Label,NAME2=Label2` into a mapping."""
    out = {}
    for pair in os.environ.get(name, "").split(","):
        key, sep, value = pair.partition("=")
        if sep and key.strip() and value.strip():
            out[key.strip()] = value.strip()
    return out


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
    fan_labels: dict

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
            # IPMI reports every fan as "Fan Device" with no indication of
            # what it cools, so let the operator name them:
            #   FAN_LABELS="FAN1=CPU,FAN3=Front,FAN4=Rear"
            fan_labels=_labels("FAN_LABELS"),
        )
