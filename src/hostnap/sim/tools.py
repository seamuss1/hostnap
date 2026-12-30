"""Executables named ``ipmitool``, ``ssh`` and ``ping`` that hand their command line to a running
simulator (``servers``), for tests that run hostnap as it is installed.

This module imports nothing else from the simulator, because hostnap starts these programs often.
"""
from __future__ import annotations

import http.client
import json
import os
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

TOOLS = ('ipmitool', 'ssh', 'ping')
_PASSED_ON = ('IPMITOOL_PASSWORD', 'IPMI_PASSWORD')


def install_tools(folder: Path, control: str) -> list[Path]:
    """Write the executables into ``folder``. ``control`` is the simulator's 'address:port'; it
    becomes part of the files, because hostnap starts its helpers with a nearly empty
    environment."""
    folder.mkdir(parents=True, exist_ok=True)
    this_file = shlex.quote(str(Path(__file__).resolve()))
    written = []
    for tool in TOOLS:
        path = folder / tool
        path.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -S {this_file} '
                        f'{shlex.quote(control)} {tool} "$@"\n', encoding='utf-8')
        path.chmod(0o755)
        written.append(path)
    return written


def main(argv: Sequence[str]) -> int:
    """Hand one command line to the simulator and repeat its answer."""
    control, *command = argv
    body = {'argv': command, 'stdin': sys.stdin.read() if command[0] == 'ssh' else '',
            'env': {name: os.environ[name] for name in _PASSED_ON if name in os.environ}}
    connection = http.client.HTTPConnection(control)
    try:
        connection.request('POST', '/run', json.dumps(body), {'Content-Type': 'application/json'})
        answer = json.load(connection.getresponse())
    except OSError as problem:
        print(f'{command[0]}: the simulator does not answer: {problem}', file=sys.stderr)
        return 255
    finally:
        connection.close()
    sys.stdout.write(answer['out'])
    sys.stderr.write(answer['err'])
    return int(answer['code'])


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
