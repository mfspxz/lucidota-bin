#!/usr/bin/env bash
set -u
export LC_ALL=C
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

WARN=$((2081*1024))
CRIT=$((613*1024))
FLOOR=$((1907*1024))
KILL_CAP=5

PHI=0.6180339887
AGE_DIV=611
NICE_DIV=20
GRIEF_LINE=100000

PROTECT='eventd|systemd|init|kthreadd|sshd|dbus-daemon|rsyslogd|resource-governor|hatch|privsep|target/debug/serve|capreg'
LOG=/var/log/resource-governor.log
DRY=${DRY:-0}

tmp=$(mktemp 2>/dev/null || echo "/tmp/rg.$$")
trap 'rm -f "$tmp"' EXIT

log()   { local m; m="$(date -u +%FT%TZ) $*"; printf '%s\n' "$m"; printf '%s\n' "$m" >>"$LOG" 2>/dev/null; }
avail() { awk '/^MemAvailable:/{print $2}' /proc/meminfo; }

for p in $(pgrep -f 'eventd --daemon' 2>/dev/null); do
  # Verify the write landed; the old form logged nothing when the write
  # itself failed (2>/dev/null + && with no else for that path).
  if echo -1000 >"/proc/$p/oom_score_adj" 2>/dev/null \
     && [ "$(cat "/proc/$p/oom_score_adj" 2>/dev/null)" = "-1000" ]; then
    log "armored eventd pid=$p"
  else
    log "ARMOR FAILED pid=$p adj=$(cat "/proc/$p/oom_score_adj" 2>/dev/null || echo unreadable)"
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

  printf '%s %s %s\n' "$grief" "$p" "$args"
done | sort -rn >"$tmp"

demoted=0
while read -r grief p args; do
  [ "$(avail)" -ge "$FLOOR" ] && break
  [ "$grief" -lt "$GRIEF_LINE" ] && continue
  cur=$(cat "/proc/$p/oom_score_adj" 2>/dev/null || echo 0)
  new=$(( cur + 250 )); [ "$new" -gt 1000 ] && new=1000
  [ "$DRY" = 1 ] || echo "$new" >"/proc/$p/oom_score_adj" 2>/dev/null
  log "demoted pid=$p grief=$grief oom=$cur->$new :: $args"
  demoted=$((demoted+1))
done <"$tmp"

killed=0
while read -r grief p args; do
  [ "$killed" -ge "$KILL_CAP" ] && break
  [ "$(avail)" -ge "$CRIT" ] && break
  log "TERM pid=$p grief=$grief :: $args"
  kill -TERM "$p" 2>/dev/null || continue
  for _ in 1 2 3 4 5 6 7 8; do kill -0 "$p" 2>/dev/null || break; sleep 1; done
  if kill -0 "$p" 2>/dev/null; then log "KILL pid=$p (ignored TERM)"; kill -KILL "$p" 2>/dev/null; fi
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
