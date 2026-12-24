"""python -m moonraker_sim --printer ad5x_zmod:7125 [--printer snapmaker_u1:7126]"""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

from . import personality
from .api import Api
from .printer import Printer
from .server import Server


async def serve(name, port, *, data, speed=30.0, spoolman_url="", host="0.0.0.0"):
    """Start one simulated printer; returns (printer, port, ticker task, server)."""
    printer = Printer(personality.load(name), data, speed=speed, spoolman_url=spoolman_url)
    server = Server(Api(printer))
    port = await server.start(host, port)
    print(f"{printer.personality.title} on :{port}, {speed:g}x speed", flush=True)
    return printer, port, asyncio.create_task(printer.tick()), server


async def main(options):
    tickers = []
    for chosen in options.printer:
        name, _, port = chosen.rpartition(":")
        _printer, _port, ticker, _server = await serve(
            name, int(port), data=Path(options.data) / Path(name).stem, speed=options.speed,
            spoolman_url=options.spoolman_url, host=options.host)
        tickers.append(ticker)
    await asyncio.gather(*tickers)  # a ticker that dies takes the process down, so it is noticed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="moonraker_sim", description="Simulated Moonraker printers.")
    parser.add_argument("--printer", action="append", required=True, metavar="PERSONALITY:PORT",
                        help="a name from personalities/ or a .toml path; repeat for more printers")
    parser.add_argument("--data", default=os.environ.get("SIM_DATA", "data"),
                        help="folder for uploads, history and the database (SIM_DATA)")
    parser.add_argument("--speed", type=float, default=float(os.environ.get("SIM_SPEED", 30)),
                        help="printer seconds per wall second (SIM_SPEED, default 30)")
    parser.add_argument("--spoolman-url", default=os.environ.get("SIM_SPOOLMAN_URL", ""),
                        help="the Spoolman a printer with the component charges (SIM_SPOOLMAN_URL)")
    parser.add_argument("--host", default="0.0.0.0")
    try:
        asyncio.run(main(parser.parse_args()))
    except KeyboardInterrupt:
        pass
