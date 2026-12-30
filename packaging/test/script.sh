#!/bin/bash
# The life of an installation by packaging/install.sh. Runs inside the container of run.sh.
. "$(dirname "$0")/common.sh"

script=/test/packaging/install.sh
ours() { find / -xdev \( -path /proc -o -path /sys -o -path /test -o -path /tmp -o -path /simulated \) -prune -o -name '*hostnap*' -print; }
nothing_left() { [[ -z $(ours) ]] || { ours; return 1; }; }

wait_for_systemd

step 'A look at what would be done changes nothing'
expect 'it says what it would do' sh "$script" --dry-run
expect 'nothing is there' nothing_left
refute 'there is no user' getent passwd hostnap

step 'Installing it'
expect 'it installs' sh "$script"
expect 'the command works' hostnap --version
expect 'the service is enabled' systemctl is-enabled hostnapd.service
expect 'the service does not run without a configuration' state_is inactive
expect 'the folder for secrets is closed' mode_of /etc/hostnap '750 root:hostnap'
touch /tmp/installed
sleep 1
expect 'the simulator is there as well' hostnap simulate --days 1
expect 'the compiled modules are used and not made again' bash -c \
    'test -d /usr/local/lib/hostnap/hostnap/__pycache__ && ! find /usr/local/lib/hostnap -newer /tmp/installed | grep .'

step 'Looking after a simulated host'
start_simulator
write_configuration
systemctl start hostnapd.service
expect 'the service runs' state_is active
within 60 'the host is awake' phase_is awake

step 'Upgrading it'
before=$(main_pid)
expect 'it installs again' sh "$script"
refute 'the service was restarted' test "$(main_pid)" = "$before"
before=$(main_pid)
cp -p /etc/hostnap/hostnap.toml /tmp/good.toml
sed -i '1i surprise = 1' /etc/hostnap/hostnap.toml
refute 'it refuses a configuration that does not fit' sh "$script"
expect 'the running service was left alone' test "$(main_pid)" = "$before"
cp -p /tmp/good.toml /etc/hostnap/hostnap.toml
systemctl stop hostnapd.service
expect 'it installs over a stopped service' sh "$script"
expect 'the service is still stopped' state_is inactive
systemctl start hostnapd.service

step 'Removing it'
within 60 'the host is awake' phase_is awake
hostnap drill --confirm "$(ask host)" > /tmp/drill.log 2>&1 &
drill=$!
not_awake() { [[ $(ask phase) != awake ]]; }
within 200 'the host goes down for a drill' not_awake
refute 'it does not go while the host is off' sh "$script" --uninstall
expect 'the service still runs' state_is active
expect 'the drill ends well' wait "$drill"
uninstall() { sh "$script" --uninstall > /tmp/output 2>&1 || { cat /tmp/output; return 1; }; }
expect 'it goes when the host is on' uninstall
refute 'it has seen that the host is on' said 'does not say'
refute 'the service has ended' pgrep -u hostnap
expect 'the configuration is kept' test -e /etc/hostnap/hostnap.toml
rm -r /etc/hostnap /var/lib/hostnap
userdel hostnap
expect 'nothing else is left' nothing_left

printf '\nAll of it passed on %s.\n' "$(. /etc/os-release && echo "$PRETTY_NAME")"
