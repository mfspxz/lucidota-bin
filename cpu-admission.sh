#!/bin/bash
# cpu-admission.sh — CPU admission control companion to resource-governor.sh
# (which governs RAM only). Zack's order, 2026-11-27 22:56 CST: "FULL
# THROTTLE means maximum verified throughput, not maximum concurrent
# processes." 16 agents is a ceiling, not a process count.
#
# OS primitives only: SIGSTOP/SIGCONT + /proc/pressure + loadavg.
# Classes high->low priority. PROTECTED (embed lane, eventd, runtime)
# is never signalled — it is simply absent from the class list.
#   stop rule:  load1 > 8.0 or PSI cpu some avg60 > 70
#               -> STOP lowest-priority running class
#   resume rule: load1 < 4.0 and PSI cpu some avg60 < 40, 3 checks running
#               -> CONT highest-priority stopped class (benchmarks last)
# Every action logged with the measurements that caused it.
# ACCEPTANCE NOTE (Zack): Diogenes' governor should have detected the
# load-26.8 / PSI-95% congestion automatically; this manual loop is the
# recorded failing test case.

LOG=~/workspace/logs/cpu-admission.log
STATE=~/workspace/logs/cpu-admission.state
mkdir -p ~/workspace/logs
touch "$STATE"

CLASSES=(
  "ix-build|operation-ix/spawn-spik[e]"
  "ontology-validator|full-throttle/ontology/validator-r[s]"
  "estate-scan|r[g] -l"
  "go50-benchmark|go50-lab/benchmark[s]"
)

class_pids() { pgrep -f "$1" 2>/dev/null; }
class_state() { grep -E "^$1=" "$STATE" 2>/dev/null | cut -d= -f2; }
set_state() {
  grep -v "^$1=" "$STATE" > "$STATE.tmp" 2>/dev/null; mv "$STATE.tmp" "$STATE"
  echo "$1=$2" >> "$STATE"
}
log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; }

good_streak=0
log "cpu-admission start pid=$$"
while true; do
  LOAD1=$(cut -d' ' -f1 /proc/loadavg)
  PSI=$(awk '/^some/{print $2}' /proc/pressure/cpu | cut -d= -f2)
  RUNNABLE=$(awk '{print $4}' /proc/loadavg | cut -d/ -f1)
  log "sample load1=$LOAD1 psi_cpu_some_avg60=$PSI runnable=$RUNNABLE"
  HI=$(awk -v l="$LOAD1" -v p="$PSI" 'BEGIN{print (l>8.0 || p>70) ? 1 : 0}')
  LO=$(awk -v l="$LOAD1" -v p="$PSI" 'BEGIN{print (l<4.0 && p<40) ? 1 : 0}')
  if [ "$HI" = 1 ]; then
    good_streak=0
    # Re-stop respawned processes in classes already marked stopped:
    # a lane driver that forks fresh workers must not escape admission.
    for ((i=0; i<${#CLASSES[@]}; i++)); do
      NAME=${CLASSES[$i]%%|*}; PAT=${CLASSES[$i]#*|}
      if [ "$(class_state "$NAME")" = "stopped" ]; then
        for p in $(class_pids "$PAT"); do
          ST=$(awk '{print $3}' /proc/$p/stat 2>/dev/null)
          if [ -n "$ST" ] && [ "$ST" != "T" ] && [ "$ST" != "t" ]; then
            kill -STOP "$p" 2>/dev/null && log "RE-STOP class=$NAME pid=$p load1=$LOAD1 psi=$PSI"
          fi
        done
      fi
    done
    for ((i=${#CLASSES[@]}-1; i>=0; i--)); do
      NAME=${CLASSES[$i]%%|*}; PAT=${CLASSES[$i]#*|}
      if [ "$(class_state "$NAME")" != "stopped" ]; then
        PIDS=$(class_pids "$PAT")
        if [ -n "$PIDS" ]; then
          for p in $PIDS; do kill -STOP "$p" 2>/dev/null; done
          set_state "$NAME" stopped
          log "STOP class=$NAME pids=$(echo $PIDS | tr '\n' ' ') load1=$LOAD1 psi=$PSI"
          break
        fi
      fi
    done
  elif [ "$LO" = 1 ]; then
    good_streak=$((good_streak+1))
    if [ "$good_streak" -ge 3 ]; then
      good_streak=0
      for ((i=0; i<${#CLASSES[@]}; i++)); do
        NAME=${CLASSES[$i]%%|*}; PAT=${CLASSES[$i]#*|}
        if [ "$(class_state "$NAME")" = "stopped" ]; then
          PIDS=$(class_pids "$PAT")
          if [ -n "$PIDS" ]; then
            for p in $PIDS; do kill -CONT "$p" 2>/dev/null; done
            set_state "$NAME" running
            log "CONT class=$NAME pids=$(echo $PIDS | tr '\n' ' ') load1=$LOAD1 psi=$PSI"
            break
          else
            set_state "$NAME" gone
          fi
        fi
      done
    fi
  else
    good_streak=0
  fi
  sleep 60
done
