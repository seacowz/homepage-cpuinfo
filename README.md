# CPU Info

Per-core CPU and chassis fan widgets for [Homepage](https://gethomepage.dev),
built for TrueNAS but working on any Linux host.

```
 7%   Intel Xeon E3-1240L v5              INTEL
      4 cores / 8 threads · SMT
      ▁▂▁▁▂▃▂▁▁▂▁▁▁▂▁▁▁▂▂▁▁▁▂▁▁▁▂▁
 TEMP      LOAD      BUSY      UPTIME
 42°C      12%       0/8       8h 51m
 0 ▬▬▭▭▭ 42°    1 ▬▭▭▭▭ 40°
 2 ▬▬▭▭▭ 39°    3 ▬▭▭▭▭ 40°
```

Homepage's built-in `truenas` widget shows alerts and pool status; its
`resources` widget shows one aggregate CPU number. This shows **per-core
utilisation and per-core temperatures**, plus performance/efficiency core
labelling on Intel hybrid CPUs.

It reads `/proc` and `/sys` directly. **No API, no API key, no configuration.**

---

## Install

On the TrueNAS box, over SSH as root:

```bash
git clone https://github.com/seacowz/homepage-cpuinfo.git /mnt/<pool>/apps/homepage-cpuinfo
```

```bash
cd /mnt/<pool>/apps/homepage-cpuinfo && ./install.sh
```

That's it. The script checks prerequisites, starts the container, waits for it
to report healthy, and prints a ready-to-paste Homepage config block with your
host's IP already filled in.

Then paste that block into your Homepage `services.yaml` and add the group to
`settings.yaml`:

```yaml
layout:
  System:
    style: column
```

Homepage picks up config changes on its own — no restart needed.

### If port 8787 is taken

```bash
CPUINFO_PORT=9787 ./install.sh
```

### Without the script

```bash
docker compose up -d
```

To build from source instead of pulling the published image:

```bash
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

---

## Configuration

Nothing is required. To change a default, edit `environment:` in
`docker-compose.yml`:

| Variable | Default | Effect |
|---|---|---|
| `POLL_INTERVAL` | `2` | Seconds between samples; also the averaging window |
| `HISTORY_LEN` | `60` | Samples kept for the sparkline (60 × 2s = 2 min) |
| `BUSY_THRESHOLD` | `80` | A thread at or above this counts toward "busy" |
| `FAN_INTERVAL` | `10` | Seconds between fan reads |
| `FAN_SOURCE` | `auto` | `auto`, `hwmon`, `ipmi`, or `off` |
| `FAN_LABELS` | — | Rename headers, e.g. `FAN1=CPU,FAN3=Front` |
| `CPUINFO_PORT` | `8787` | Host port |

The panel itself takes query parameters on its URL:

| Parameter | Default | Effect |
|---|---|---|
| `theme` | system | `dark` or `light`, overriding the host page |
| `refresh` | `2` | Refresh interval in seconds |
| `cores` | `true` | `false` hides the per-core grid |

---

## Troubleshooting

**The widget is blank.** The panel is transparent so it blends into the card,
and Homepage marks the widget container `scheme-light`. Make sure the `src`
ends with `?theme=dark` on a dark dashboard (or `?theme=light` on a light one).

**No temperatures.** Your CPU needs a `coretemp` (Intel) or `k10temp` (AMD)
sensor. Check with:

```bash
cat /sys/class/hwmon/hwmon*/name
```

Utilisation still works without one; the temperature fields just read `—`.

**No fan readings.** Check what your board exposes:

```bash
ls /sys/class/hwmon/hwmon*/fan*_input 2>/dev/null; ls /dev/ipmi0 2>/dev/null
```

If neither exists, your board may have a Super I/O chip whose driver is not
loaded — `modprobe nct6775` (or `it87`) sometimes reveals it. Many consumer
boards genuinely expose nothing to Linux.

**Check the service directly.** `http://<host>:8787/` is the panel and
`http://<host>:8787/cpu` is the raw JSON.

---

## How it works

A small Python service samples the host and serves it over HTTP:

| Route | Purpose |
|---|---|
| `/` | CPU panel, for Homepage's **iframe** widget |
| `/cpu` | CPU JSON, for Homepage's **customapi** widget |
| `/fans` | Fan panel |
| `/fans.json` | Fan JSON |
| `/healthz` | 200 when sampling is live, 503 otherwise |

Utilisation comes from `/proc/stat`, which reports cumulative jiffies — so a
percentage is the delta between two reads, and `POLL_INTERVAL` doubles as the
averaging window. Load, uptime and the model string come from elsewhere in
`/proc`.

Temperatures come from `/sys/class/hwmon`. **Intel** exposes one labelled
sensor per physical core, matched to logical CPUs by `core_id` and
`physical_package_id`, so SMT siblings correctly share a reading. **AMD**
reports at die level rather than per core — chiplet sensors (`Tccd1..N`) are
spread across that chiplet's cores, and package sensors (`Tdie`/`Tctl`) are
mirrored onto every core. Because that mirroring makes per-core numbers
cosmetic, `/cpu` reports `temp_per_core: false` when it happens. Cores with no
sensor report `null`, never a misleading `0`.

**Performance and efficiency cores** are read from the kernel's hybrid
scheduler topology (`/sys/devices/cpu_core/cpus` and `cpu_atom/cpus`), which is
authoritative on Alder Lake and later. Cores are then labelled `0P`, `1P`,
`12E`, and the heading breaks the clusters out — `6 P cores / 12 threads` over
`8 E cores / 8 threads` — because a bare "14 cores" means something different
when 8 of them are efficiency cores. Verified on an i5-14500T.

### Fan speeds

Fans come from whichever source the host offers, picked automatically:

**hwmon** (`fan*_input`) on boards with a Super I/O chip — free to read, no
privileges, same as temperatures. Picked first when available.

**IPMI** on server boards that hide fans behind a BMC. This shells out to
`ipmitool`, which costs about a second a call, so fans sample on their own
slower interval (`FAN_INTERVAL`, default 10s) in a worker thread rather than
riding the 2-second CPU loop.

IPMI needs `/dev/ipmi0` mapped into the container. `install.sh` detects this
and adds `docker-compose.ipmi.yml` automatically. That device mapping is the
**only** extra privilege — the container still runs read-only with all
capabilities dropped.

IPMI reports every fan as `Entity ID 29.x (Fan Device)` with no indication of
what it cools, so the panel shows the hardware header names and does not
pretend to know which is the CPU fan. If you know your chassis, name them:

```yaml
FAN_LABELS: "FAN1=CPU,FAN3=Front,FAN4=Rear"
```

The hardware id stays available as `id` in `/fans.json` either way.

The panel uses each fan's own thresholds rather than a fixed RPM floor,
because "600 RPM" means different things on different headers. On a
Supermicro X11SSH-TF, FAN1 warns below 700 while FAN3 and FAN4 warn below
200 — so 600 RPM is healthy on two of them and a warning on the third.
Unpopulated headers are shown dimmed rather than as `0 RPM`.

The container needs no mounts and no credentials: `/proc` and `/sys` inside a
container are already the host's. It runs with a read-only root filesystem, all
capabilities dropped, and `no-new-privileges`.

---

## Homepage config

[`homepage/services.yaml`](homepage/services.yaml) has the iframe block above,
a `customapi` alternative if you prefer Homepage's native styling, and the full
list of fields `/cpu` exposes — `usage_max`, `temp_avg`, `hottest_core`,
`usage_spread`, `cores_busy` and others.
