#!/bin/sh
# Nightly rig run: move staging to the newest nightly image, run every journey, and post the
# result in the test room. Meant for a systemd user timer on the rig machine; safe to run by hand.
RIG="$HOME/ph-rig"
LOG="$RIG/logs/$(date +%Y-%m-%d_%H%M).log"
mkdir -p "$RIG/logs"
cd "$RIG/staging" || exit 2
old=$(docker inspect ph-rig-staging --format '{{.Image}}' 2>/dev/null)
say() { ( cd "$RIG/journeys" && python3 -c 'import sys, rig; rig.notice(sys.argv[1])' "$1" ) >>"$LOG" 2>&1; }
# A failed pull or an unhealthy staging stops the run: a pass must mean the newest image was tested.
if ! docker compose pull -q combined >>"$LOG" 2>&1; then
  say "Rig nightly: FAILED, the image pull failed, so no journey was run. Log: $LOG"
  exit 1
fi
if ! docker compose up -d >>"$LOG" 2>&1; then
  say "Rig nightly: FAILED, staging could not be started on the pulled image, so no journey was run. Log: $LOG"
  exit 1
fi
healthy=no
for i in $(seq 1 40); do
  if [ "$(docker inspect ph-rig-staging --format '{{.State.Health.Status}}' 2>/dev/null)" = healthy ]; then healthy=yes; break; fi
  sleep 5
done
if [ "$healthy" != yes ]; then
  say "Rig nightly: FAILED, staging did not become healthy on the pulled image, so no journey was run. Log: $LOG"
  exit 1
fi
# The healthy container must be running the image that was just pulled, not one left from before.
want=$(docker image inspect "$(docker compose config --images | sort -u | head -n 1)" --format '{{.Id}}' 2>>"$LOG")
have=$(docker inspect ph-rig-staging --format '{{.Image}}' 2>>"$LOG")
if [ -z "$want" ] || [ "$want" != "$have" ]; then
  say "Rig nightly: FAILED, staging is not running the pulled image, so no journey was run. Log: $LOG"
  exit 1
fi
for port in 7125 7126; do curl -s -m 10 -X POST "http://127.0.0.1:$port/_sim/reset" >/dev/null; done
sleep 20
new=$have
# Drop only the image staging just left, so nightly pulls do not fill the disk.
[ -n "$old" ] && [ "$old" != "$new" ] && docker rmi "$old" >>"$LOG" 2>&1
cd "$RIG/journeys" || exit 2
./run.sh >>"$LOG" 2>&1
status=$?
rev=$(python3 -c 'import rig; print(rig.image())')
passed=$(grep -c '^JOURNEY PASSED' "$LOG")
failed=$(grep '^JOURNEY FAILED' "$LOG" | cut -c1-200)
if [ "$status" -eq 0 ]; then
  text="Rig nightly: all $passed journeys passed on image $rev."
else
  text="Rig nightly: FAILED on image $rev ($passed passed, exit $status). $failed Log: $LOG"
fi
say "$text"
# Keep a month of logs.
find "$RIG/logs" -name '*.log' -mtime +30 -delete
exit $status
