# shellcheck shell=bash
# Helpers of the tests that run inside the container. They change the system they run in.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1 DEBIAN_FRONTEND=noninteractive

step() { printf '\n=== %s\n' "$*"; }

fail() {
    printf 'FAILED: %s\n' "$*" >&2
    journalctl -u hostnapd --no-pager -n 60 >&2 || true
    exit 1
}

expect() {      # what it means, then a command that has to succeed
    local meaning=$1
    shift
    "$@" > /tmp/expect.log 2>&1 || { cat /tmp/expect.log >&2; fail "$meaning"; }
    printf 'ok: %s\n' "$meaning"
}

refute() {      # what it means, then a command that has to fail
    local meaning=$1
    shift
    if "$@" > /tmp/expect.log 2>&1; then cat /tmp/expect.log >&2; fail "$meaning"; fi
    printf 'ok: %s\n' "$meaning"
}

within() {      # seconds, what it means, then a command that has to succeed before the time is up
    local seconds=$1 meaning=$2 end=$((SECONDS + $1))
    shift 2
    until "$@" > /tmp/expect.log 2>&1; do
        if ((SECONDS >= end)); then cat /tmp/expect.log >&2; fail "$meaning (not within $seconds s)"; fi
        sleep 1
    done
    printf 'ok: %s\n' "$meaning"
}

said() { grep -qF -- "$1" "${2:-/tmp/output}"; }
state_is() { [[ $(systemctl is-active hostnapd.service) == "$1" ]]; }
main_pid() { systemctl show --property=MainPID --value hostnapd.service; }
mode_of() { [[ $(stat --format='%a %U:%G' "$1") == "$2" ]]; }

ask() {         # a key of "hostnap status"
    hostnap --json status | python3 -c "import json, sys; print(json.load(sys.stdin)['$1'])"
}
phase_is() { [[ $(ask phase) == "$1" ]]; }
mode_is() { [[ $(ask mode) == "$1" ]]; }

wait_for_systemd() {
    local tries
    for ((tries = 0; tries < 60; tries++)); do
        case "$(systemctl is-system-running 2> /dev/null || true)" in running | degraded) return ;; esac
        sleep 1
    done
    fail 'systemd has not started'
}

# The simulated machines, from a copy of the source that no installation touches. Loopback addresses
# always answer the real ping, so stand-ins for ping and ssh go where hostnapd looks first.
start_simulator() {
    systemd-run --quiet --unit=simulator --setenv=PYTHONPATH=/test/src --setenv=PYTHONDONTWRITEBYTECODE=1 \
        python3 -m hostnap simulate --serve --folder /simulated
    within 60 'the simulated machines run' test -e /simulated/start-hostnapd
    mkdir -p /usr/local/lib/stand-ins
    cp /simulated/tools/* /usr/local/lib/stand-ins/
    ln -sf /usr/local/lib/stand-ins/ping /usr/local/lib/stand-ins/ssh /usr/local/sbin/
}

# What "hostnap setup" would write for them, with the paths of an installation.
write_configuration() {
    local file
    for file in proxmox-token ipmi-password ssh-key known_hosts; do
        install -o hostnap -g hostnap -m 0600 "/simulated/$file" "/etc/hostnap/$file"
    done
    sed -e '/^state_dir = /d' -e '/^socket = /d' -e 's#/simulated/tools/#/usr/local/lib/stand-ins/#' \
        -e 's#/simulated/#/etc/hostnap/#' /simulated/hostnap.toml > /etc/hostnap/hostnap.toml
    chmod 0644 /etc/hostnap/hostnap.toml
}
