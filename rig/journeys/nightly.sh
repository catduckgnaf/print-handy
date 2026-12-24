#!/bin/sh
# Nightly rig run: move staging to the newest nightly image, run every journey, and post the
# result in the test room. Meant for a systemd user timer on the rig machine; safe to run by hand.
RIG="$HOME/ph-rig"
LOG="$RIG/logs/$(date +%Y-%m-%d_%H%M).log"
mkdir -p "$RIG/logs"
cd "$RIG/staging" || exit 2
old=$(docker inspect ph-rig-staging --format '{{.Image}}' 2>/dev/null)
{
  docker compose pull -q combined
  docker compose up -d
  for i in $(seq 1 40); do
    [ "$(docker inspect ph-rig-staging --format '{{.State.Health.Status}}' 2>/dev/null)" = healthy ] && break
    sleep 5
  done
  for port in 7125 7126; do curl -s -m 10 -X POST "http://127.0.0.1:$port/_sim/reset" >/dev/null; done
  sleep 20
} >>"$LOG" 2>&1
new=$(docker inspect ph-rig-staging --format '{{.Image}}' 2>/dev/null)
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
python3 -c 'import sys, rig; rig.notice(sys.argv[1])' "$text" >>"$LOG" 2>&1
# Keep a month of logs.
find "$RIG/logs" -name '*.log' -mtime +30 -delete
exit $status
