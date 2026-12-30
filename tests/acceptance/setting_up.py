"""From a clean Debian to an armed hostnap, with the steps of the manual: install, setup, check, look
on, drill, arm. Every lab begins with this.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import textwrap
import time
from collections.abc import Iterable
from dataclasses import dataclass

from labs import ATLAS, BMC, CONTROLLER, DESK, DESKTOP, MEDIA, NAS, PLUG, TITAN, Lab

ANSWERS = '/root/answers.toml'
CONFIG = '/etc/hostnap/hostnap.toml'
SLEEPS_WITHIN_S = 240.0         # with "idle" of a minute, from the end of the last use
IDLE_S = 60.0                   # "idle" below
LONG_S = 150                    # work that outlasts "linger" and "idle" together

# The shortest times that the configuration allows, or nearly so.
_CONFIG = '''\
[controller]
time_zone = "UTC"
check_every = "5s"
step_every = "1s"

[host]
name = "titan"
address = "{titan}"

[host.proxmox]
endpoints = [{endpoints}]
ca_file = "/etc/hostnap/pve-root-ca.pem"

{power}

[host.sleep]
idle = "1m"
fault_tolerance = "{fault_tolerance}"
skip_before_wake = "0s"
max_per_day = 48
guest_stop_timeout = "1m"
drain_retry = ["1m"]

[host.wake]
ready_timeout = "3m"
repeat = "5s"
linger = "1m"
autostart_grace = "10s"
cooldown = "0s"

[[host.guest]]
vmid = {desktop}
name = "desktop"
role = "on_demand"
reclaimable = true

[[host.gpu]]
name = "card0"
pci = "0000:03:00.0"
guests = [{desktop}]

[[host.check]]
name = "build-queue"
command = ["/usr/local/lib/hostnap/build-queue"]

[[backup.target]]
name = "desk"
address = "{desk}"
user = "jobs"
key_file = "/etc/hostnap/ssh-key"
known_hosts_file = "/etc/hostnap/known_hosts"

[[backup.window]]
name = "nightly"
at = "{backup_at}"
{backup_jobs}
[[front]]
kind = "http"
name = "media"
listen = "{controller}:8096"
target = "192.0.2.41:8096"
guest = {media}
allow = ["192.0.2.0/24"]

[[front]]
kind = "tcp"
name = "files"
listen = "{controller}:445"
target = "192.0.2.51:445"
guest = {nas}
allow = ["{desk}"]

[[front]]
kind = "wol"
name = "desktop"
macs = ["00:00:5E:00:53:42"]
guest = {desktop}
allow = ["{desk}"]

[api]
listen = "{controller}:8420"

[[api.token]]
name = "monitor"
sha256 = "{api_token_hash}"
rights = ["read"]

[notify]
command = ["/usr/local/lib/hostnap/tell-owner"]

[setup]
token_from = "/root/hostnap-token"
{password_from}
'''

# One command fails, and one does well but its own check says that the backup is no good.
_BAD_JOBS = '''
[[backup.window.job]]
name = "letters"
kind = "command"
target = "desk"
command = ["/usr/bin/false"]
max_runtime = "5m"

[[backup.window.job]]
name = "music"
kind = "command"
target = "desk"
command = ["/usr/bin/true"]
verify = ["/usr/bin/false"]
max_runtime = "5m"
'''

_COMMAND_JOBS = '''
[[backup.window.job]]
name = "photos"
kind = "command"
target = "desk"
command = ["/usr/local/bin/save-photos", "{photos_s}"]
verify = ["/usr/local/bin/check-photos"]
max_runtime = "5m"

[[backup.window.job]]
name = "database"
kind = "unit"
target = "desk"
unit = "save-database.service"
max_runtime = "5m"
'''

_VZDUMP_JOB = '''
[[backup.window.job]]
name = "guests"
kind = "vzdump"
guests = [{media}]
storage = "backup1"
max_runtime = "5m"
'''

# Each message becomes one line of a file. The user of the service may write there and nowhere else.
_TELL_OWNER = '''\
#!/usr/bin/python3
import json, sys
alert = json.load(sys.stdin)
with open('/var/lib/hostnap/told', 'a') as told:
    print(json.dumps(alert), file=told)
'''

_BUILD_QUEUE = '''\
#!/bin/sh
if test -e /etc/build-runs; then echo '{"busy": true}'; else echo '{"busy": false}'; fi
'''


@dataclass(frozen=True)
class Wishes:
    """What a lab wants to be different."""
    packets: bool = False               # Wake-on-LAN and a watt meter instead of Redfish
    fault_tolerance: str = '1h'
    photos_s: int = 20                  # how long that backup takes
    bad_backups: bool = False           # two more jobs, which go wrong


def armed(lab: Lab, wishes: Wishes | None = None) -> None:
    """All of it, up to the first moment in which hostnap may switch something off by itself."""
    wishes = wishes or Wishes()
    install(lab)
    set_up(lab, wishes)
    look_on(lab)
    drill(lab, rounds=2 if wishes.packets else 1)
    arm(lab)


def install(lab: Lab) -> None:
    lab.step('Install the package on a clean Debian')
    lab.expect('nothing of hostnap is there', lab.controller.run('which', 'hostnap').code != 0)
    done = lab.controller.run('env', 'DEBIAN_FRONTEND=noninteractive', 'apt-get', 'install', '--yes',
                              '/root/hostnap.deb')
    lab.expect('the package installs with apt', done.code == 0, done.text)
    lab.expect('it says what to do next', 'sudo hostnap setup' in done.out, done.out)
    lab.controller.script('for program in ping ssh ip; do command -v "$program"; done')
    lab.ok('ping, ssh and ip came with it')


def set_up(lab: Lab, wishes: Wishes) -> None:
    lab.step('Guided setup from an answers file, then "hostnap check"')
    _prepare(lab, wishes)
    said = lab.hostnap('setup', '--answers', ANSWERS)
    lab.expect('the setup knows the guests and their roles', all(
        word in said for word in (f'{MEDIA}   media', f'{NAS}   nas')), said)
    again = lab.hostnap('setup', '--answers', ANSWERS)
    lab.expect('the same answers again change nothing', 'Nothing was changed' in again, again)
    checked = lab.on_controller('sudo', '-u', 'hostnap', 'hostnap', 'check')
    lab.say(checked.out)
    lab.expect('"hostnap check" finds no problem', checked.code == 0 and 'FAIL' not in checked.out,
               checked.err)
    lab.expect('it says what goes dark', 'media (4001): shuts down with titan' in checked.out)
    lab.controller.must('systemctl', 'restart', 'hostnapd')
    lab.shown(60, 'hostnap sees that titan is on', 'it["phase"] == "awake" and it["ready"]')


def forms(secret: str, user: str) -> Iterable[str]:
    """A password, and what a program sends to log in with it. Whoever finds that needs no password."""
    return secret, base64.b64encode(f'{user}:{secret}'.encode()).decode()


def _prepare(lab: Lab, wishes: Wishes) -> None:
    """What the owner does by hand, as install.md and backups.md say it."""
    controller, desk = lab.controller, lab.desk
    cluster = lab.cluster.ask('GET', '/endpoints')
    api_token = secrets.token_hex(32)
    lab.secrets = {cluster['token']['secret']: 'the token for Proxmox',
                   api_token: 'the token of the monitor'}
    token = cluster['token']
    controller.write('/root/hostnap-token', f'{token["id"]}={token["secret"]}\n', mode='0600')
    controller.write('/etc/hostnap/pve-root-ca.pem', lab.cluster.must('cat', '/lab/authority.crt'))
    if wishes.packets:
        endpoints = [TITAN]
        lab.secrets[cluster['plug']['password']] = 'the password of the watt meter'
        controller.write('/root/hostnap-plug-password', cluster['plug']['password'], mode='0600')
        power = f'''\
            [host.power]
            driver = "wol"
            mac = "{cluster["host"]["mac"]}"
            broadcast = "192.0.2.255"

            [host.power.meter]
            url = "http://{PLUG}"
            mac = "{cluster["plug"]["mac"]}"'''
        password_from = 'meter_password_from = "/root/hostnap-plug-password"'
    else:
        endpoints = [ATLAS, TITAN]
        for form in forms(cluster['bmc']['password'], cluster['bmc']['user']):
            lab.secrets[form] = 'the password of the BMC'
        controller.write('/root/hostnap-bmc-password', cluster['bmc']['password'], mode='0600')
        mark = lab.cluster.must('openssl', 'x509', '-in', '/lab/bmc.crt', '-noout', '-fingerprint', '-sha256')
        power = f'''\
            [host.power]
            driver = "redfish"
            url = "https://{BMC}"
            user = "{cluster["bmc"]["user"]}"
            fingerprints = ["{mark.strip().partition("=")[2]}"]'''
        password_from = 'power_password_from = "/root/hostnap-bmc-password"'
    jobs = (_BAD_JOBS if wishes.bad_backups else '') + _COMMAND_JOBS.format(photos_s=wishes.photos_s) \
        + ('' if wishes.packets else _VZDUMP_JOB.format(media=MEDIA))
    controller.write(ANSWERS, _CONFIG.format(
        titan=TITAN, controller=CONTROLLER, desk=DESK, media=MEDIA, nas=NAS, desktop=DESKTOP,
        endpoints=', '.join(f'"https://{address}:8006"' for address in endpoints),
        power=textwrap.dedent(power), password_from=password_from, fault_tolerance=wishes.fault_tolerance,
        backup_at=time.strftime('%H:%M', time.gmtime(time.time() + 12 * 3600)), backup_jobs=jobs,
        api_token_hash=hashlib.sha256(api_token.encode()).hexdigest()), mode='0600')
    controller.must('mkdir', '-p', '/usr/local/lib/hostnap')
    controller.write('/usr/local/lib/hostnap/tell-owner', _TELL_OWNER, mode='0755')
    controller.write('/usr/local/lib/hostnap/build-queue', _BUILD_QUEUE, mode='0755')
    desk.write('/root/monitor-token', f'Authorization: Bearer {api_token}\n', mode='0600')
    controller.script(f'''
        ssh-keygen -q -t ed25519 -N "" -C hostnap -f /etc/hostnap/ssh-key
        chown hostnap /etc/hostnap/ssh-key
        ssh-keyscan {DESK} 2> /dev/null | tee -a /etc/hostnap/known_hosts > /dev/null
        chmod 0644 /etc/hostnap/known_hosts''')
    here = controller.must('ssh-keygen', '-l', '-f', '/etc/hostnap/known_hosts')
    there = desk.must('ssh-keygen', '-l', '-f', '/etc/ssh/ssh_host_ed25519_key.pub').split()[1]
    lab.expect('the desk shows the SSH key that it has', there in here, here)
    desk.write('/home/jobs/.ssh/authorized_keys', controller.must('cat', '/etc/hostnap/ssh-key.pub'),
               owner='jobs', mode='0600')
    key = controller.must('cat', '/etc/hostnap/ssh-key').splitlines()
    lab.secrets[key[1]] = lab.secrets[key[2]] = 'the SSH key'


def look_on(lab: Lab) -> None:
    lab.step('Observe: hostnap tells what it would do, and touches nothing')
    lab.shown(SLEEPS_WITHIN_S, 'it would have slept', 'it["virtual_sleep"] is not None')
    lab.expect('that is recorded', lab.events('would-sleep'))
    lab.expect('the mode is "observe"', lab.status()['mode'] == 'observe')
    asked = lab.cluster.requests()
    changing = [request for request in asked if request['method'] != 'GET' and request['path'] != '/rpc']
    lab.expect(f'the cluster has seen {len(asked)} requests, and all of them only read',
               asked and not changing, changing)
    lab.expect('nothing was done to any machine', not lab.cluster.changes(), lab.cluster.changes())
    refused = lab.on_controller('hostnap', 'arm', '--confirm', 'titan')
    lab.expect('without a drill it cannot be armed', refused.code == 2 and 'drill' in refused.text,
               refused.text)


def drill(lab: Lab, rounds: int = 1) -> None:
    lab.step('The drill')
    boots = lab.cluster.state()['boots']
    began = lab.cluster.now()
    said = lab.hostnap('drill', '--confirm', 'titan')
    lab.say(said)
    lab.expect('the drill passes', 'The drill passed' in said)
    state = lab.cluster.state()
    went_off = [entry for entry in state['ledger'] if entry['what'] == 'host.off' and entry['at'] >= began]
    lab.expect(f'titan really went off and on ({rounds} times)',
               len(went_off) == rounds and state['boots'] == boots + rounds, state['ledger'][-20:])
    lab.expect('its guests run again', all(
        state['guests'][str(vmid)]['status'] == 'running' for vmid in (MEDIA, NAS)), state['guests'])


def arm(lab: Lab) -> None:
    lab.hostnap('arm', '--confirm', 'titan')
    lab.shown(20, 'hostnap is armed', 'it["mode"] == "armed"')
