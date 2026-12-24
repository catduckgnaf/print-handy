#!/bin/bash
# Start the simulated MCUs, Klipper, Moonraker and the dummy webcam.
#   MCUS       boards to simulate, main one first (default "mcu")
#   SIM_SPEED  simulated seconds per real second (default 1)
#   TRUSTED_CLIENTS  networks that may use Moonraker without a login, besides the container's own
# /rig/config is copied over printer_data/config at every start, so a container always
# comes up with the printer the repo describes.
set -eu
data=/home/printer/printer_data
export SIM_WORLD=/rig/config/world.txt SIM_SHM=/dev/shm/simworld SIM_SPEED=${SIM_SPEED:-1}
sudo mkdir -p "$data"
sudo chown printer:printer "$data"
mkdir -p "$data"/{config,logs,gcodes,comms,database}
rm -f "$SIM_SHM" # a restart is a power cycle
cp -r /rig/config/. "$data/config/"
sed "s|WEBCAM|${WEBCAM:-http://localhost:8110}|" /rig/moonraker.conf > "$data/config/moonraker.conf"
for net in $(ip -o -4 route show scope link | cut -d' ' -f1) ${TRUSTED_CLIENTS:-}; do
    sed -i "/^trusted_clients:/a\\    $net" "$data/config/moonraker.conf"
done
[ ! -x /rig/config/prepare.sh ] || sudo -E /rig/config/prepare.sh "$data"

conf=/tmp/supervisord.conf
printf '[supervisord]\nnodaemon=true\nlogfile=/dev/null\nlogfile_maxbytes=0\npidfile=/tmp/supervisord.pid\n' > "$conf"
program() { # name, priority, command
    printf '[program:%s]\npriority=%s\ncommand=%s\ndirectory=/home/printer\nautorestart=true\nstdout_logfile=/dev/fd/1\nstdout_logfile_maxbytes=0\nredirect_stderr=true\n' "$1" "$2" "$3" >> "$conf"
}
for m in ${MCUS:-mcu}; do
    program "mcu-$m" 1 "env SIM_MCU=$m /rig/klipper.elf -I /tmp/mcu_$m"
done
[ -z "${EXTRA_PROGRAM:-}" ] || program extra 2 "$EXTRA_PROGRAM"
py=/home/printer/python-env/bin/python
program klipper 5 "$py /home/printer/klipper/klippy/klippy.py $data/config/printer.cfg -l $data/logs/klippy.log -a $data/comms/klippy.sock"
program moonraker 6 "$py /home/printer/moonraker/moonraker/moonraker.py -d $data"
program webcam 7 "env LD_LIBRARY_PATH=/home/printer/mjpg-streamer /home/printer/mjpg-streamer/mjpg_streamer -i 'input_file.so -e -d 0.8 -f /home/printer/mjpg_streamer_images' -o 'output_http.so -w /home/printer/mjpg-streamer/www'"
exec supervisord -c "$conf"
