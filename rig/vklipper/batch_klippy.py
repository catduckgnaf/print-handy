"""Start klippy for batch_check.py: klippy.py's own options, after the klippy directory.

Adds what batch mode lacks, without changing the Klipper tree:
- An extrusion needs a nozzle that was told to reach min_extrude_temp at some point. Batch mode has
  no temperatures, so stock Klipper lets every extrusion through.
- Snapmaker's older fork waits forever for board replies; mainline answers them with dummies.
- Snapmaker's fork keeps threads that never end, so leave without waiting for them.
"""
import collections
import logging
import os
import sys
import time
import traceback

sys.path.insert(0, sys.argv.pop(1))
import klippy  # noqa: E402
import mcu  # noqa: E402
import serialhdl  # noqa: E402
from extras import heaters  # noqa: E402

FLAG = "_can_extrude" if "_can_extrude" in open(heaters.__file__).read() else "can_extrude"
init, set_temp = heaters.Heater.__init__, heaters.Heater.set_temp


def cold_init(self, *args, **kwargs):
    init(self, *args, **kwargs)
    setattr(self, FLAG, self.min_extrude_temp <= 0.)


def warm_set_temp(self, degrees):
    set_temp(self, degrees)
    if degrees >= self.min_extrude_temp:
        setattr(self, FLAG, True)


class NoReply:
    """A query that is answered at once: zeros, and a working nozzle coil."""

    def __init__(self, _serial, _name, _oid=None):
        pass

    def get_response(self, *_args, **_kwargs):
        return collections.defaultdict(int, {"response": bytes(64), "read": b"", "capture_freq": 1400000,
                                             "#sent_time": 0., "#receive_time": 0.})


heaters.Heater.__init__, heaters.Heater.set_temp = cold_init, warm_set_temp
if not hasattr(mcu, "DummyResponse"):
    serialhdl.SerialRetryCommand = mcu.RetryAsyncCommand = NoReply

code = 0
try:
    klippy.main()
except SystemExit as exc:
    code = exc.code or 0
except BaseException:
    code = 1
    logging.error(traceback.format_exc())
    print(traceback.format_exc(), file=sys.stderr)
time.sleep(.3)
os._exit(code & 255 if isinstance(code, int) else 1)
