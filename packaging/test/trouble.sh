#!/bin/bash
# Installations that are not as they should be: two of them on one machine, an older version over a
# newer one, records in another place, and a start that is refused. Runs inside the container of run.sh.
. "$(dirname "$0")/common.sh"

package=/test/hostnap.deb
newer=/tmp/hostnap-newer.deb
script=/test/packaging/install.sh

make_newer_package() {      # one whose database this version cannot read
    dpkg-deb -R "$package" /tmp/newer
    sed -i 's/^Version: .*/Version: 99.0.0/' /tmp/newer/DEBIAN/control
    sed -i "s/^__version__ = .*/__version__ = '99.0.0'/" /tmp/newer/usr/share/hostnap/hostnap/__init__.py
    printf "\nMIGRATIONS += (('CREATE TABLE later (id INTEGER)',),)\n" >> /tmp/newer/usr/share/hostnap/hostnap/store.py
    sed -i 's/^own_format=.*/own_format=99/' /tmp/newer/DEBIAN/preinst
    (cd /tmp/newer && find usr -type f -exec md5sum {} + > DEBIAN/md5sums)
    dpkg-deb --root-owner-group -b /tmp/newer "$newer" > /dev/null
}

install_package() { apt-get install -y --no-install-recommends --allow-downgrades --reinstall "$1" > /tmp/output 2>&1 || { cat /tmp/output; return 1; }; }
# Debian 12 calls the folder /lib, and that is a link to /usr/lib.
unit_is() { [[ $(realpath "$(systemctl show --property=FragmentPath --value hostnapd.service)") == "$1" ]]; }
script_installs() { sh "$script" > /tmp/output 2>&1 || { cat /tmp/output; return 1; }; }
runs() { state_is active && phase_is awake; }
version_is() { [[ $(dpkg-query --show --showformat='${Version}' hostnap) == "$1" ]]; }

wait_for_systemd
make_newer_package
start_simulator

step 'The package over an installation by the script'
expect 'the script installs' sh "$script"
write_configuration
systemctl start hostnapd.service
within 60 'the host is awake' phase_is awake
before=$(main_pid)
refute 'the package does not go on beside it' install_package "$package"
grep '^hostnap: ' /tmp/output || true
expect 'it says how to go on' said 'install.sh --uninstall'
expect 'the running service was left alone' test "$(main_pid)" = "$before"
expect 'the script removes its installation' sh "$script" --uninstall
expect 'the package installs now' install_package "$package"
expect 'the service of the package runs' unit_is /usr/lib/systemd/system/hostnapd.service
expect 'its command is the one that is found' test "$(command -v hostnap)" = /usr/bin/hostnap
within 60 'it knows the host' runs
refute 'the script does not go beside the package' sh "$script"

step 'Both at once, however that came about'
DESTDIR=/. sh "$script" > /dev/null
systemctl daemon-reload
systemctl restart hostnapd.service
expect 'the copy of the script comes first' unit_is /etc/systemd/system/hostnapd.service
expect 'the script removes its installation' sh "$script" --uninstall
expect 'the service of the package takes over' unit_is /usr/lib/systemd/system/hostnapd.service
expect 'it will start with the machine' systemctl is-enabled hostnapd.service
within 60 'it runs' runs
expect 'it is the program of the package' pgrep -u hostnap -f '^/usr/bin/python3 -I /usr/sbin/hostnapd'

step 'An older version over a newer one'
expect 'the newer package installs' install_package "$newer"
within 60 'the newer version runs' runs
before=$(main_pid)
refute 'the older package does not install' install_package "$package"
grep '^hostnap: ' /tmp/output || true
expect 'it says why' said 'newer version'
expect 'the newer package is still there' version_is 99.0.0
expect 'the running service was left alone' test "$(main_pid)" = "$before"
expect 'dpkg is content' bash -c '[[ -z $(dpkg --audit) ]]'
kill -KILL "$(main_pid)"
systemctl stop hostnapd.service
refute 'the same after a crash, with the service stopped' install_package "$package"
systemctl start hostnapd.service
within 60 'the newer version still starts' runs
apt-get remove -y hostnap > /dev/null 2>&1
refute 'the older package does not install over the records either' install_package "$package"
refute 'nor does the script' script_installs
expect 'it says why' said 'newer version'
refute 'it has placed nothing' test -e /usr/local/sbin/hostnapd
mv /var/lib/hostnap /var/lib/hostnap.newer
expect 'it installs once the records are out of the way' install_package "$package"
within 60 'it runs' runs
expect 'the newer package installs again' install_package "$newer"
systemctl stop hostnapd.service
mv /var/lib/hostnap /var/lib/hostnap.old
expect 'the older one takes its place as install.md says it' install_package "$package"
systemctl start hostnapd.service
within 60 'it runs' runs

step 'Records in another place'
systemctl stop hostnapd.service
install -d -o hostnap -g hostnap -m 0700 /srv/hostnap
sed -i '/^\[controller\]/a state_dir = "/srv/hostnap"' /etc/hostnap/hostnap.toml
grep -q '^state_dir = "/srv/hostnap"' /etc/hostnap/hostnap.toml || fail 'the configuration has no [controller]'
expect 'the configuration fits' sudo -u hostnap hostnapd --check
since=$(date +%s)
systemctl start hostnapd.service
within 60 'it runs' runs
expect 'the records are there' test -s /srv/hostnap/hostnap.sqlite3
refute 'nothing had to go on from memory' bash -c \
    "journalctl -u hostnapd --since=@$since --no-pager | grep -E 'cannot be locked|store-unwritable'"
set_format() {      # as if another version had written the records
    sudo -u hostnap python3 -c 'import sqlite3, sys
sqlite3.connect("/srv/hostnap/hostnap.sqlite3").execute(f"PRAGMA user_version = {int(sys.argv[1])}")' "$1"
}
own_format=$(sed -n 's/^own_format=//p' /var/lib/dpkg/info/hostnap.preinst)
systemctl stop hostnapd.service
set_format 99
refute 'newer records are noticed there as well' install_package "$package"
expect 'it says why' said 'newer version'
set_format "$own_format"

step 'A start that is refused for a reason that passes'
install -d -o hostnap -g hostnap -m 0755 /run/hostnap
systemd-run --quiet --unit=by-hand --uid=hostnap --setenv=PYTHONDONTWRITEBYTECODE=1 /usr/sbin/hostnapd \
    --config /etc/hostnap/hostnap.toml
sleep 5
expect 'another hostnapd runs' systemctl is-active by-hand.service
refute 'the service does not start beside another hostnapd' systemctl start hostnapd.service
systemctl stop by-hand.service
within 100 'it starts by itself once the other one has gone' runs
mv /etc/hostnap/proxmox-token /etc/hostnap/away
refute 'it does not start without a file that it needs' systemctl restart hostnapd.service
expect 'that is shown as a failure' state_is failed
sleep 70
mv /etc/hostnap/away /etc/hostnap/proxmox-token
within 100 'it starts by itself once the file is there' runs

step 'A start that is refused, and an owner who stops it'
mv /etc/hostnap/proxmox-token /etc/hostnap/away
refute 'it does not start' systemctl restart hostnapd.service
expect 'another try is due' systemctl is-active hostnapd-retry.timer
systemctl stop hostnapd.service
mv /etc/hostnap/away /etc/hostnap/proxmox-token
refute 'no other try is due' systemctl is-active hostnapd-retry.timer
# The same when hostnapd does not react, so that systemd has to kill it. It ignores this signal.
systemctl start hostnapd.service
mkdir -p /run/systemd/system/hostnapd.service.d
printf '[Service]\nTimeoutStopSec=5\nKillSignal=SIGWINCH\n' > /run/systemd/system/hostnapd.service.d/test.conf
systemctl daemon-reload
systemctl stop hostnapd.service
expect 'the stop was not a clean one' state_is failed
sleep 75
refute 'it stays stopped' state_is active

printf '\nAll of it passed on %s.\n' "$(. /etc/os-release && echo "$PRETTY_NAME")"
