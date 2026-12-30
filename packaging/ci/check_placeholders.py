"""Fails if the source names a stand-in where the address of the repository or of its maintainer belongs.

    python3 packaging/ci/check_placeholders.py [FOLDER]

A release is not made with them.
"""
from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

from check_addresses import SKIPPED, files

# Put together, so that they are not found or replaced here.
PLACEHOLDERS = {'OWNER' '/hostnap': 'the address of the repository',
                'hostnap' '@example.org': 'the mail address of the maintainer'}


def problems(root: Path) -> Iterator[str]:
    for path in files(root):
        if path.suffix in SKIPPED:
            continue
        for number, line in enumerate(path.read_text(encoding='utf-8', errors='replace').splitlines(), 1):
            for placeholder, what in PLACEHOLDERS.items():
                if placeholder in line:
                    yield f'{path.relative_to(root)}:{number}: {placeholder} stands for {what}'


def main(root: Path) -> int:
    found = list(problems(root))
    if found:
        print(*found, 'Put the real address in each of these places.', sep='\n')
    return 1 if found else 0


if __name__ == '__main__':
    raise SystemExit(main(Path(sys.argv[1] if len(sys.argv) > 1 else '.').resolve()))
