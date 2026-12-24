#!/bin/sh
# Lay ZMod out the way its own installer (z_ad5x .shell/fix_config.sh) does for an AD5X running
# ZMod's Klipper without the stock screen (display_off). $ZMOD is a checkout of ghzserg/z_ad5x,
# $FACTORY the ad5x folder of ghzserg/zmod's Native_firmware/config. Needs root for /usr and /dev.
set -eu
conf=/usr/data/config
mkdir -p $conf/mod $conf/mod_data /usr/data/zmod /usr/data/logs /usr/prog/config /usr/data/gcodes
ln -sfn "$ZMOD" /usr/data/zmod/zmod
t=/usr/data/zmod/zmod/translate/en
link() { ln -sfn "$2" "$conf/mod/$1"; }
link shell.cfg /usr/data/zmod/zmod/shell.cfg
link KAMP /usr/data/zmod/zmod/KAMP
for f in base base_mod base_display_off base_klippernew ad5x_config_native ad5x_config_off; do link $f.cfg $t/$f.cfg; done
link client.cfg $t/base_client.cfg
link generic.cfg $t/ad5x_generic.cfg
link klippernew.cfg $t/ad5x_klippernew.cfg
link display_off.cfg $t/ad5x_display_off.cfg
printf '[zmod]\nlanguage: en\n' > $conf/mod_data/lang.cfg
for f in nozzle user plugins; do : > $conf/mod_data/$f.cfg; done
printf '[Variables]\nklippernew = 1\ndisplay_off = 1\nmotion_sensor = 0\n' > $conf/mod_data/variables.cfg
echo '[1, 2, 3, 4]' > $conf/mod_data/file.json
cp "$FACTORY/printer.base.cfg" $conf/printer.base.cfg
sed -e '/^\[include printer.base.cfg\]/a [include ./mod/klippernew.cfg]\n[include ./mod/display_off.cfg]\n[include ./mod_data/plugins.cfg]\n[include ./mod_data/user.cfg]' \
    "$FACTORY/printer.cfg" > $conf/printer.cfg
sed -i 's|/dev/ttyS5|/tmp/mcu_eboard|; s|/dev/ttyS2|/tmp/mcu_mcu|' $conf/printer.base.cfg
# The installer's own conversions for its newer Klipper
sed -i -e 's|^max_accel_to_decel.*|minimum_cruise_ratio: 0.5|' -e '/^\[fan_generic pcb_fan\]/,/^$/d' $conf/printer.base.cfg
printf '\n[controller_fan driver_fan]\npin:PA5\nfan_speed: 1.0\nidle_timeout: 30\nstepper: stepper_x, stepper_y, stepper_z\n' >> $conf/printer.base.cfg
# What the stock firmware keeps about the slots, with the same spools the sample files are sliced for
cat > /usr/prog/config/Adventurer5M.json <<'JSON'
{"general": {"printerSerialNumber": "SIMULATED", "lanCode": "00000000"},
 "FFMInfo": {"channel": 1,
  "ffmType1": "PLA", "ffmColor1": "#FFFFFF", "ffmType2": "PLA", "ffmColor2": "#FF00FF",
  "ffmType3": "PLA", "ffmColor3": "#000000", "ffmType4": "PLA", "ffmColor4": "#067749"},
 "leftExtruderOffset": {"zProbeOffset": 0.0, "xOffset": 0.0, "yOffset": 0.0, "CutXOffset": 5.0, "CutYOffset": 15.0}}
JSON
if [ -n "${1:-}" ]; then # the live printer: Moonraker and Klipper look in printer_data
    cp "$1/config/moonraker.conf" /tmp/moonraker.conf && cp /tmp/moonraker.conf $conf/
    rm -rf "$1/config" "$1/gcodes"
    ln -s $conf "$1/config"
    ln -s /usr/data/gcodes "$1/gcodes"
else
    # Batch mode: ZMod's SD card reader turns T<n> into a filament change, but batch mode does not go
    # through it. Accept the tool numbers a four slot AD5X has and change nothing.
    for n in 0 1 2 3; do printf '[gcode_macro T%s]\ngcode:\n    # stub\n\n' $n; done >> $conf/mod_data/user.cfg
    printf 'check_md5 = 0\nforce_md5 = 0\n' >> $conf/mod_data/variables.cfg # there is no file to check
    : > /tmp/simworld && truncate -s 64 /tmp/simworld
    SIM_SHM=/tmp/simworld SIM_SPEED=1000 python3 "$(dirname "$0")/fake_serial.py" /tmp/ttyS4 /tmp/ttyS7 >/dev/null 2>&1 &
fi
ln -sfn /tmp/ttyS4 /dev/ttyS4
ln -sfn /tmp/ttyS7 /dev/ttyS7
chown -R 1000:1000 /usr/data /usr/prog
