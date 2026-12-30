"""Prints the part of CHANGELOG.md about one version, and how to check the downloaded files.

    GITHUB_REPOSITORY=owner/name python3 packaging/ci/release_notes.py 0.1.0
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

CHECK = '''
---

To check a file after the download: `sha256sum --check --ignore-missing SHA256SUMS`. With the
GitHub command line, `gh attestation verify FILE --repo {repository}` also shows that it was
built from this source.
'''


def notes(changelog: str, version: str, repository: str) -> str:
    found = re.search(rf'^## {re.escape(version)} - \S+\n(.*?)(?=^## |\Z)', changelog,
                      re.MULTILINE | re.DOTALL)
    if found is None:
        raise SystemExit(f'CHANGELOG.md says nothing about version {version}.')
    return found[1].strip() + '\n' + CHECK.format(repository=repository)


if __name__ == '__main__':
    print(notes(Path('CHANGELOG.md').read_text(encoding='utf-8'), sys.argv[1],
                os.environ['GITHUB_REPOSITORY']), end='')
