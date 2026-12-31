#!/bin/sh
# Cuts the power at every side effect, where the ordinary tests take a sample. About 40 hours of one
# processor, so it uses all that there are. For the container of tests/dev.Dockerfile:
#
#   sh tests/all_cuts.sh          all of it
#   sh tests/all_cuts.sh 3/8      the third of eight parts, for eight machines
#
# Whatever fails is shown with the case that repeats it, and the exit code is not 0 then.
set -eu

part=${1:-1/1}
number=${part%/*} parts=${part#*/}
if ! { [ "$number" -ge 1 ] && [ "$number" -le "$parts" ]; } 2> /dev/null; then
    echo 'The part must be written like 3/8.' >&2
    exit 2
fi

export HOSTNAP_ALL_CUTS=1
{
    for piece in $(seq 64); do
        echo "env HOSTNAP_PIECE=$piece/64 python -m unittest tests/test_crashes*.py tests/test_random.py"
    done
    # These know no pieces, so each of their tests runs alone.
    python - <<'END'
import unittest
def tests(suite):
    for one in suite:
        yield from tests(one) if isinstance(one, unittest.TestSuite) else [one.id()]
for name in ('days_crash', 'days_random', 'engine_crash', 'backup_crash', 'answer_days'):
    for one in tests(unittest.defaultTestLoader.loadTestsFromName(f'tests.test_{name}')):
        print('python -m unittest', one)
END
} | awk -v number="$number" -v parts="$parts" 'NR % parts == number % parts' \
    | xargs -d '\n' -P "$(nproc)" -I '{}' sh -c '
        log=$(mktemp)
        if {} > "$log" 2>&1; then echo "ok      {}"; exit; fi
        # In one piece, because the others write at the same time.
        { echo "FAILED  {}"; cat "$log"; } > "$log.told"
        cat "$log.told"
        exit 1'
