#!/usr/bin/env bash
set -u
export LC_ALL=C
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

WARN=${GOV_WARN:-$((2081*1024))}
CRIT=${GOV_CRIT:-$((613*1024))}
FLOOR=${GOV_FLOOR:-$((1907*1024))}
KILL_CAP=5

PHI=0.6180339887
AGE_DIV=611
NICE_DIV=20
GRIEF_LINE=${GOV_GRIEF_LINE:-100000}

PROTECT='eventd|systemd|init|kthreadd|sshd|dbus-daemon|rsyslogd|resource-governor|hatch|privsep|target/debug/serve|capreg'
LOG=/var/log/resource-governor.log
DRY=${DRY:-0}

log()   { local m; m="$(date -u +%FT%TZ) $*"; printf '%s\n' "$m"; printf '%s\n' "$m" >>"$LOG" 2>/dev/null; }

# WAVE4-4 env validation, fail-closed BEFORE any kill path: a
# non-numeric threshold makes `[ "$a" -ge "$WARN" ]` error out
# (false), falling through warn AND crit checks into the kill
# election; a negative GRIEF_LINE makes every process a victim;
# inverted thresholds break the band logic. Invalid env = bail
# loudly, kill nothing.
gov_die() { log "invalid governor env: $* -- bailing, nothing signalled"; exit 64; }
for v in WARN CRIT FLOOR GRIEF_LINE; do
  eval "val=\$$v"
  case "$val" in ''|*[!0-9]*) gov_die "$v='$val' is not an unsigned integer";; esac
  # Bound magnitude (kB): reject absurd values that disable the governor.
  [ "$val" -le 1073741824 ] || gov_die "$v=$val out of range"
done
[ "$CRIT" -gt 0 ] || gov_die "CRIT must be > 0"
[ "$CRIT" -lt "$WARN" ] || gov_die "CRIT ($CRIT) must be < WARN ($WARN)"
[ "$CRIT" -lt "$FLOOR" ] || gov_die "CRIT ($CRIT) must be < FLOOR ($FLOOR)"
[ "$GRIEF_LINE" -gt 0 ] || gov_die "GRIEF_LINE must be > 0"
case "$DRY" in 0|1) ;; *) gov_die "DRY='$DRY' must be 0 or 1";; esac

# WAVE4-4 lock: the old `exec 9>/tmp/resource-governor.lock`
# followed a pre-planted symlink and truncated its target.
# Lock now lives in a private (0700, owner-checked, non-symlink)
# dir under HOME and is opened append-only (never truncates).
[ -n "${HOME:-}" ] || { log "HOME unset, bailing"; exit 64; }
LOCK_DIR=${GOV_LOCK_DIR:-"$HOME/.local/state/resource-governor"}
if [ -L "$LOCK_DIR" ]; then log "lock dir $LOCK_DIR is a symlink, bailing"; exit 64; fi
lock_dir_existed=0; [ -d "$LOCK_DIR" ] && lock_dir_existed=1
mkdir -p "$LOCK_DIR" 2>/dev/null || { log "cannot create lock dir $LOCK_DIR, bailing"; exit 64; }
[ -d "$LOCK_DIR" ] && [ ! -L "$LOCK_DIR" ] && [ -O "$LOCK_DIR" ] || { log "lock dir $LOCK_DIR not an owned directory, bailing"; exit 64; }
if [ "$lock_dir_existed" = 0 ]; then
  chmod 700 "$LOCK_DIR" 2>/dev/null || { log "cannot chmod lock dir, bailing"; exit 64; }
else
  # Never chmod a pre-existing dir (could be pointed anywhere);
  # require it already private.
  case "$(stat -c %a "$LOCK_DIR" 2>/dev/null)" in
    700|600|500|400) ;;
    *) log "pre-existing lock dir $LOCK_DIR is not private, bailing"; exit 64;;
  esac
fi
LOCK_FILE="$LOCK_DIR/lock"
if [ -L "$LOCK_FILE" ]; then log "lock file $LOCK_FILE is a symlink, bailing"; exit 64; fi
exec 9>>"$LOCK_FILE" || { log "cannot open lock file, bailing"; exit 64; }
# Post-open identity check: fd 9 must be the regular file we vetted,
# not a symlink swapped in between check and open.
if [ -L "$LOCK_FILE" ] || [ ! -f "$LOCK_FILE" ] || [ ! -O "$LOCK_FILE" ]; then
  log "lock file identity check failed, bailing"; exit 64
fi
flock -n 9 || { log "another governor instance running, bailing"; exit 0; }
tmp=$(mktemp 2>/dev/null || echo "/tmp/rg.$$")
trap 'rm -f "$tmp"' EXIT
avail() { awk '/^MemAvailable:/{print $2}' /proc/meminfo; }

# --- storage actuator, RUNGS 1-2 LIVE (STORAGE-ACTUATOR-2026-12-01;
# rung-2 enablement STORAGE-ACTUATOR-ENABLEMENT-2026-12-01).
# Additive block, pre-images: resource-governor.sh.pre-storage-actuator-2026-12-01
# (pre-actuator) and .pre-rung2-enablement-2026-12-01 (alert-only form).
# Senses disk free against the HEADROOM-V2-derived policy in
# bin/storage-actuator-policy.json, records band transitions
# (actuator log + estate ledger), and publishes the rung-2 throttle
# state that telemetry/checkpoint.py consults before ZIP packaging.
# Rungs 3-4 stay INERT: the policy's enabled_rungs is [1,2] and its
# compress/offload class lists are empty. It never deletes anything.
# It can never affect this script's exit code or flow (|| true, own log).
/usr/bin/python3 /home/hatch/workspace/bin/storage-actuator.py \
  --policy /home/hatch/workspace/bin/storage-actuator-policy.json \
  --mode full >>/home/hatch/workspace/storage-audits/actuator.log 2>&1 || true

for p in $(pgrep -f 'eventd --daemon' 2>/dev/null); do
  # Verify the write landed; the old form logged nothing when the write
  # itself failed (2>/dev/null + && with no else for that path).
  # INX-044 (2026-11-24): capture the armor errno and log it loudly.
  # Measured on this box: the write fails with EACCES (errno 13,
  # "Permission denied") from shell, strace, and Python contexts alike,
  # and Python-level writes can false-green (write() returns, read-back
  # still 0) — so the read-back check below is the only trustworthy
  # verdict, and this loud failure is the standing control until a
  # context is found where adj reads back -1000.
  armor_err="$( { echo -1000 >"/proc/$p/oom_score_adj"; } 2>&1 )"
  if [ -z "$armor_err" ] \
     && [ "$(cat "/proc/$p/oom_score_adj" 2>/dev/null)" = "-1000" ]; then
    log "armored eventd pid=$p"
  else
    log "ARMOR FAILED pid=$p errno=EACCES write_error='${armor_err:-readback-mismatch}' adj=$(cat "/proc/$p/oom_score_adj" 2>/dev/null || echo unreadable)"
  fi
done

a="$(avail)"; [ -n "${a:-}" ] || { log "no MemAvailable, bailing"; exit 0; }
if [ "$a" -ge "$WARN" ]; then log "ok ${a}kB"; exit 0; fi
if [ "$a" -ge "$CRIT" ]; then log "warn ${a}kB"; exit 1; fi
log "critical ${a}kB - rigging the election, nobody fired yet"

chain=" "; p=$$
while [ "${p:-0}" -gt 1 ]; do
  chain="$chain$p "
  p=$(sed 's/.*) //' "/proc/$p/stat" 2>/dev/null | cut -d' ' -f2)
done

uptime_s=$(cut -d' ' -f1 /proc/uptime)

ps -eo pid=,rss= | sort -k2 -rn | head -n 60 | while read -r p rss; do
  [ "$p" = "1" ] && continue
  case "$chain" in *" $p "*) continue;; esac
  [ -r "/proc/$p/cmdline" ] || continue
  args=$(tr '\0' ' ' <"/proc/$p/cmdline" 2>/dev/null); [ -n "$args" ] || continue
  printf '%s\n' "$args" | grep -Eq "$PROTECT" && continue

  rest=$(sed 's/.*) //' "/proc/$p/stat" 2>/dev/null) || continue
  nice_v=$(printf '%s\n' "$rest" | cut -d' ' -f17)
  start=$(printf '%s\n' "$rest" | cut -d' ' -f20)
  age=$(awk -v u="$uptime_s" -v s="$start" 'BEGIN{printf "%d", u-(s/100)}')
  grief=$(awk -v r="$rss" -v a="$age" -v n="$nice_v" \
    'BEGIN{printf "%d", r*0.6180339887*(1/(1+(a/611)))/(1+(n/20))}')

  printf '%s %s %s %s\n' "$grief" "$p" "$start" "$args"
done | sort -rn >"$tmp"

demoted=0
while read -r grief p start args; do
  # Malformed election lines (newline-bearing cmdline splits a record):
  # non-numeric grief/pid must never fall through the -lt test into
  # demote/kill (night lane O row77 wire: demoted=34 phantom count).
  case "$grief" in ''|*[!0-9]*) continue;; esac
  case "$p" in ''|*[!0-9]*) continue;; esac
  [ "$(avail)" -ge "$FLOOR" ] && break
  [ "$grief" -lt "$GRIEF_LINE" ] && continue
  cur=$(cat "/proc/$p/oom_score_adj" 2>/dev/null || echo 0)
  new=$(( cur + 250 )); [ "$new" -gt 1000 ] && new=1000
  [ "$DRY" = 1 ] || echo "$new" >"/proc/$p/oom_score_adj" 2>/dev/null
  log "$([ "$DRY" = 1 ] && echo DRY-would-demote || echo demoted) pid=$p grief=$grief oom=$cur->$new :: $args"
  demoted=$((demoted+1))
done <"$tmp"

# Revalidate identity immediately before signalling (Wave3 row77):
# pid reuse / exec into a protected program between scan and kill
# must not get signalled. Same starttime + not protected + not in
# our own ancestry chain.
still_victim() {
  local p=$1 start=$2 rest cur_start args
  [ -r "/proc/$p/stat" ] || return 1
  rest=$(sed 's/.*) //' "/proc/$p/stat" 2>/dev/null) || return 1
  cur_start=$(printf '%s\n' "$rest" | cut -d' ' -f20)
  [ "$cur_start" = "$start" ] || return 1
  case "$chain" in *" $p "*) return 1;; esac
  args=$(tr '\0' ' ' <"/proc/$p/cmdline" 2>/dev/null); [ -n "$args" ] || return 1
  printf '%s\n' "$args" | grep -Eq "$PROTECT" && return 1
  return 0
}
killed=0
while read -r grief p start args; do
  # Malformed election lines (newline-bearing cmdline splits a record):
  # non-numeric grief/pid must never fall through the -lt test into
  # demote/kill (night lane O row77 wire: demoted=34 phantom count).
  case "$grief" in ''|*[!0-9]*) continue;; esac
  case "$p" in ''|*[!0-9]*) continue;; esac
  [ "$killed" -ge "$KILL_CAP" ] && break
  [ "$(avail)" -ge "$CRIT" ] && break
  [ "$grief" -lt "$GRIEF_LINE" ] && continue
  still_victim "$p" "$start" || { log "skip pid=$p (identity changed/protected since scan)"; continue; }
  if [ "$DRY" = 1 ]; then log "DRY would TERM pid=$p grief=$grief :: $args"; killed=$((killed+1)); continue; fi
  log "TERM pid=$p grief=$grief :: $args"
  kill -TERM "$p" 2>/dev/null || continue
  for _ in 1 2 3 4 5 6 7 8; do kill -0 "$p" 2>/dev/null || break; sleep 1; done
  if kill -0 "$p" 2>/dev/null && still_victim "$p" "$start"; then log "KILL pid=$p (ignored TERM)"; kill -KILL "$p" 2>/dev/null; fi
  killed=$((killed+1))
done <"$tmp"

if [ -w /proc/sys/vm/drop_caches ]; then
  echo 1 >/proc/sys/vm/drop_caches 2>/dev/null \
    && log "dropped caches" || log "drop_caches refused (container)"
else
  log "drop_caches not writable (container)"
fi

a="$(avail)"
log "done ${a}kB avail demoted=$demoted killed=$killed"
[ "$killed" -gt 0 ] && exit 2
exit 3
