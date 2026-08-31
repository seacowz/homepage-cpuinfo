"""Fan speeds, from hwmon where possible and IPMI where necessary.

Two very different worlds:

  hwmon   Desktop and prosumer boards expose fan*_input via a Super I/O
          driver (nct6775, it87, ...). Free to read, no privileges.

  IPMI    Server boards hide fans behind the BMC. Reading them means
          shelling out to ipmitool against /dev/ipmi0, which costs ~1s a
          call -- hence the separate, slower sampling interval.

IPMI also reports per-fan thresholds, which matter: a chassis fan idling at
600 RPM is healthy on one header and failing on another.
"""
from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

IPMI_DEVICES = ("/dev/ipmi0", "/dev/ipmi/0", "/dev/ipmidev/0")
IPMI_TIMEOUT = 20
FAN_CHIPS = ("nct6775", "nct6683", "it87", "it8728", "w83627", "dell_smm", "applesmc")


@dataclass
class Fan:
    name: str
    rpm: int | None
    # Below `min_warn` is suspicious, below `min_crit` is a failing fan.
    min_warn: float | None = None
    min_crit: float | None = None
    pwm_percent: int | None = None

    @property
    def present(self) -> bool:
        return self.rpm is not None

    @property
    def status(self) -> str:
        if self.rpm is None:
            return "absent"
        if self.min_crit and self.rpm < self.min_crit:
            return "critical"
        if self.min_warn and self.rpm < self.min_warn:
            return "warning"
        if self.rpm == 0:
            return "critical"
        return "ok"

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "rpm": self.rpm,
            "status": self.status,
            "min_warn": self.min_warn,
            "min_crit": self.min_crit,
            "pwm_percent": self.pwm_percent,
        }


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


# ------------------------------------------------------------------- sources


class HwmonFans:
    """Reads fan*_input from any Super I/O style hwmon chip."""

    def __init__(self, sysfs: Path):
        self._chips: list[Path] = []
        try:
            entries = sorted((sysfs / "class" / "hwmon").glob("hwmon*"))
        except OSError:
            entries = []
        for chip in entries:
            if list(chip.glob("fan*_input")):
                self._chips.append(chip)

    @property
    def available(self) -> bool:
        return bool(self._chips)

    def read(self) -> list[Fan]:
        fans: list[Fan] = []
        for chip in self._chips:
            chip_name = _read(chip / "name") or chip.name
            for source in sorted(chip.glob("fan*_input")):
                stem = source.name[:-len("_input")]          # e.g. "fan1"
                raw = _read(source)
                try:
                    rpm = int(raw) if raw is not None else None
                except ValueError:
                    rpm = None

                label = _read(chip / f"{stem}_label") or f"{chip_name} {stem}"

                # fan*_min is the board's own alarm threshold when set.
                min_warn = None
                if (raw_min := _read(chip / f"{stem}_min")):
                    try:
                        min_warn = float(raw_min) or None
                    except ValueError:
                        pass

                # Matching pwmN, if the chip exposes one (0-255).
                pwm_percent = None
                if (raw_pwm := _read(chip / f"pwm{stem[3:]}")):
                    try:
                        pwm_percent = round(int(raw_pwm) / 255 * 100)
                    except ValueError:
                        pass

                # A stopped fan and an empty header look identical here, so
                # treat 0 on a header with no threshold as "not connected".
                if rpm == 0 and not min_warn:
                    rpm = None

                fans.append(Fan(label, rpm, min_warn=min_warn, pwm_percent=pwm_percent))
        return fans


class IpmiFans:
    """Shells out to ipmitool. Slow, so it gets its own sampling cadence."""

    # e.g. "FAN1 | 1000.000 | RPM | ok | 300.000 | 500.000 | 700.000 | ..."
    ROW = re.compile(r"^\s*(FAN\w*|.*\bFan\b.*?)\s*\|", re.IGNORECASE)

    def __init__(self, binary: str = "ipmitool"):
        self._binary = binary
        self._available: bool | None = None

    @property
    def available(self) -> bool:
        if self._available is None:
            if not any(Path(d).exists() for d in IPMI_DEVICES):
                self._available = False
            else:
                self._available = self._run() is not None
        return self._available

    def _run(self) -> str | None:
        try:
            done = subprocess.run(
                [self._binary, "sensor"],
                capture_output=True, text=True, timeout=IPMI_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("ipmitool failed: %s", exc)
            return None
        if done.returncode != 0:
            log.warning("ipmitool exited %s: %s", done.returncode,
                        done.stderr.strip()[:200])
            return None
        return done.stdout

    @staticmethod
    def _number(text: str) -> float | None:
        text = text.strip()
        if not text or text.lower() in ("na", "n/a"):
            return None
        try:
            return float(text)
        except ValueError:
            return None

    def read(self) -> list[Fan]:
        output = self._run()
        if output is None:
            return []

        fans: list[Fan] = []
        for line in output.splitlines():
            if not self.ROW.match(line):
                continue
            cells = [c.strip() for c in line.split("|")]
            if len(cells) < 4:
                continue

            name, reading, unit = cells[0], cells[1], cells[2]
            if unit and unit.upper() not in ("RPM", ""):
                continue  # a temperature sensor that merely mentions "fan"

            rpm = self._number(reading)
            # Columns 4..9 are lower non-recoverable / critical / non-critical,
            # then the three upper limits.
            lnr = self._number(cells[4]) if len(cells) > 4 else None
            lcr = self._number(cells[5]) if len(cells) > 5 else None
            lnc = self._number(cells[6]) if len(cells) > 6 else None

            fans.append(Fan(
                name=name,
                rpm=int(rpm) if rpm is not None else None,
                min_warn=lnc,
                min_crit=lcr or lnr,
            ))
        return fans


# -------------------------------------------------------------------- facade


class FanReader:
    """Picks a source once, then just reads.

    hwmon is preferred: it is free, while IPMI costs about a second a call.
    """

    def __init__(self, sysfs: Path, source: str = "auto"):
        self.source = "none"
        self._reader = None

        if source in ("auto", "hwmon"):
            hwmon = HwmonFans(sysfs)
            if hwmon.available:
                self._reader, self.source = hwmon, "hwmon"

        if self._reader is None and source in ("auto", "ipmi"):
            ipmi = IpmiFans()
            if ipmi.available:
                self._reader, self.source = ipmi, "ipmi"

        if self._reader is None:
            if source == "off":
                self.source = "off"
            log.info("no fan sensors available (source=%s)", source)
        else:
            log.info("fan source: %s", self.source)

    @property
    def available(self) -> bool:
        return self._reader is not None

    def read(self) -> list[Fan]:
        if self._reader is None:
            return []
        try:
            return self._reader.read()
        except Exception as exc:
            log.warning("fan read failed: %s", exc)
            return []
