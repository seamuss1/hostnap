#!/bin/bash
# The proof that a clean installation works, on real networks and with a real systemd. See README.md.
#
#   tests/acceptance/run.sh FILE.deb [DEBIAN ...]       everything, on Debian 12 and 13 at the same time
#   tests/acceptance/run.sh --only LAB FILE.deb [...]   one lab alone, such as "fronts" (may be repeated)
#   tests/acceptance/run.sh --list                      the labs and what each of them shows
#   tests/acceptance/run.sh --clean                     remove what a killed run has left behind
#
# It needs Docker, and Python 3.11 or newer on this computer.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
for python in python3 python; do
    if "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2> /dev/null; then
        PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 exec "$python" -u "$here/runner.py" "$@"
    fi
done
echo 'This test needs Python 3.11 or newer.' >&2
exit 2
