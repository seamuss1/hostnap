#!/bin/bash
# Does hostnap understand a real systemd, a real SSH server and a real terminal? See README.md.
# Needs Docker, and nothing else from this computer. Everything is deleted afterwards.
#
#   bash tests/contract/run.sh [IMAGE [TEST...]]
#
# IMAGE is debian:12, debian:13 (default) or ubuntu:24.04. TEST is a name for unittest, for example
# check_remote.Answers.
# shellcheck disable=SC2016     # what stands in single quotes is for the shell in a container
set -euo pipefail
export MSYS_NO_PATHCONV=1       # Git Bash would take paths in a container for its own

case "${1:-}" in -*) sed -n '2,/^set -eu/{/^#/s/^# \{0,1\}//p;}' "$0"; exit 2 ;; esac
image=${1:-debian:13}
shift || true
if [ $# = 0 ]; then set -- check_remote check_connection check_claim_run; fi
source=$(cd "$(dirname "$0")/../.." && pwd)
prefix="hostnap-contract-$$"
tag="hostnap-contract:${image//[:\/]/.}"

docker build --quiet --build-arg "IMAGE=$image" --tag "$tag" - < "$source/tests/contract/Dockerfile" > /dev/null
remove() {
    docker rm --force --volumes "$prefix-controller" "$prefix-target" > /dev/null 2>&1 || true
    docker network rm "$prefix" > /dev/null 2>&1 || true
}
trap remove EXIT
docker network create "$prefix" > /dev/null
for machine in controller target; do
    docker run --detach --name "$prefix-$machine" --hostname "$machine" --network "$prefix" \
        --network-alias "$machine" --privileged --tmpfs /run --tmpfs /tmp "$tag" > /dev/null
done

inside() { docker exec --interactive "$prefix-$1" bash -c "$2"; }

for machine in controller target; do
    inside "$machine" 'for _ in {1..60}; do
            case $(systemctl is-system-running 2> /dev/null) in running | degraded) exit 0 ;; esac
            sleep 1
        done
        echo "systemd has not started" >&2; exit 1'
done
tar -C "$source" --exclude=__pycache__ -cf - src tests/contract \
    | inside controller 'mkdir /repo && tar -C /repo --no-same-owner -xf -'

# The login of hostnap. The key of the machine is taken from the machine itself, as the owner should.
inside controller 'mkdir -m 0700 /contract && ssh-keygen -q -t ed25519 -N "" -C hostnap -f /contract/key'
inside controller 'cat /contract/key.pub' | inside target 'read -r key
    for user in root backup1; do
        home=$(getent passwd "$user" | cut -d: -f6)
        install -d -m 0700 -o "$user" "$home/.ssh"
        echo "$key" > "$home/.ssh/authorized_keys"
        chown "$user" "$home/.ssh/authorized_keys"
    done'
inside target 'cut -d" " -f1,2 /etc/ssh/ssh_host_ed25519_key.pub' \
    | inside controller 'read -r key; echo "target $key" > /contract/known_hosts'

# The tests run in the controller. What only somebody outside can do to a machine, they ask for in a line.
coproc tests { docker exec --interactive --workdir /repo/tests/contract \
    --env PYTHONPATH=/repo/src --env PYTHONDONTWRITEBYTECODE=1 "$prefix-controller" \
    python3 -m unittest --verbose "$@"; }
# shellcheck disable=SC2154     # coproc sets tests_PID
from=${tests[0]} to=${tests[1]} process=$tests_PID
while read -r request <&"$from"; do
    case "$request" in
        pause | unpause | restart) docker "$request" "$prefix-target" > /dev/null ;;
        'cut the power') docker kill "$prefix-target" > /dev/null; docker start "$prefix-target" > /dev/null ;;
        *) printf '%s\n' "$request"; continue ;;
    esac
    echo "$request" >&"$to"
done
wait "$process"
