#!/usr/bin/env bash
# WAVE4-4 tests: governor env validation + lock symlink hardening.
# Every case must bail (64) BEFORE any kill path; the valid-env
# control uses thresholds that make the governor exit "ok" (0)
# without signalling anything (WARN=1kB => avail >= WARN).
set -u
GOV="$(dirname "$0")/resource-governor.sh"
fail=0
check() { # name expected_rc actual_rc
  if [ "$2" = "$3" ]; then echo "ok   $1 (rc=$3)"; else echo "FAIL $1 want rc=$2 got rc=$3"; fail=1; fi
}
scratch=$(mktemp -d); trap 'rm -rf "$scratch"' EXIT

run() { env -i HOME="$scratch" PATH=/usr/bin:/bin "$@" bash "$GOV" >/dev/null 2>&1; echo $?; }

# Invalid env: non-numeric, negative grief, inverted bands, bad DRY, huge.
check "non-numeric WARN"  64 "$(run GOV_WARN=abc)"
check "negative GRIEF"    64 "$(run GOV_GRIEF_LINE=-5)"
check "zero GRIEF"        64 "$(run GOV_GRIEF_LINE=0)"
check "inverted CRIT>=WARN" 64 "$(run GOV_WARN=100 GOV_CRIT=200)"
check "CRIT>=FLOOR"       64 "$(run GOV_CRIT=999999 GOV_WARN=9999999 GOV_FLOOR=100)"
check "bad DRY"           64 "$(run DRY=yes)"
check "huge WARN"         64 "$(run GOV_WARN=99999999999999)"
check "empty-ish WARN"    64 "$(run GOV_WARN=' 100')"

# Symlink lock dir -> bail, target untouched.
mkdir -p "$scratch/realdir"; echo keep >"$scratch/realdir/lock"
ln -s "$scratch/realdir" "$scratch/linkdir"
check "symlink lock dir" 64 "$(run GOV_LOCK_DIR="$scratch/linkdir")"
[ "$(cat "$scratch/realdir/lock")" = keep ] && echo "ok   symlink target untouched" || { echo "FAIL symlink target modified"; fail=1; }

# Symlink lock file inside a private dir -> bail, target not truncated.
mkdir -p "$scratch/priv"; chmod 700 "$scratch/priv"
echo precious >"$scratch/victim"; ln -s "$scratch/victim" "$scratch/priv/lock"
check "symlink lock file" 64 "$(run GOV_LOCK_DIR="$scratch/priv")"
[ "$(cat "$scratch/victim")" = precious ] && echo "ok   lock-file target not truncated" || { echo "FAIL victim truncated"; fail=1; }

# Pre-existing non-private lock dir -> bail (and not chmodded).
mkdir -p "$scratch/open"; chmod 755 "$scratch/open"
check "non-private lock dir" 64 "$(run GOV_LOCK_DIR="$scratch/open")"
[ "$(stat -c %a "$scratch/open")" = 755 ] && echo "ok   pre-existing dir not chmodded" || { echo "FAIL dir chmodded"; fail=1; }

# Valid control: tiny WARN => "ok" exit 0, lock dir created private.
check "valid env ok-exit" 0 "$(run GOV_WARN=2 GOV_CRIT=1 GOV_FLOOR=2)"
# FLOOR must be > CRIT and WARN > CRIT; avail >= WARN(2kB) always true.
[ "$(stat -c %a "$scratch/.local/state/resource-governor")" = 700 ] \
  && echo "ok   lock dir created 0700" || { echo "FAIL lock dir mode"; fail=1; }

exit $fail
