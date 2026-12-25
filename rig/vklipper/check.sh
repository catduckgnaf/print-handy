#!/bin/sh
# Batch check of G-code files in one of the images; no printer needs to run:
#   docker run --rm --entrypoint /rig/check.sh -v "$PWD:/gcode:ro" vklipper-u1 /gcode/part.gcode
# With --selftest it runs the image's own bad files instead and fails if Klipper accepts one.
set -eu
export BOARDS="$(echo " ${MCUS:-mcu} " | sed 's/ mcu / /')"
mkdir -p /home/printer/printer_data/gcodes 2>/dev/null || true
[ ! -x /rig/config/prepare.sh ] || sudo -E /rig/config/prepare.sh
[ "${1:-}" != --selftest ] || set -- --bad /rig/config/bad_gcode/*.gcode
first=
[ "${1:-}" != --bad ] || { first=--bad; shift; }
exec python3 /rig/batch_check.py $first "$BATCH_CONFIG" "$@"
