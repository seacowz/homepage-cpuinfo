"""Reads CPU state straight from /proc and /sys. No daemon, no API, no auth.

Three sources, all plain file reads:

  /proc/stat      cumulative jiffies per logical CPU -> utilisation, by delta
  /proc/loadavg   load averages
  /proc/uptime    uptime
  /proc/cpuinfo   the model string, and nothing else worth having
  /sys/class/hwmon  per-core temperatures

Temperature is the only part with real vendor divergence, and it is handled
below: Intel exposes labelled per-core sensors, AMD exposes a handful of
die-level sensors that have to be spread back over the cores.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

PROC = Path("/proc")
SYS = Path("/sys")

CORE_LABEL = re.compile(r"^Core (\d+)$")
PACKAGE_LABEL = re.compile(r"^Package id (\d+)$")
CCD_LABEL = re.compile(r"^Tccd(\d+)$")

# Early Ryzen parts report Tctl with a +20C offset baked in, so Tdie is the
# honest reading. Mirrors the list the TrueNAS middleware keeps.
AMD_PREFER_TDIE = (
    "AMD Ryzen 5 1600X", "AMD Ryzen 7 1700X", "AMD Ryzen 7 1800X",
    "AMD Ryzen 7 2700X", "AMD Ryzen Threadripper 19", "AMD Ryzen Threadripper 29",
)


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    raw = _read(path)
    try:
        return int(raw) if raw is not None else None
    except ValueError:
        return None


# --------------------------------------------------------------------- static


@dataclass
class StaticInfo:
    model: str | None = None
    threads: int = 0
    physical_cores: int = 0
    # logical cpu -> (package id, core id), used to place per-core sensors
    core_of: dict[int, tuple[int, int]] = field(default_factory=dict)


def read_static(proc: Path = PROC, sys: Path = SYS) -> StaticInfo:
    model = None
    for line in (_read(proc / "cpuinfo") or "").splitlines():
        if line.startswith("model name"):
            model = line.partition(":")[2].strip()
            break

    cpu_dir = sys / "devices" / "system" / "cpu"
    core_of: dict[int, tuple[int, int]] = {}
    threads = 0
    for entry in sorted(cpu_dir.glob("cpu[0-9]*")):
        try:
            index = int(entry.name[3:])
        except ValueError:
            continue
        threads += 1
        pkg = _read_int(entry / "topology" / "physical_package_id")
        core = _read_int(entry / "topology" / "core_id")
        if pkg is not None and core is not None:
            core_of[index] = (pkg, core)

    return StaticInfo(
        model=model,
        threads=threads,
        # Unique (package, core) pairs -- collapses SMT siblings.
        physical_cores=len(set(core_of.values())) or threads,
        core_of=core_of,
    )


def read_loadavg(proc: Path = PROC) -> list[float | None]:
    parts = (_read(proc / "loadavg") or "").split()
    out: list[float | None] = []
    for i in range(3):
        try:
            out.append(float(parts[i]))
        except (IndexError, ValueError):
            out.append(None)
    return out


def read_uptime(proc: Path = PROC) -> float | None:
    parts = (_read(proc / "uptime") or "").split()
    try:
        return float(parts[0])
    except (IndexError, ValueError):
        return None


# ---------------------------------------------------------------- utilisation


class UsageSampler:
    """Turns /proc/stat's cumulative counters into percentages.

    The kernel reports jiffies since boot, so a single read says nothing about
    current load -- utilisation is the delta between two reads.
    """

    def __init__(self, proc: Path = PROC):
        self._path = proc / "stat"
        self._previous: dict[str, tuple[int, int]] = {}

    def _snapshot(self) -> dict[str, tuple[int, int]]:
        counters: dict[str, tuple[int, int]] = {}
        for line in (_read(self._path) or "").splitlines():
            if not line.startswith("cpu"):
                break  # the cpu lines are always first
            fields = line.split()
            name = fields[0]
            try:
                values = [int(v) for v in fields[1:]]
            except ValueError:
                continue
            if len(values) < 5:
                continue
            # idle + iowait both count as not-working.
            counters[name] = (sum(values), values[3] + values[4])
        return counters

    def sample(self) -> dict[str, float]:
        """Percentages keyed `cpu` (overall), `cpu0`, `cpu1`, ...

        The first call has no previous reading to diff against and returns {}.
        """
        current = self._snapshot()
        usage: dict[str, float] = {}

        for name, (total, idle) in current.items():
            previous = self._previous.get(name)
            if previous is None:
                continue
            total_delta = total - previous[0]
            idle_delta = idle - previous[1]
            if total_delta <= 0:
                continue
            busy = (total_delta - idle_delta) / total_delta * 100
            usage[name] = min(100.0, max(0.0, busy))

        self._previous = current
        return usage


# --------------------------------------------------------------- temperatures


@dataclass
class Temperatures:
    per_cpu: dict[int, float] = field(default_factory=dict)
    package: float | None = None


class TemperatureReader:
    """Locates the CPU temperature sensors once, then reads them cheaply."""

    def __init__(self, static: StaticInfo, sys: Path = SYS):
        self._static = static
        self._chips = self._find_chips(sys / "class" / "hwmon")
        if self._chips:
            log.info("temperature sensors: %s",
                     ", ".join(f"{name} ({path.name})" for path, name in self._chips))
        else:
            log.warning("no CPU temperature sensors found")

    @staticmethod
    def _find_chips(hwmon_dir: Path) -> list[tuple[Path, str]]:
        chips = []
        try:
            entries = sorted(hwmon_dir.glob("hwmon*"))
        except OSError:
            return []
        for entry in entries:
            name = _read(entry / "name")
            if name in ("coretemp", "k10temp", "zenpower"):
                chips.append((entry, name))
        return chips

    @staticmethod
    def _labelled(chip: Path) -> dict[str, float]:
        """Every `tempN_label` -> its value in degrees C."""
        readings: dict[str, float] = {}
        for label_file in sorted(chip.glob("temp*_label")):
            label = _read(label_file)
            raw = _read_int(chip / label_file.name.replace("_label", "_input"))
            if label and raw is not None:
                readings[label] = raw / 1000
        return readings

    def read(self) -> Temperatures:
        result = Temperatures()
        if not self._chips:
            return result

        for package_index, (chip, name) in enumerate(self._chips):
            readings = self._labelled(chip)
            if name == "coretemp":
                self._apply_intel(result, readings, package_index)
            else:
                self._apply_amd(result, readings, chip)
        return result

    def _apply_intel(self, out: Temperatures, readings: dict[str, float],
                     package_index: int) -> None:
        """coretemp labels sensors `Core N` per package -- map straight through."""
        for label, value in readings.items():
            if (m := PACKAGE_LABEL.match(label)):
                out.package = value if out.package is None else max(out.package, value)
            elif (m := CORE_LABEL.match(label)):
                core_id = int(m.group(1))
                for cpu, (pkg, core) in self._static.core_of.items():
                    # SMT siblings share a physical core, so both get the value.
                    if pkg == package_index and core == core_id:
                        out.per_cpu[cpu] = value

    def _apply_amd(self, out: Temperatures, readings: dict[str, float],
                   chip: Path) -> None:
        """k10temp has no per-core sensors, so spread what it does have.

        Tccd1..N are per-chiplet and get shared across that chiplet's cores;
        Tdie/Tctl are package-wide and get mirrored onto every core. Callers
        can tell the difference: mirrored values are all identical.
        """
        ccds = [v for k, v in sorted(readings.items())
                if CCD_LABEL.match(k) and isinstance(v, (int, float))]
        tdie, tctl = readings.get("Tdie"), readings.get("Tctl")
        model = self._static.model or ""

        out.package = tdie if tdie is not None else tctl

        cores = sorted(set(self._static.core_of.values()))
        if not cores:
            return

        if model.startswith(AMD_PREFER_TDIE) and tdie is not None:
            per_core = [tdie] * len(cores)
        elif ccds and len(cores) % len(ccds) == 0:
            span = len(cores) // len(ccds)
            per_core = [t for t in ccds for _ in range(span)]
        elif tdie is not None:
            per_core = [tdie] * len(cores)
        elif tctl is not None:
            per_core = [tctl] * len(cores)
        elif (t1 := readings.get("temp1")) is not None:
            per_core = [t1] * len(cores)
        else:
            return

        placement = dict(zip(cores, per_core))
        for cpu, core in self._static.core_of.items():
            if core in placement:
                out.per_cpu[cpu] = placement[core]
