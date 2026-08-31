"""Detects Intel hybrid (performance / efficiency) core layout from sysfs.

The kernel never merged the proposed /sys/devices/system/cpu/types interface,
so the dependable signal on Alder Lake and later is the pair of perf PMUs the
hybrid scheduler registers: `cpu_core` for P cores and `cpu_atom` for E cores.
`cpu_capacity` is the fallback, and also covers ARM big.LITTLE.

A container sees the host's real CPUs here, because Docker bind-mounts /sys.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

SYSFS = Path("/sys/devices")

PERFORMANCE = "P"
EFFICIENCY = "E"


def parse_cpulist(text: str) -> set[int]:
    """Parse the kernel's cpulist format, e.g. `0-15,20,24-27`."""
    cpus: set[int] = set()
    for part in text.strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, _, hi = part.partition("-")
            cpus.update(range(int(lo), int(hi) + 1))
        else:
            cpus.add(int(part))
    return cpus


@dataclass
class Topology:
    """Which logical CPUs are performance cores and which are efficiency cores."""

    types: dict[int, str] = field(default_factory=dict)
    p_threads: int = 0
    e_threads: int = 0
    p_cores: int = 0
    e_cores: int = 0

    @property
    def hybrid(self) -> bool:
        return bool(self.p_threads and self.e_threads)

    def label(self, index: int) -> str:
        """`0P` / `2E` on a hybrid CPU, plain `0` / `2` on a uniform one."""
        return f"{index}{self.types[index]}" if index in self.types else str(index)


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _by_pmu(root: Path) -> tuple[set[int], set[int]]:
    p_text = _read(root / "cpu_core" / "cpus")
    e_text = _read(root / "cpu_atom" / "cpus")
    if not p_text or not e_text:
        return set(), set()
    return parse_cpulist(p_text), parse_cpulist(e_text)


def _by_capacity(root: Path) -> tuple[set[int], set[int]]:
    capacities: dict[int, int] = {}
    cpu_dir = root / "system" / "cpu"
    try:
        entries = sorted(cpu_dir.glob("cpu[0-9]*"))
    except OSError:
        return set(), set()

    for entry in entries:
        raw = _read(entry / "cpu_capacity")
        if raw is None:
            continue
        try:
            capacities[int(entry.name[3:])] = int(raw)
        except ValueError:
            continue

    if len(set(capacities.values())) < 2:
        # One capacity value (or none) means a uniform CPU.
        return set(), set()

    fastest = max(capacities.values())
    fast = {i for i, cap in capacities.items() if cap == fastest}
    return fast, set(capacities) - fast


def _physical_cores(root: Path, threads: set[int]) -> int:
    """Collapse SMT siblings, so an 8P/16-thread cluster counts as 8."""
    seen: set[str] = set()
    loose = 0
    for index in threads:
        siblings = _read(root / "system" / "cpu" / f"cpu{index}" / "topology" / "core_cpus_list")
        if siblings:
            seen.add(siblings)
        else:
            loose += 1
    return len(seen) + loose


def detect(root: Path = SYSFS) -> Topology:
    p_set, e_set = _by_pmu(root)
    source = "perf PMU"
    if not (p_set and e_set):
        p_set, e_set = _by_capacity(root)
        source = "cpu_capacity"

    if not (p_set and e_set):
        return Topology()

    topo = Topology(
        types={**{i: PERFORMANCE for i in p_set}, **{i: EFFICIENCY for i in e_set}},
        p_threads=len(p_set),
        e_threads=len(e_set),
        p_cores=_physical_cores(root, p_set),
        e_cores=_physical_cores(root, e_set),
    )
    log.info(
        "hybrid CPU detected via %s: %dP (%d threads) + %dE (%d threads)",
        source, topo.p_cores, topo.p_threads, topo.e_cores, topo.e_threads,
    )
    return topo
