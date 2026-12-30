#!/bin/sh
# Installs hostnap from this folder, for distributions without the Debian package. On Debian, Ubuntu
# and Raspberry Pi OS use the package instead: it can be upgraded and removed like any other.
#
#   sudo packaging/install.sh               install, or upgrade to the version in this folder
#   packaging/install.sh --dry-run          only say what would be done
#   sudo packaging/install.sh --uninstall   remove the program; configuration and state stay
#
# It needs systemd and Python 3.11 or newer, takes nothing from the network, and writes to:
#   /usr/local/lib/hostnap, /usr/local/bin/hostnap, /usr/local/sbin/hostnapd
#   /usr/local/share/man, /usr/local/share/bash-completion
#   /etc/systemd/system/hostnapd.service and hostnapd-retry.timer
#   /etc/hostnap               only for root and the service; "hostnap setup" writes to it
# The service gets a user of its own, "hostnap". It starts only when there is a configuration.
# For packagers: with DESTDIR=folder the files go below that folder, not compiled, and nothing else
# happens.
set -eu
umask 022

source=$(cd "$(dirname "$0")/.." && pwd)
root=${DESTDIR:-}
library=/usr/local/lib/hostnap
command=/usr/local/bin/hostnap
daemon=/usr/local/sbin/hostnapd
completion=/usr/local/share/bash-completion/completions/hostnap
manuals=/usr/local/share/man
unit=/etc/systemd/system/hostnapd.service
timer=/etc/systemd/system/hostnapd-retry.timer
configuration=/etc/hostnap/hostnap.toml
packaged=/usr/sbin/hostnapd             # there when the Debian package is installed

. "$source/packaging/database.sh"

say() { printf '%s\n' "$*"; }
stop() { printf '%s\n' "$*" >&2; exit 1; }

# Every change goes through here, so that --dry-run cannot miss one.
run() {
    say "  $*"
    [ "$dry" = yes ] || "$@"
}

find_python() {
    for python in python3 python3.14 python3.13 python3.12 python3.11; do
        found=$(command -v "$python") || continue
        if "$found" -I -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
            say "$found"
            return
        fi
    done
    stop 'hostnap needs Python 3.11 or newer, and there is none on this machine.'
}

# A folder that is prepared completely and then put in place, so that a full disk or a power cut never
# leaves half a program behind.
prepare() {
    mkdir -p "$draft/library" "$draft/man1" "$draft/man8"
    cp -R "$source/src/hostnap" "$draft/library/"
    find "$draft/library" -name __pycache__ -prune -exec rm -rf {} +
    for name in hostnap hostnapd; do
        sed -e "1s|.*|#!$python -I|" -e "s|/usr/share/hostnap|$library|" \
            "$source/packaging/bin/$name" > "$draft/$name"
    done
    sed "s|/usr/sbin/hostnapd|$daemon|" "$source/packaging/hostnapd.service" > "$draft/hostnapd.service"
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=$source/src "$python" "$source/packaging/generate.py" man "$draft"
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=$source/src "$python" "$source/packaging/generate.py" \
        completion "$draft/completion"
    if [ -z "$root" ]; then
        "$python" -I -m compileall -q -s "$draft/library" -p "$library" "$draft/library"
    fi
    chmod -R go-w,a+rX "$draft/library"
}

put_files() {
    say 'Files:'
    run mkdir -p "$root${library%/*}"
    run rm -rf "$root$library.new"
    # With their times (-p): a compiled module counts only as long as the time of its source fits.
    run cp -Rp "$draft/library" "$root$library.new"
    run rm -rf "$root$library"
    run mv "$root$library.new" "$root$library"
    run install -D -m 0755 "$draft/hostnap" "$root$command"
    run install -D -m 0755 "$draft/hostnapd" "$root$daemon"
    run install -D -m 0644 "$draft/hostnap.1" "$root$manuals/man1/hostnap.1"
    run install -D -m 0644 "$draft/hostnapd.8" "$root$manuals/man8/hostnapd.8"
    run install -D -m 0644 "$draft/completion" "$root$completion"
    run install -D -m 0644 "$source/packaging/hostnapd-retry.timer" "$root$timer"
    run install -D -m 0644 "$draft/hostnapd.service" "$root$unit"
}

make_user() {
    say 'User and folder for secrets:'
    if ! getent group hostnap > /dev/null; then run groupadd --system hostnap; fi
    if ! getent passwd hostnap > /dev/null; then
        shell=$(command -v nologin || echo /bin/false)
        run useradd --system --gid hostnap --home-dir /var/lib/hostnap --no-create-home --shell "$shell" hostnap
    fi
    if [ ! -d /etc/hostnap ]; then run install -d -m 0750 -o root -g hostnap /etc/hostnap; fi
    # Where SELinux is used, a file needs the label of its place.
    if command -v restorecon > /dev/null; then
        run restorecon -R "$library" "$command" "$daemon" "$unit" "$timer" /etc/hostnap
    fi
}

# As in the package: a service that the owner has stopped or disabled stays so, and a version that refuses
# the configuration must not take the place of one that works.
start_service() {
    say 'Service:'
    run systemctl daemon-reload
    if [ "$upgrade" = no ]; then run systemctl enable hostnapd.service; fi
    if [ ! -e "$configuration" ]; then
        say ''
        say 'hostnap is installed. Nothing runs yet. To begin, run: sudo hostnap setup'
        return
    fi
    case "$state" in
        active | activating | reloading | failed) ;;
        *)
            if [ "$upgrade" = yes ]; then
                say '  The service was stopped and stays so. To start it, run: sudo systemctl start hostnapd'
                return
            fi ;;
    esac
    if [ "$dry" = no ] && ! runuser -u hostnap -- "$daemon" --check; then
        stop "The configuration does not fit this version; the reason is above. The service was left as it
was. Change $configuration, then run: sudo systemctl restart hostnapd"
    fi
    run systemctl restart hostnapd.service
}

install_all() {
    python=$(find_python)
    if [ -z "$root" ] && getent passwd hostnap > /dev/null; then
        own_format=$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=$source/src "$python" -c \
            'from hostnap.store import MIGRATIONS; print(len(MIGRATIONS))')
        stop_if_database_is_newer "$python" "$own_format"
    fi
    draft=$(mktemp -d)
    trap 'rm -rf "$draft"' EXIT
    if [ "$dry" = no ]; then prepare; fi
    upgrade=no
    if [ -e "$root$unit" ]; then upgrade=yes; fi
    state=$(systemctl is-active hostnapd.service 2> /dev/null || true)
    put_files
    if [ -n "$root" ]; then return; fi
    make_user
    start_service
}

# Without hostnap nobody wakes the host again.
look_whether_host_is_on() {
    if [ ! -e "$configuration" ]; then return; fi
    phase=$("$command" --json status 2> /dev/null | sed -n 's/^  "phase": "\([a-z_]*\)",*$/\1/p')
    case "$phase" in
        awake) ;;
        '') say 'hostnap does not say whether the host is on. Look after it yourself: nothing will wake it' \
                'any more.' ;;
        *) stop 'The host is off, or on its way there or back, and without hostnap nothing would wake it.
Run "hostnap wake --wait" first. To remove hostnap all the same, stop the service before:
sudo systemctl stop hostnapd' ;;
    esac
}

uninstall() {
    if [ ! -e "$root$unit" ]; then stop 'hostnap was not installed with this script.'; fi
    if [ -n "$root" ]; then
        remove_files
    elif [ -e "$packaged" ]; then
        leave_it_to_the_package
    else
        look_whether_host_is_on
        say 'Service:'
        run systemctl disable --now hostnapd.service
        remove_files
        run systemctl daemon-reload
        say ''
        say 'The configuration, the secrets and the state are still there. To delete them as well, run:'
        say '  sudo rm -r /etc/hostnap /var/lib/hostnap && sudo userdel hostnap'
    fi
}

# With both on one machine, the files of this script are found first and hide those of the package. The
# service goes on, now with the program of the package.
leave_it_to_the_package() {
    state=$(systemctl is-active hostnapd.service 2> /dev/null || true)
    enabled=$(systemctl is-enabled hostnapd.service 2> /dev/null || true)
    remove_files
    if [ "$enabled" = enabled ]; then run systemctl reenable hostnapd.service; fi
    upgrade=yes
    daemon=$packaged
    start_service
}

remove_files() {
    say 'Files:'
    run rm -rf "$root$library"
    run rm -f "$root$command" "$root$daemon" "$root$unit" "$root$timer" \
        "$root$completion" "$root$manuals/man1/hostnap.1" "$root$manuals/man8/hostnapd.8"
}

dry=no
do=install_all
for option in "$@"; do
    case "$option" in
        --dry-run) dry=yes ;;
        --uninstall) do=uninstall ;;
        --help | -h) sed -n '2,/^set -eu/{/^set -eu/d;s/^# \{0,1\}//;p;}' "$0"; exit ;;
        *) stop "\"$option\" is not known. Use --dry-run, --uninstall or --help." ;;
    esac
done

if [ -z "$root" ]; then
    if [ -e "$packaged" ] && [ "$do" = install_all ]; then
        stop 'hostnap is installed as a package already. Remove the package first, or upgrade it instead.'
    fi
    if ! command -v systemctl > /dev/null; then stop 'hostnap needs systemd, and this machine has none.'; fi
    if [ "$dry" = no ] && [ "$(id -u)" != 0 ]; then
        stop 'This has to run as root: put sudo in front. --dry-run shows what it would do.'
    fi
fi
if [ "$dry" = yes ]; then say 'This is only a look at what would be done. Nothing is changed.'; fi
"$do"
