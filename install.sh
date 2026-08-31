#!/usr/bin/env bash
# Installs the CPU Info widget service on a TrueNAS box (or any Linux host
# with Docker). Run it from the project directory:
#
#     ./install.sh
#
# Pulls the published image if it is reachable, otherwise builds from source.
set -euo pipefail

PORT="${CPUINFO_PORT:-8787}"
NAME="cpu-info"
cd "$(dirname "$0")"

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31mError:\033[0m %s\n\n' "$*" >&2; exit 1; }

# --- checks ----------------------------------------------------------------
say "Checking prerequisites"

command -v docker >/dev/null 2>&1 || die "docker not found. On TrueNAS, enable Apps first (it installs Docker)."
docker info >/dev/null 2>&1 || die "cannot talk to the Docker daemon. Try again as root."
ok "docker is available"

docker compose version >/dev/null 2>&1 || die "'docker compose' not available (needs Compose v2)."
ok "docker compose is available"

[ -r /proc/stat ] || die "/proc/stat is unreadable -- this host is not supported."
CPUS=$(grep -c '^cpu[0-9]' /proc/stat || echo 0)
[ "$CPUS" -gt 0 ] || die "found no per-CPU lines in /proc/stat."
ok "found $CPUS logical CPUs in /proc/stat"

if ls /sys/class/hwmon/hwmon*/name >/dev/null 2>&1 &&
   grep -qE '^(coretemp|k10temp|zenpower)$' /sys/class/hwmon/hwmon*/name 2>/dev/null; then
  ok "CPU temperature sensors present"
else
  warn "no coretemp/k10temp sensor found -- usage will work, temperatures will be blank"
fi

FAN_OVERLAY=""
if ls /sys/class/hwmon/hwmon*/fan1_input >/dev/null 2>&1; then
  ok "fan sensors found in hwmon"
elif [ -e /dev/ipmi0 ]; then
  ok "fans available via IPMI (/dev/ipmi0 will be mounted read-only)"
  FAN_OVERLAY="-f docker-compose.ipmi.yml"
else
  warn "no fan sensors found -- the fan widget will report none available"
fi

if ss -lnt 2>/dev/null | grep -q ":${PORT} " || netstat -lnt 2>/dev/null | grep -q ":${PORT} "; then
  docker ps --format '{{.Names}}' | grep -qx "$NAME" ||
    die "port ${PORT} is already in use. Re-run with: CPUINFO_PORT=9787 ./install.sh"
fi
ok "port ${PORT} is available"

# --- start -----------------------------------------------------------------
say "Starting the service"

COMPOSE=(docker compose $FAN_OVERLAY)
if CPUINFO_PORT="$PORT" "${COMPOSE[@]}" pull --quiet 2>/dev/null; then
  ok "pulled the published image"
else
  warn "published image unavailable, building from source instead"
  COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.build.yml $FAN_OVERLAY)
  CPUINFO_PORT="$PORT" "${COMPOSE[@]}" build --quiet
  ok "built the image locally"
fi

CPUINFO_PORT="$PORT" "${COMPOSE[@]}" up -d
ok "container started"

# --- verify ----------------------------------------------------------------
say "Verifying"

# Utilisation needs two samples to exist, so the first reading is never instant.
for _ in $(seq 1 20); do
  BODY=$(curl -fsS "http://127.0.0.1:${PORT}/cpu" 2>/dev/null) && \
    printf '%s' "$BODY" | grep -q '"status": *"ok"' && break
  sleep 1
done

printf '%s' "${BODY:-}" | grep -q '"status": *"ok"' || {
  printf '\n'; docker logs --tail 20 "$NAME" 2>&1
  die "service did not become healthy. Logs above."
}

MODEL=$(printf '%s' "$BODY" | sed -n 's/.*"model": *"\([^"]*\)".*/\1/p')
ok "serving data for: ${MODEL:-unknown CPU}"

FANJSON=$(curl -fsS "http://127.0.0.1:${PORT}/fans.json" 2>/dev/null || echo '{}')
FANSRC=$(printf '%s' "$FANJSON" | sed -n 's/.*"source": *"\([^"]*\)".*/\1/p')
FANCOUNT=$(printf '%s' "$FANJSON" | sed -n 's/.*"fan_count": *\([0-9]*\).*/\1/p')
if [ "${FANCOUNT:-0}" -gt 0 ]; then
  ok "found ${FANCOUNT} fan(s) via ${FANSRC}"
else
  warn "no fan readings available (source: ${FANSRC:-none})"
fi

IP=$(ip route get 1.1.1.1 2>/dev/null | sed -n 's/.*src \([0-9.]*\).*/\1/p' | head -1)
IP="${IP:-<this-host>}"

say "Done. Add this to your Homepage services.yaml:"
cat <<YAML

- System:
    - CPU Info:
        icon: si-truenas
        widget:
          type: iframe
          name: cpuinfo
          src: http://${IP}:${PORT}/?theme=dark
          classes: h-72
          referrerPolicy: same-origin
          allowScrolling: true

YAML
if [ "${FANCOUNT:-0}" -gt 0 ]; then
cat <<YAML
    - Fan Speeds:
        icon: mdi-fan
        widget:
          type: iframe
          name: fans
          src: http://${IP}:${PORT}/fans?theme=dark
          classes: h-40
          referrerPolicy: same-origin
          allowScrolling: true

YAML
fi
echo "  (use ?theme=light if your dashboard is on a light theme)"
echo
