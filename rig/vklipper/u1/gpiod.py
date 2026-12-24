"""Stand-in for the gpiod module: host GPIO lines that accept everything (the U1's RFID reader resets)."""
LINE_REQ_DIR_OUT = 1


class Line:
    def request(self, **_kwargs):
        pass

    def set_value(self, _value):
        pass

    def release(self):
        pass


class Chip:
    def __init__(self, _name):
        pass

    def get_line(self, _offset):
        return Line()
