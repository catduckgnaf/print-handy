#!/bin/sh
# Batch check of G-code files in one of the images; no printer needs to run:
#   docker run --rm --entrypoint /rig/check.sh -v "$PWD:/gcode:ro" vklipper-u1 /gcode/part.gcode
set -eu
export BOARDS="$(echo " ${MCUS:-mcu} " | sed 's/ mcu / /')"
mkdir -p /home/printer/printer_data/gcodes 2>/dev/null || true
[ ! -x /rig/config/prepare.sh ] || sudo -E /rig/config/prepare.sh
exec python3 /rig/batch_check.py "$BATCH_CONFIG" "$@"
