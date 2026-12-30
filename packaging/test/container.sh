#!/bin/bash
# A container that may not mount anything, like an unprivileged LXC without nesting. Runs inside the
# container of run.sh.
. "$(dirname "$0")/common.sh"

extra=/usr/share/doc/hostnap/examples/hostnapd-lxc.conf

wait_for_systemd
apt-get install -y --no-install-recommends /test/hostnap.deb > /tmp/output 2>&1 || fail 'it does not install'
start_simulator
write_configuration

step 'With the usual unit file'
refute 'the service cannot start' systemctl start hostnapd.service
expect 'that is because of the view of the files' bash -c \
    'systemctl show --property=ExecMainStatus --value hostnapd.service | grep -x 226'
systemctl stop hostnapd.service

step 'With the file for such containers'
if [[ ! -e $extra ]]; then extra=/test/packaging/hostnapd-lxc.conf; fi       # an image without documents
install -D -m 0644 "$extra" /etc/systemd/system/hostnapd.service.d/lxc.conf
systemctl daemon-reload
expect 'the service starts' systemctl start hostnapd.service
within 60 'the host is awake' phase_is awake
expect 'it runs as its own user' pgrep -u hostnap -f hostnapd
expect 'the unit is still well closed' systemd-analyze security --no-pager --threshold=45 hostnapd.service

printf '\nAll of it passed.\n'
