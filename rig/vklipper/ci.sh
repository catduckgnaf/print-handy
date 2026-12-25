#!/bin/bash
# The CI side of the batch check (klipper-accepts-gcode in .github/workflows/ci.yml). The images are built.
#   ci.sh selftest           each image rejects its bad files and accepts genuine recordings
#   ci.sh samples <dir>      each image accepts the files slice_samples.py wrote for its printer
set -euo pipefail
cd "$(dirname "$0")/../.."

check() { # image, folder, then arguments of check.sh
    local image=$1 folder=$2
    shift 2
    docker run --rm --entrypoint /rig/check.sh -v "$folder:/gcode:ro" "vklipper-$image" "$@" \
        | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
}

failed=0
case ${1:-} in
selftest)
    recorded=$(mktemp -d)
    trap 'rm -rf "$recorded"' EXIT
    chmod 755 "$recorded"
    cp tests/printers/fixtures/u1_native/*.gcode "$recorded/"
    sed 's/@BED@/60/g; s/@NOZZLE@/220/g' tests/fixtures/printers/ad5x_zmod/silk_pla_slot2_sliced.gcode.txt \
        > "$recorded/ad5x.gcode"
    check u1 "$recorded" --selftest || failed=1
    check ad5x "$recorded" --selftest || failed=1
    check u1 "$recorded" /gcode/{benchy_t1_orca251,four_tool_pla_orca242,petg_t0_orca242,single_filament_t0_orca251}.gcode || failed=1
    check ad5x "$recorded" /gcode/ad5x.gcode || failed=1
    ;;
samples)
    samples=$(realpath "$2")
    for pair in u1=snapmaker.u1 ad5x=flashforge.ad5x; do
        files=("$samples/${pair#*=}"*.gcode)
        [ -e "${files[0]}" ] || { echo "::error::no sliced sample for ${pair#*=} in $2"; failed=1; continue; }
        check "${pair%%=*}" "$samples" "${files[@]/#$samples//gcode}" || {
            echo "::error::${pair%%=*}: Klipper rejected G-code Print Handy sliced, see the REJECTED lines"
            failed=1
        }
    done
    ;;
*)
    sed -n '2,4p' "$0"
    exit 2
    ;;
esac
exit $failed
