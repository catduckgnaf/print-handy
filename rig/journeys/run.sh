#!/bin/sh
# Run every journey (or the ones named) against the staging bot. Exit code 0 only if all pass.
# One run at a time: two testers in one room answer each other's questions.
exec 9>/tmp/ph-rig-journeys.lock; flock -n 9 || { echo "another journey run is in progress"; exit 3; }
cd "$(dirname "$0")" || exit 2
[ $# -gt 0 ] || set -- u1_single_color u1_pause_resume u1_cancel u1_runout ad5x_single_color
fail=0
echo "image revision: $(python3 -c 'import rig; print(rig.image())')"
for j in "$@"; do
  echo "== $j"
  python3 "$j.py" || { fail=1; curl -s -X POST http://127.0.0.1:7126/_sim/reset >/dev/null; curl -s -X POST http://127.0.0.1:7125/_sim/reset >/dev/null; echo "  (simulators reset after the failure)"; }
done
exit $fail
