#!/bin/bash
# The life of the package on one machine. Runs inside the container of run.sh.
. "$(dirname "$0")/common.sh"

new=/test/hostnap.deb
old=/tmp/hostnap-old.deb

make_older_package() {
    dpkg-deb -R "$new" /tmp/older
    sed -i 's/^Version: .*/Version: 0.0.9/' /tmp/older/DEBIAN/control
    sed -i "s/^__version__ = .*/__version__ = '0.0.9'/" /tmp/older/usr/share/hostnap/hostnap/__init__.py
    (cd /tmp/older && find usr -type f -exec md5sum {} + > DEBIAN/md5sums)
    dpkg-deb --root-owner-group -b /tmp/older "$old" > /dev/null
}

install_package() { apt-get install -y --no-install-recommends --allow-downgrades "$1" > /tmp/output 2>&1 || { cat /tmp/output; return 1; }; }
nothing_left() { ! find /etc /usr/bin /usr/sbin /usr/lib /usr/share /var/lib/hostnap /run/hostnap* -name '*hostnap*' 2> /dev/null | grep .; }

wait_for_systemd
make_older_package

step 'A new installation does nothing'
expect 'the package installs' install_package "$new"
expect 'it says what to do next' said 'sudo hostnap setup'
expect 'the service is enabled' systemctl is-enabled hostnapd.service
expect 'the service does not run without a configuration' state_is inactive
refute 'no process of hostnap runs' pgrep -u hostnap
refute 'there is no state' test -e /var/lib/hostnap
expect 'the folder for secrets is closed' mode_of /etc/hostnap '750 root:hostnap'
expect 'the command works' hostnap --version
expect 'the simulator is in the package' hostnap simulate --days 1
expect 'the unit file has no mistakes' bash -c 'out=$(systemd-analyze verify --man=no hostnapd.service 2>&1 | grep -i hostnapd); echo "$out"; [[ -z $out ]]'
systemd-analyze security --no-pager hostnapd.service | tail -1
expect 'the unit is well closed' systemd-analyze security --no-pager --threshold=30 hostnapd.service
expect 'all files are as in the package' dpkg --verify hostnap

step 'Removing and purging it leaves nothing'
expect 'the package goes' apt-get purge -y hostnap
expect 'no file is left' nothing_left

step 'An older version looks after a simulated host'
start_simulator
expect 'the older package installs' install_package "$old"
write_configuration
# A command of the owner, which uses what the unit file must leave possible. Without this range, ping
# works only with a right of its own, as in many containers.
echo '1 0' > /proc/sys/net/ipv4/ping_group_range
cat > /usr/local/bin/tell-owner <<'END'
#!/bin/sh
exec > /var/lib/hostnap/told 2>&1
set -ex
cat
/usr/bin/ping -n -c 1 127.0.0.1
/usr/bin/ssh -V
pgrep -x systemd
touch /tmp/tell-owner && rm /tmp/tell-owner
python3 -I -c 'import sys; sys.path.insert(0, "/usr/share/hostnap"); from hostnap import system
sys.exit(system._clock_error_us() is None)'
! touch /etc/hostnap/new
! touch /usr/local/bin/new
echo all of it
END
chmod 0755 /usr/local/bin/tell-owner
printf '\n[notify]\ncommand = ["/usr/local/bin/tell-owner"]\n' >> /etc/hostnap/hostnap.toml
expect 'the configuration fits' sudo -u hostnap hostnap config check
systemctl start hostnapd.service
expect 'the service runs' state_is active
expect 'it runs as its own user' bash -c '[[ $(ps -o user= -p "$(systemctl show -p MainPID --value hostnapd)") == hostnap ]]'
expect 'the socket is for the group' mode_of /run/hostnap/api.sock '660 hostnap:hostnap'
expect 'the state is private' mode_of /var/lib/hostnap '700 hostnap:hostnap'
expect 'monitoring can read the heartbeat' sudo -u nobody grep -q hostnap /run/hostnap/hostnap.prom
within 60 'the host is awake' phase_is awake
expect 'it only observes' mode_is observe

step 'A command of the owner can do its work'
expect 'a test message is sent' hostnap notify test
told() { grep -qx 'all of it' /var/lib/hostnap/told || { cat /var/lib/hostnap/told; return 1; }; }
within 20 'ping, ssh, /tmp and the list of processes work, and other files are closed' told

step 'A killed service comes back'
before=$(main_pid)
kill -KILL "$before"
back() { [[ $(main_pid) != "$before" ]] && state_is active && phase_is awake; }
within 40 'it runs again' back

step 'The owner arms it'
within 600 'a drill passes' hostnap drill --confirm "$(ask host)"
hostnap events --limit 12
within 400 'it can be armed' hostnap arm --confirm "$(ask host)"
within 20 'it is armed' mode_is armed

step 'An upgrade that the configuration does not fit changes nothing'
before=$(main_pid)
cp -p /etc/hostnap/hostnap.toml /tmp/good.toml
sed -i '1i surprise = 1' /etc/hostnap/hostnap.toml
expect 'the new package installs' install_package "$new"
cat /tmp/output | grep '^hostnap: '
expect 'it says why' said 'cannot use the configuration'
expect 'the running service was left alone' test "$(main_pid)" = "$before"
expect 'it still works' mode_is armed
cp -p /tmp/good.toml /etc/hostnap/hostnap.toml

step 'A service that the owner has stopped stays stopped'
systemctl stop hostnapd.service
expect 'the package installs' install_package "$old"
expect 'the service is still stopped' state_is inactive
systemctl start hostnapd.service

step 'An upgrade while the host is going to sleep'
checksum=$(sha256sum /etc/hostnap/*)
before=$(main_pid)
within 60 'the host is awake' phase_is awake
hostnap sleep
within 120 'the guests are being stopped' phase_is draining
expect 'the new package installs' install_package "$new"
refute 'the service was restarted' test "$(main_pid)" = "$before"
expect 'the new version runs' bash -c 'hostnap events --limit 30 | grep -F "$(hostnap --version | sed s/hostnap/hostnapd/)"'
expect 'it is still armed' mode_is armed
expect 'the configuration is the same' test "$(sha256sum /etc/hostnap/*)" = "$checksum"
within 300 'the host is asleep' phase_is asleep

step 'Removing it while the host sleeps'
remove='DEBIAN_FRONTEND=readline TERM=xterm apt-get remove -y hostnap'
# "script" gives it a terminal. apt drops what was typed before the question, so the answer is repeated.
answers() { for _ in {1..30}; do sleep 2; echo no; done; }
refute 'it goes only if the answer is yes' script --quiet --return --command "$remove" /tmp/output < <(answers)
expect 'the question names the host' said "although $(ask host) is off"
expect 'after a no the package is still there' hostnap --version
expect 'after a no the service still runs' state_is active
apt-get remove -y hostnap > /tmp/output 2>&1 || fail 'it cannot be removed without a person'
expect 'without a person there is a warning' said 'nothing will wake it any more'
refute 'the service has ended' pgrep -u hostnap
expect 'the configuration is kept' test -e /etc/hostnap/hostnap.toml
expect 'the state is kept' test -e /var/lib/hostnap/hostnap.sqlite3

step 'Installing it again'
expect 'the package installs' install_package "$new"
expect 'the service runs at once' state_is active
within 60 'it knows that the host sleeps' phase_is asleep
expect 'it is still armed' mode_is armed
expect 'the host wakes' hostnap wake --wait

step 'Purging it'
apt-get purge -y hostnap > /tmp/output 2>&1 || fail 'it cannot be purged'
refute 'there is no warning while the host is on' said 'WARNING'
expect 'no configuration, secret or state is left' nothing_left

printf '\nAll of it passed on %s.\n' "$(. /etc/os-release && echo "$PRETTY_NAME")"
