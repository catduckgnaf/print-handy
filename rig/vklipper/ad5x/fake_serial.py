#!/usr/bin/env python3
"""The two serial devices ZMod talks to on an AD5X: the filament changer (IFS) and the load cell.

Written from what ZMod's zmod_ifs.py and zmod_tenz.py send and accept, not from a real device, so it
proves ZMod's side of the conversation only. Four slots are loaded and slot 1 is in the head.

    fake_serial.py <IFS link> <load cell link>
"""
import mmap
import os
import pty
import re
import select
import struct
import sys
import time
import tty

READY, LOADING, UNLOADING, CLAMPED = 5, 11, 15, 7
TUBE_MM = 900           # from the changer to the head's filament sensor
WITH, WITHOUT = 3700, 2048  # the sensor's ADC reading, see world.txt
SPEED = float(os.environ.get("SIM_SPEED", "1"))


class Head:
    """The head's filament sensor: slot 0 of the simulated world's shared inputs."""

    def __init__(self, path):
        while not os.path.exists(path) or os.path.getsize(path) < 64:
            time.sleep(0.1)
        with open(path, "r+b") as handle:
            self.map = mmap.mmap(handle.fileno(), 64)

    def show(self, filament):
        struct.pack_into("i", self.map, 4, WITH if filament else WITHOUT)


class Ifs:
    def __init__(self, head):
        self.head, self.at = head, {1: TUBE_MM + 40.0, 2: 0.0, 3: 0.0, 4: 0.0}
        self.move, self.clamped, self.channel = None, 0, 1
        self.last = time.monotonic()

    def tick(self):
        now = time.monotonic()
        step, self.last = (now - self.last) * SPEED, now
        if self.move:
            channel, left, speed = self.move
            part = min(abs(left), speed / 60 * step)
            self.at[channel] = max(0.0, self.at[channel] + (part if left > 0 else -part))
            left -= part if left > 0 else -part
            self.move = (channel, left, speed) if abs(left) > 0.01 else None
        self.head.show(any(at >= TUBE_MM for at in self.at.values()))

    def state(self):
        if self.move:
            return (LOADING if self.move[1] > 0 else UNLOADING) + 11 * (self.move[0] - 1)
        return READY

    def answer(self, line):
        found = re.match(r"F(\d+)(?:\s+C(\d*))?(?:\s+L(\d+))?(?:\s+S(\d+))?", line)
        if not found:
            return "error"
        code, channel = int(found.group(1)), int(found.group(2) or 0)
        length, speed = float(found.group(3) or 0), float(found.group(4) or 1200)
        if code == 10:
            self.move, self.channel = (channel, length, speed), channel
            return f"F10 ok. FFS channel {channel} feeding."
        if code == 11:
            self.move = (channel, -length, speed)
            return f"F11 ok. FFS channel {channel} exiting."
        if code == 13:
            return (f"F13 ok. FFS_state: {self.state()} silk_state: 15 stall_state: 15 chan: {self.channel} "
                    "ffs_channels_insert: 0 channel_count: 4")
        if code == 15:
            return "F15 ok."
        if code == 18:
            self.clamped, self.move = 0, None
            return "F18 ok"
        if code == 19:
            return "F19 ok. simulated IFS"
        if code == 112:
            self.move = None
            return "F112 ok."
        if code == 39:  # ZMod releases the filament in the middle of a feed and expects "ready" at once
            self.clamped, self.move = 0, None
            return f"F39 ok. FFS channel {channel} release."
        self.clamped = channel
        return f"F{code} ok. chan {channel}."


class LoadCell:
    grams = 1.0

    def tick(self):
        pass

    def answer(self, _line):
        self.grams = 3.0 - self.grams  # a tare waits for the reading to change
        return f"{self.grams:.1f} g"


def port(link):
    ours, theirs = pty.openpty()
    tty.setraw(theirs)
    if os.path.islink(link):
        os.unlink(link)
    os.symlink(os.ttyname(theirs), link)
    os.chmod(os.ttyname(theirs), 0o666)
    return ours, theirs  # theirs stays open so a reader closing the port does not end it


def main():
    devices = {}
    for link, device in ((sys.argv[1], Ifs(Head(os.environ.get("SIM_SHM", "/dev/shm/simworld")))),
                         (sys.argv[2], LoadCell())):
        ours, theirs = port(link)
        devices[ours] = [device, b"", theirs]
    while True:
        for fd in select.select(list(devices), [], [], 0.05)[0]:
            devices[fd][1] += os.read(fd, 256)
        for fd, entry in devices.items():
            entry[0].tick()
            while b"\n" in entry[1]:
                line, entry[1] = entry[1].split(b"\n", 1)
                line = line.strip(b"\xff\r ").decode(errors="replace")
                os.write(fd, (entry[0].answer(line) + "\r\n").encode())


if __name__ == "__main__":
    main()
