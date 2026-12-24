# Virtual Klipper printers: real Klipper, Moonraker and printer configs on simulated boards.
# Targets: stock, u1, ad5x. Every source is pinned; see README.md for what they are.
FROM ghcr.io/mainsail-crew/virtual-klipper-printer@sha256:944e79f1bea8abd617ee3524633c74a2e97d2908d585cfca8e7f96dd84bd3811 AS base
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends make python3 binutils libc6-dev \
 && rm -rf /var/lib/apt/lists/* /home/printer/klipper /home/printer/simulavr \
 && /home/printer/python-env/bin/python -m pip install --no-cache-dir \
      cryptography==46.0.3 numpy==2.3.5 orjson==3.11.4 paho-mqtt==2.1.0 pyserial==3.5 \
 && printf '#!/bin/sh\n# fetch <repository> <commit> <directory> [path to keep]\nset -eu\ngit init -q "$3"; cd "$3"\ngit remote add origin "https://github.com/$1"\n[ -z "${4:-}" ] || git sparse-checkout set "$4"\ngit fetch -q --depth 1 --filter=blob:none origin "$2"\ngit checkout -q FETCH_HEAD\n' > /usr/local/bin/fetch \
 && chmod +x /usr/local/bin/fetch \
 && git config --system --add safe.directory '*'
COPY simmcu /rig/simmcu
COPY batch_check.py batch_klippy.py run_print.py entry.sh check.sh moonraker.conf /rig/
COPY bad_gcode /rig/bad_gcode
RUN chmod +x /rig/*.sh /rig/simmcu/apply.sh
ENTRYPOINT ["/rig/entry.sh"]

FROM base AS stock
RUN fetch Klipper3d/klipper f80637c298f8cfe7bf4c3fe57b5dbf7d40266e19 /home/printer/klipper \
 && /rig/simmcu/apply.sh /home/printer/klipper /rig && rm -rf /home/printer/klipper/out \
 && chown -R printer:printer /home/printer/klipper
COPY stock /rig/config
ENV BATCH_CONFIG=/rig/config/printer.cfg
USER printer

FROM base AS u1
RUN fetch Snapmaker/u1-klipper ec74215dee209a47fcde0f5db42894fd1d4f2532 /home/printer/klipper \
 && /rig/simmcu/apply.sh /home/printer/klipper /rig && rm -rf /home/printer/klipper/out \
 && ln -s /home/printer /home/lava && mkdir -p /userdata /home/printer/printer_data/klippy /home/printer/printer_data/gcodes \
 && chown -R printer:printer /home/printer/klipper /userdata /home/printer/printer_data
COPY u1 /rig/config
RUN python3 /rig/config/make_config.py /home/printer/klipper/lava /rig/config \
 && python3 /rig/config/make_config.py /home/printer/klipper/lava /rig/batch --batch \
 && chown -R printer:printer /rig/batch
ENV MCUS="mcu e0 e1 e2 e3" PYTHONPATH=/rig/config/python BATCH_CONFIG=/rig/batch/printer.cfg \
    ALLOW_UNKNOWN="SET_PRINT_AUTO_BED_LEVELING SET_TIME_LAPSE_CAMERA"
USER printer

FROM stock AS ad5x
USER root
# ZMod publishes the Python side of its Klipper fork; its boards speak mainline's protocol
RUN rm -rf /home/printer/klipper /rig/config \
 && fetch ghzserg/zmod_klipper f976e650857fb1d71c4c452b0e3feab8501c9ace /home/printer/klipper \
 && fetch ghzserg/z_ad5x a7e048808b9c0409812d39847b93e566b7323011 /opt/zmod \
 && fetch ghzserg/zmod 827ffa68bcebf90c1f429511f0cffdf49bbe144f /opt/zmod-docs Native_firmware/config/ad5x \
 && cp /opt/zmod/.shell/zmod*.py /opt/zmod/.shell/ens160.py /opt/zmod/.shell/gcode_shell_command.py /home/printer/klipper/klippy/extras/ \
 && cp /opt/zmod/.shell/virtual_sdcard_new.py /home/printer/klipper/klippy/extras/virtual_sdcard.py \
 && /rig/simmcu/apply.sh /home/printer/klipper /rig \
 && ln -sf bash /bin/sh \
 && chown -R printer:printer /home/printer/klipper
COPY ad5x /rig/config
RUN chmod +x /rig/config/prepare.sh
ENV MCUS="mcu eboard" ZMOD=/opt/zmod FACTORY=/opt/zmod-docs/Native_firmware/config/ad5x \
    EXTRA_PROGRAM="python3 /rig/config/fake_serial.py /tmp/ttyS4 /tmp/ttyS7" \
    BATCH_CONFIG=/usr/data/config/printer.cfg
USER printer
