"""What the demo container runs: the simulated machines, the real hostnapd, and its status page.

hostnapd shows its page without a token only to programs on its own machine, and a browser outside
the container is none. So this program passes port 8080 on to the page. That is right for a page
about machines that do not exist, and for nothing else.
"""
from __future__ import annotations

import asyncio
import contextlib
import signal
import sys
from asyncio import StreamReader, StreamWriter
from pathlib import Path

FOLDER = Path.home() / 'demo'
PAGE = ('127.0.0.1', 8081)
OUTSIDE = ('0.0.0.0', 8080)
WELCOME = '''
The demo runs. "titan" is a simulated host, and hostnap looks after it.

  The status page:       http://localhost:8080
  Ask hostnap:           docker exec -it hostnap-demo hostnap why
  Show that it works:    docker exec -it hostnap-demo hostnap drill
'''


async def copy(source: StreamReader, target: StreamWriter) -> None:
    with contextlib.suppress(OSError):
        while data := await source.read(65536):
            target.write(data)
            await target.drain()
        target.write_eof()


async def pass_on(reader: StreamReader, writer: StreamWriter) -> None:
    with contextlib.closing(writer), contextlib.suppress(OSError):
        page_reader, page_writer = await asyncio.open_connection(*PAGE)
        with contextlib.closing(page_writer):
            await asyncio.gather(copy(reader, page_writer), copy(page_reader, writer))


async def furnished(machines: asyncio.subprocess.Process) -> Path:
    """The program that starts hostnapd, once the simulated machines have written it."""
    starter = FOLDER / 'start-hostnapd'
    while not starter.exists():
        if machines.returncode is not None:
            raise SystemExit('The simulated machines could not be started.')
        await asyncio.sleep(0.2)
    with (FOLDER / 'hostnap.toml').open('a', encoding='utf-8') as file:
        file.write(f'listen = "{PAGE[0]}:{PAGE[1]}"\n')     # its last table is [api]
    return starter


async def main() -> int:
    """Until somebody stops the container, or one of the two programs ends."""
    stopped = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stopped.set)
    machines = await asyncio.create_subprocess_exec(
        sys.executable, '-m', 'hostnap', 'simulate', '--serve', '--folder', str(FOLDER),
        stdout=asyncio.subprocess.DEVNULL)
    running = [machines]
    try:
        running.append(await asyncio.create_subprocess_exec(str(await furnished(machines))))
        await asyncio.start_server(pass_on, *OUTSIDE)
        print(WELCOME)
        ends = [asyncio.create_task(one.wait()) for one in running]
        await asyncio.wait([*ends, asyncio.create_task(stopped.wait())],
                           return_when=asyncio.FIRST_COMPLETED)
        return 0 if stopped.is_set() else 1
    finally:
        for one in reversed(running):       # hostnapd first, or it would report that all is gone
            with contextlib.suppress(ProcessLookupError):
                one.terminate()
            await one.wait()


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
