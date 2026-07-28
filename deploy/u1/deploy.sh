#!/usr/bin/env bash
# Deploy TMC-AutoPA to a Snapmaker U1.
#
#   ./deploy/u1/deploy.sh --probe            # inspect only, change nothing
#   ./deploy/u1/deploy.sh                    # probe, install, restart klipper
#   ./deploy/u1/deploy.sh --host root@1.2.3.4
#
# Multiplexes over a single SSH connection, so password auth prompts once.
# Nothing here persists across a reboot on a read-only rootfs -- that's fine,
# it's a test deployment.
set -uo pipefail

HOST="root@10.0.3.207"
PROBE_ONLY=0
while [ $# -gt 0 ]; do
    case "$1" in
        --probe) PROBE_ONLY=1 ;;
        --host)  HOST="$2"; shift ;;
        *) echo "unknown arg: $1" >&2; exit 2 ;;
    esac
    shift
done

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
CTL="/tmp/.tmcautopa-%r@%h:%p"
SSH_OPTS=(-o ControlMaster=auto -o ControlPath="$CTL" -o ControlPersist=120
          -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)

sh_() { ssh "${SSH_OPTS[@]}" "$HOST" "$@"; }
cp_() { scp "${SSH_OPTS[@]}" "$@"; }
cleanup() { ssh -O exit -o ControlPath="$CTL" "$HOST" 2>/dev/null || true; }
trap cleanup EXIT

hr() { printf '%.0s-' {1..64}; echo; }

echo "=== TMC-AutoPA deploy -> $HOST ==="
if ! sh_ 'echo ok' >/dev/null 2>&1; then
    echo "FAIL: cannot connect to $HOST" >&2
    exit 1
fi
echo "connected: $(sh_ 'uname -srm')"
hr

# --- klippy extras dir ------------------------------------------------------
EXTRAS=""
for d in /home/lava/klipper/klippy/extras /usr/share/klipper/klippy/extras \
         /opt/klipper/klippy/extras; do
    if sh_ "[ -d '$d' ]"; then EXTRAS="$d"; break; fi
done
if [ -z "$EXTRAS" ]; then
    echo "FAIL: could not locate klippy/extras" >&2
    exit 1
fi
echo "klippy extras : $EXTRAS"
if sh_ "touch '$EXTRAS/.wtest' 2>/dev/null && rm -f '$EXTRAS/.wtest'"; then
    echo "                writable"
    EXTRAS_RW=1
else
    echo "                READ-ONLY  <-- module cannot be installed here"
    EXTRAS_RW=0
fi

# --- config dir -------------------------------------------------------------
# Ordered by preference; first writable one that is actually included wins.
CANDIDATES="
/home/lava/printer_data/config/extended/klipper
/oem/printer_data/config/extended/klipper
/home/lava/printer_data/config
/oem/printer_data/config
"
echo
echo "config dir candidates:"
CFGDIR=""
for d in $CANDIDATES; do
    if ! sh_ "[ -d '$d' ]"; then
        printf '  %-52s missing\n' "$d"
        continue
    fi
    if sh_ "touch '$d/.wtest' 2>/dev/null && rm -f '$d/.wtest'"; then
        printf '  %-52s writable\n' "$d"
        [ -z "$CFGDIR" ] && CFGDIR="$d"
    else
        printf '  %-52s read-only\n' "$d"
    fi
done

# --- confirm printer.cfg actually pulls that dir in --------------------------
echo
echo "printer.cfg include lines:"
PCFG=$(sh_ "ls /home/lava/printer_data/config/printer.cfg \
            /oem/printer_data/config/printer.cfg 2>/dev/null | head -1")
if [ -n "$PCFG" ]; then
    echo "  printer.cfg: $PCFG"
    sh_ "grep -n '^\[include' '$PCFG' 2>/dev/null | tail -20" | sed 's/^/    /'
else
    echo "  (printer.cfg not found in the usual places)"
fi

echo
echo "existing extended/ overlays:"
sh_ "ls -1 /home/lava/printer_data/config/extended/klipper/ \
          /oem/printer_data/config/extended/klipper/ 2>/dev/null" \
    | sed 's/^/    /' || echo "    (none)"

echo
echo "init scripts matching klipper:"
sh_ "ls -1 /etc/init.d/ 2>/dev/null | grep -i -E 'klip|lava'" | sed 's/^/    /' \
    || echo "    (none found)"
hr

if [ "$PROBE_ONLY" -eq 1 ]; then
    echo "probe only - nothing changed."
    echo "chosen config dir would be: ${CFGDIR:-<none writable>}"
    exit 0
fi

# --- install ----------------------------------------------------------------
if [ "$EXTRAS_RW" -ne 1 ]; then
    echo "ABORT: $EXTRAS is read-only; remount rw first." >&2
    exit 1
fi
if [ -z "$CFGDIR" ]; then
    echo "ABORT: no writable config dir found." >&2
    exit 1
fi

echo "installing module -> $EXTRAS/tmc_autopa.py"
cp_ "$REPO/extras/tmc_autopa.py" "$HOST:$EXTRAS/tmc_autopa.py" || exit 1

echo "installing config -> $CFGDIR/tmc-autopa.cfg"
cp_ "$REPO/deploy/u1/tmc-autopa.cfg" "$HOST:$CFGDIR/tmc-autopa.cfg" || exit 1

# Klipper's bytecode cache is stubborn: a newer .py mtime is NOT reliably
# enough to trigger recompilation here, so a redeploy can silently keep
# running the previous version. Always purge it.
echo "purging bytecode cache"
sh_ "rm -f '$EXTRAS/__pycache__/tmc_autopa'*.pyc" || true

# --- restart ----------------------------------------------------------------
INIT=$(sh_ "ls -1 /etc/init.d/ 2>/dev/null | grep -i -E 'klip' | head -1")
if [ -z "$INIT" ]; then
    echo "WARN: no klipper init script found; restart it yourself." >&2
    exit 0
fi
echo
echo "restarting via /etc/init.d/$INIT"
sh_ "/etc/init.d/$INIT restart" 2>&1 | sed 's/^/    /'
sleep 6

# --- verify -----------------------------------------------------------------
hr
echo "verifying module registered:"
LOG=$(sh_ "ls /home/lava/printer_data/logs/klippy.log \
           /oem/printer_data/logs/klippy.log 2>/dev/null | head -1")
if [ -n "$LOG" ]; then
    sh_ "grep -iE 'tmc_autopa|Unknown config object|Option .* is not valid' \
         '$LOG' | tail -20" | sed 's/^/    /'
else
    echo "    (klippy.log not found)"
fi
echo
echo "done. next: ACTIVATE_EXTRUDER EXTRUDER=extruder1, heat, load filament,"
echo "then TMC_AUTOPA_TRACE FILE=/tmp/trace.csv"
