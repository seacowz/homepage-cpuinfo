"""Samples the local CPU and derives a snapshot for the widget."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from pathlib import Path
from typing import Any

from .config import Config
from .fans import Fan, FanReader
from .reader import (
    StaticInfo, TemperatureReader, UsageSampler,
    read_loadavg, read_static, read_uptime,
)
from .topology import Topology, detect

log = logging.getLogger(__name__)


def detect_vendor(model: str | None) -> str:
    text = (model or "").lower()
    if any(k in text for k in ("amd", "ryzen", "epyc", "threadripper", "athlon")):
        return "AMD"
    if any(k in text for k in ("intel", "xeon", "core(tm)", "pentium", "celeron", "atom")):
        return "Intel"
    return "Unknown"


def tidy_model(model: str | None) -> str:
    """Strip the marketing noise both vendors bake into /proc/cpuinfo."""
    if not model:
        return "Unknown CPU"
    text = re.sub(r"\((?:R|TM|r|tm)\)", "", model)
    text = re.sub(r"\b\d+-Core Processor\b", "", text)
    text = re.sub(r"\bCPU\b|\bProcessor\b", "", text)
    text = re.sub(r"@\s*[\d.]+\s*GHz", "", text)
    return re.sub(r"\s{2,}", " ", text).strip(" -") or model


def _round(value: Any, digits: int = 1) -> Any:
    return round(value, digits) if isinstance(value, (int, float)) else None


class Collector:
    """Holds the latest snapshot; a background task keeps it fresh."""

    def __init__(self, config: Config):
        self._cfg = config
        proc, sys = Path(config.proc_root), Path(config.sysfs_root)

        # Everything below is static for the life of the machine.
        self._static: StaticInfo = read_static(proc, sys)
        self._topology: Topology = detect(sys / "devices")
        self._temps = TemperatureReader(self._static, sys)
        self._usage = UsageSampler(proc)
        self._proc = proc

        self._cpu_usage: dict[str, float] = {}
        self._cpu_temps: dict[int, float] = {}
        self._package_temp: float | None = None
        self._loadavg: list[float | None] = [None, None, None]
        self._uptime: float | None = None
        self._updated_at: float = 0.0
        self._history: deque[float] = deque(maxlen=config.history_len)
        self._error: str | None = "starting up"

        self._fan_reader = FanReader(sys, config.fan_source)
        self._fans: list[Fan] = []
        self._fans_updated_at: float = 0.0

        log.info("%s: %d cores / %d threads", self._static.model,
                 self._static.physical_cores, self._static.threads)

    # ---------------------------------------------------------------- runtime

    async def run_forever(self) -> None:
        if self._fan_reader.available:
            asyncio.create_task(self._fan_loop())
        # The first read only primes the counters; utilisation needs a delta.
        await asyncio.to_thread(self._tick)
        while True:
            await asyncio.sleep(self._cfg.interval)
            try:
                await asyncio.to_thread(self._tick)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._error = f"{type(exc).__name__}: {exc}"
                log.error("sample failed: %s", self._error)

    async def _fan_loop(self) -> None:
        while True:
            try:
                # Blocking, and on IPMI it is ~1s, so keep it off the loop.
                self._fans = await asyncio.to_thread(self._fan_reader.read)
                self._fans_updated_at = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("fan sample failed: %s", exc)
            await asyncio.sleep(self._cfg.fan_interval)

    def fan_snapshot(self) -> dict[str, Any]:
        fans = [f for f in self._fans if f.present]
        rpms = [f.rpm for f in fans]
        worst = "ok"
        for fan in fans:
            if fan.status == "critical":
                worst = "critical"
                break
            if fan.status == "warning":
                worst = "warning"

        age = time.time() - self._fans_updated_at if self._fans_updated_at else None
        stale = age is None or age > self._cfg.fan_interval * 3 + 5

        return {
            "status": "error" if not self._fan_reader.available else
                      ("stale" if stale else "ok"),
            "source": self._fan_reader.source,
            "age_seconds": _round(age),
            "fan_count": len(fans),
            # Headers with nothing plugged in are reported but not counted.
            "detected": len(self._fans),
            "health": worst if fans else "unknown",
            "rpm_min": min(rpms) if rpms else None,
            "rpm_max": max(rpms) if rpms else None,
            "rpm_avg": round(sum(rpms) / len(rpms)) if rpms else None,
            "fans_ok": sum(1 for f in fans if f.status == "ok"),
            "fans_warning": sum(1 for f in fans if f.status == "warning"),
            "fans_critical": sum(1 for f in fans if f.status == "critical"),
            "fans": [self._label(f) for f in self._fans],
        }

    def _label(self, fan: Fan) -> dict:
        """Apply any operator-supplied name, keeping the hardware id."""
        row = fan.as_dict()
        row["id"] = fan.name
        row["name"] = self._cfg.fan_labels.get(fan.name, fan.name)
        return row

    def _tick(self) -> None:
        """One sampling pass. Blocking file reads, so run it off the loop."""
        usage = self._usage.sample()
        temps = self._temps.read()

        self._loadavg = read_loadavg(self._proc)
        self._uptime = read_uptime(self._proc)
        self._cpu_temps = temps.per_cpu
        self._package_temp = temps.package

        if not usage:
            # Priming read; counters are stored but there is no delta yet.
            return

        self._cpu_usage = usage
        self._updated_at = time.time()
        self._error = None

        if (overall := usage.get("cpu")) is not None:
            self._history.append(overall)

    # --------------------------------------------------------------- snapshot

    def snapshot(self) -> dict[str, Any]:
        static, topo = self._static, self._topology
        threads = static.threads
        loadavg = self._loadavg

        cores = self._core_rows()
        usages = [c["usage"] for c in cores if c["usage"] is not None]
        temps = [c["temp"] for c in cores if c["temp"] is not None]

        overall = self._cpu_usage.get("cpu")
        hottest = max(cores, key=lambda c: c["temp"] if c["temp"] is not None else -1,
                      default=None)
        busiest = max(cores, key=lambda c: c["usage"] if c["usage"] is not None else -1,
                      default=None)

        age = time.time() - self._updated_at if self._updated_at else None
        history = list(self._history)
        load1 = loadavg[0]

        if not self._updated_at:
            status = "error"
        elif self._error or age > self._cfg.stale_after:
            status = "stale"
        else:
            status = "ok"

        return {
            "status": status,
            "error": self._error,
            "connected": status == "ok",
            "age_seconds": _round(age),

            # Identity
            "model": tidy_model(static.model),
            "model_full": static.model,
            "vendor": detect_vendor(static.model),
            "cores": static.physical_cores,
            "threads": threads,
            "smt": threads > static.physical_cores,

            # Intel hybrid layout, empty on a uniform CPU.
            "hybrid": topo.hybrid,
            "p_cores": topo.p_cores or None,
            "e_cores": topo.e_cores or None,
            "p_threads": topo.p_threads or None,
            "e_threads": topo.e_threads or None,

            # Utilisation
            "usage": _round(overall),
            "usage_max": _round(max(usages)) if usages else None,
            "usage_min": _round(min(usages)) if usages else None,
            "usage_spread": _round(max(usages) - min(usages)) if usages else None,
            "busiest_core": busiest["id"] if busiest and usages else None,
            "cores_busy": sum(1 for u in usages if u >= self._cfg.busy_threshold),
            "cores_idle": sum(1 for u in usages if u < 5),
            "usage_avg_window": _round(sum(history) / len(history)) if history else None,
            "usage_peak_window": _round(max(history)) if history else None,
            "window_seconds": len(history) * self._cfg.interval,

            # Thermals
            "temp": _round(max(temps) if temps else self._package_temp, 0),
            "temp_max": _round(max(temps), 0) if temps else None,
            "temp_min": _round(min(temps), 0) if temps else None,
            "temp_avg": _round(sum(temps) / len(temps), 1) if temps else None,
            "temp_package": _round(self._package_temp, 0),
            "hottest_core": hottest["id"] if hottest and temps else None,
            "temp_sensors": len(temps),
            # AMD mirrors one die sensor onto every core; identical readings
            # mean these are not really per-core.
            "temp_per_core": len(set(temps)) > 1 if temps else False,

            # Load
            "load_1": _round(loadavg[0], 2),
            "load_5": _round(loadavg[1], 2),
            "load_15": _round(loadavg[2], 2),
            "load_pct": _round(load1 / threads * 100) if threads and load1 is not None else None,

            "uptime_seconds": _round(self._uptime, 0),

            "core_detail": cores,
            "history": [round(v, 1) for v in history],
        }

    def _core_rows(self) -> list[dict[str, Any]]:
        rows = []
        for index in range(self._static.threads):
            usage = self._cpu_usage.get(f"cpu{index}")
            temp = self._cpu_temps.get(index)
            rows.append({
                "id": f"cpu{index}",
                "index": index,
                # "0P" / "2E" on hybrid Intel parts, plain "0" / "2" otherwise.
                "label": self._topology.label(index),
                "type": self._topology.types.get(index),
                "usage": _round(usage),
                "temp": _round(temp, 0),
            })
        return rows
