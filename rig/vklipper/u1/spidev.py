"""Stand-in for the spidev module: an SPI bus with nothing on it, so the U1's RFID reader finds no tags."""


class SpiDev:
    max_speed_hz = mode = 0

    def open(self, *_args):
        pass

    def close(self):
        pass

    def xfer(self, data, *_args):
        return [0] * len(data)

    xfer2 = xfer

    def writebytes(self, _data):
        pass

    def readbytes(self, count):
        return [0] * count
