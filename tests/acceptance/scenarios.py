"""What is proven, one lab for each group of scenarios. The numbers are those of README.md."""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from labs import ATLAS, BMC, CONTROLLER, DESKTOP, MEDIA, NAS, TITAN, Failed, Lab
from setting_up import CONFIG, IDLE_S, LONG_S, SLEEPS_WITHIN_S, Wishes, armed

ASLEEP = 'it["phase"] == "asleep"'
AWAKE = 'it["phase"] == "awake" and it["ready"]'
OFF = 'it["host"] == "off"'
BACK = (f'it["ready"] and it["guests"]["{MEDIA}"]["ready"] and it["guests"]["{NAS}"]["ready"]')
# How a browser asks for a page. curl by itself is a program, and programs do not wake a host.
AS_A_BROWSER = ('--header', 'User-Agent: Mozilla/5.0', '--header', 'Accept: text/html')


# --- what several labs do

def nobody_asks(lab: Lab) -> None:
    """Whoever has just woken the host still has his minute."""
    lab.shown(90, 'nobody asks for titan any more', 'not it["demands"]')


def sleep_now(lab: Lab) -> None:
    """Without the idle time."""
    nobody_asks(lab)
    lab.hostnap('sleep')


def fall_asleep(lab: Lab) -> None:
    sleep_now(lab)
    is_asleep(lab)


def fall_asleep_unused(lab: Lab) -> None:
    """By itself, but not before the whole idle time has passed. To be called just after the last use: a few
    seconds are over when the clock is read here. Not more may be allowed for that, because to measure the
    traffic anew takes 50 seconds, also for a hostnap that knows no idle time."""
    nobody_asks(lab)
    since = lab.cluster.now()
    is_asleep(lab)
    waited = min(_shutdowns(lab, since), default=since) - since
    lab.expect(f'it waited {waited:.0f} s for somebody to come', waited >= IDLE_S - 5)


def is_asleep(lab: Lab) -> None:
    lab.shown(SLEEPS_WITHIN_S, 'hostnap says that titan is asleep', ASLEEP)
    lab.expect('titan is really off', lab.cluster.state()['host'] == 'off')


def _shutdowns(lab: Lab, since: float) -> list[float]:
    """When hostnap has told the host, or a guest that belongs to it all the time, to shut down."""
    ours = ('api', f'guest:{MEDIA}', f'guest:{NAS}')
    return [entry['at'] for entry in lab.cluster.changes(since)
            if entry['what'] in ('guest.shutdown', 'host.shutdown') and entry['subject'] in ours]


def nothing_went_down(lab: Lab, meanwhile: str, since: float, until: float) -> None:
    """It has to have lasted for longer than titan would have stayed on without it."""
    lab.expect(f'{meanwhile} took {until - since:.0f} s', until - since >= LONG_S)
    early = [at for at in _shutdowns(lab, since) if at < until]
    lab.expect('nothing was shut down before the end of it', not early, early)


def only_hostnap_starts_guests(lab: Lab) -> None:
    """Proxmox does not start them with titan any more. So those that come back were in the journal of
    hostnap."""
    for vmid in (MEDIA, NAS):
        lab.cluster.set(f'guest:{vmid}', onboot=False)


def kept_its_journal(lab: Lab, since: int) -> None:
    """After a power cut hostnap goes on with what it was doing. One that has lost its journal finds a
    host in some state and begins anew, which looks nearly the same from outside."""
    found = [event['text'] for event in lab.events('awake', 'external-on', 'external-off', 'unexpected-off',
                                                 after=since)
             if not event['detail'].get('source')]
    lab.expect('hostnap always knew what it had done with titan itself', not found, found)


def slept_as_asked(lab: Lab, since: int) -> None:
    """One sleep, the one of the request, and not given up in between."""
    events = lab.events('drain-started', 'drain-cancelled', 'drain-failed', 'asleep', after=since)
    lab.expect('it is the sleep that was asked for, and was never given up', [
        (event['cause'], event['detail'].get('cause')) for event in events] == [
            ('drain-started', 'request'), ('asleep', 'request')], [event['text'] for event in events])


def _guests_run(state: dict[str, Any]) -> bool:
    """Those that belong to the host all the time."""
    return all(state['guests'][str(vmid)]['status'] == 'running' for vmid in (MEDIA, NAS))


def curl(lab: Lab, *words: str) -> tuple[int, str]:
    """From the computer of the person: the status of the answer and its text."""
    done = lab.desk.run('curl', '--silent', '--show-error', '--max-time', '20',
                        '--write-out', '\n%{http_code}', *words)
    text, _, status = done.out.rpartition('\n')
    return int(status or 0), text or done.err


def change_config(lab: Lab, pattern: str, new: str) -> None:
    """As the manual says: edit the file, check it, restart the service."""
    before = lab.controller.must('cat', CONFIG)
    after, count = re.subn(pattern, new, before)
    if count != 1:
        raise Failed(f'{pattern} is {count} times in the configuration:\n{before}')
    lab.controller.script(f"cat > {CONFIG} <<'END'\n{after}END\n")
    lab.controller.must('sudo', '-u', 'hostnap', 'hostnap', 'config', 'check')
    lab.controller.must('systemctl', 'restart', 'hostnapd')
    lab.shown(30, 'hostnap runs with the new configuration', AWAKE)


def verdict(lab: Lab) -> None:
    """After everything, in every lab."""
    lab.step('Afterwards')
    state = lab.cluster.state()
    lab.expect('no guest and no host was ever forced, and no other promise broken', not state['violations'],
               state['violations'])
    lab.expect('the cluster understood every request', not state['unsupported'], state['unsupported'])
    asked = {request['path'] for request in lab.cluster.requests() if request['method'] != 'GET'}
    hard = [path for path in asked if re.search(r'/status/(stop|reset|suspend)$', path)]
    lab.expect('no request to stop a guest hard is in its record', not hard, hard)

    controller = lab.controller
    journal = controller.must('journalctl', '--no-pager', '--output', 'cat')
    lab.expect('the journal has the messages of hostnap', 'hostnap' in journal)
    lab.expect('there is no traceback in the journal', 'Traceback' not in journal,
               journal[max(0, journal.find('Traceback') - 500):][:4000])
    restarts = controller.must('systemctl', 'show', '--property=NRestarts', '--value', 'hostnapd').strip()
    lab.expect('the service never had to be started again by systemd', restarts == '0', restarts)
    controller.script('''
        cd /tmp && rm -rf bundle && mkdir bundle && cd bundle
        hostnap support-bundle --yes --output bundle.tar.gz > said && tar -xzf bundle.tar.gz''')
    seen = {
        'the journal': journal,
        'the events': json.dumps(lab.events()),
        'the status': lab.hostnap('--json', 'status') + lab.hostnap('status') + lab.hostnap('why'),
        'the configuration as it is shown': lab.hostnap('--json', 'config', 'show', '--running'),
        'the alerts': json.dumps(lab.alerts()),
        'the file for monitors': controller.must('cat', '/run/hostnap/hostnap.prom'),
        'the metrics': curl(lab, '--header', '@/root/monitor-token', f'http://{CONTROLLER}:8420/metrics')[1],
        'the support bundle': controller.must(
            'sh', '-c', 'find /tmp/bundle -type f ! -name "*.gz" -exec cat {} +'),
        'what the commands have printed': '\n'.join(lab.heard),
    }
    lab.expect('all of these can be read', all(len(text) > 1 for text in seen.values()),
               {name: len(text) for name, text in seen.items()})
    lab.expect(f'none of the {len(lab.secrets)} secrets is in any of them', not leaks(lab.secrets, seen),
               leaks(lab.secrets, seen))


def leaks(secrets: Mapping[str, str], seen: Mapping[str, str]) -> list[str]:
    return [f'{what} in {place}' for secret, what in secrets.items() for place, text in seen.items()
            if secret in text]


# --- the labs

def first_night(lab: Lab) -> None:
    armed(lab)
    lab.step('Nobody uses titan, so it goes to sleep')
    began = lab.cluster.now()
    fall_asleep_unused(lab)
    entries = [entry for entry in lab.cluster.state()['ledger'] if entry['at'] >= began]
    order = [(entry['what'], entry['subject']) for entry in entries
             if entry['what'] in ('guest.shutdown', 'guest.stopped', 'host.shutdown', 'host.off')]
    first, second = _stop_order(lab)
    lab.expect('the guests went down one after the other, and then titan', order == [
        ('guest.shutdown', first), ('guest.stopped', first), ('guest.shutdown', second),
        ('guest.stopped', second), ('host.shutdown', 'api'), ('host.off', '')], order)
    lab.expect('nobody answers a real ping to titan', not lab.answers_ping(TITAN))
    lab.expect('atlas and the BMC answer one', lab.answers_ping(ATLAS) and lab.answers_ping(BMC))
    status = lab.status()
    power = status['power']
    lab.expect('two witnesses have shown that it is off', power['state'] == 'off' and {
        source['source'] for source in power['sources'] if source['state'] == 'off'} == {'bmc'}, power)
    said = lab.hostnap('status')
    lab.say(said)
    lab.expect('the status says so', 'asleep' in said)
    code, metrics = curl(lab, '--header', '@/root/monitor-token', f'http://{CONTROLLER}:8420/metrics')
    lab.expect('the metrics say so to another computer', code == 200 and all(line in metrics for line in (
        'hostnap_asleep_on_purpose 1', 'hostnap_phase{phase="asleep"} 1',
        'hostnap_power_state{state="off"} 1')), metrics)
    code, _ = curl(lab, f'http://{CONTROLLER}:8420/metrics')
    lab.expect('without the token it learns nothing', code == 401, code)

    lab.step('A person wakes it, and the controller loses power in the middle of that')
    boots, before = lab.cluster.state()['boots'], lab.last_event()
    only_hostnap_starts_guests(lab)
    lab.cluster.set('host', post_s=250.0)
    lab.hostnap('wake')
    lab.truth(30, 'titan has begun to start', 'it["host"] == "post"')
    lab.cut_controller()
    lab.expect('that was before Proxmox ran', lab.cluster.state()['host'] == 'post')
    lab.start_controller()
    lab.shown(120, 'hostnap has finished the wake', AWAKE)
    lab.truth(60, 'titan and its guests are back', BACK)
    lab.expect('titan was started only once', lab.cluster.state()['boots'] == boots + 1)
    kept_its_journal(lab, before)
    fall_asleep_unused(lab)
    lab.expect('no alert was sent', not lab.alerts(), lab.alerts())


def _stop_order(lab: Lab) -> list[str]:
    """The guests that run, in the order of the configuration that the setup has written."""
    settings = {row['path']: row['value'] for row in json.loads(
        lab.hostnap('--json', 'config', 'show'))['settings']}
    orders = []
    for path, vmid in settings.items():
        if path.endswith('.vmid') and int(vmid) in (MEDIA, NAS):
            orders.append((settings[path.replace('.vmid', '.stop_order')], f'guest:{vmid}'))
    return [guest for _, guest in sorted(orders)]


def fronts(lab: Lab) -> None:
    armed(lab)
    fall_asleep(lab)
    page = f'http://{CONTROLLER}:8096/'

    lab.step('Somebody opens the web page of a guest that sleeps')
    boots = lab.cluster.state()['boots']
    code, text = curl(lab, page)
    lab.expect('a program gets an honest answer', code == 503 and 'asleep' in text, (code, text))
    time.sleep(8)
    state = lab.cluster.state()
    lab.expect('and does not wake titan', state['host'] == 'off' and state['boots'] == boots)
    code, text = curl(lab, *AS_A_BROWSER, page)
    lab.expect('a browser gets the starting page', code == 503 and '<html' in text and 'titan' in text,
               (code, text))
    lab.within(120, 'and then the page of the service, at the same address',
               lambda: curl(lab, *AS_A_BROWSER, page) == (200, 'media answers\n'))
    lab.expect('titan was started once', lab.cluster.state()['boots'] == boots + 1)

    lab.step('Somebody connects to a TCP service of a guest that sleeps')
    fall_asleep(lab)
    began = lab.cluster.now()
    done = lab.desk.run('timeout', '400', 'bash', '-c', f'exec 3<> /dev/tcp/{CONTROLLER}/445 && '
                        f'printf "hello there" >&3 && head -c 11 <&3 && sleep {LONG_S}')
    ended = lab.cluster.now()
    lab.expect('the connection is held until the guest is there, and nothing is lost',
               (done.code, done.out) == (0, 'hello there'), done)
    state = lab.cluster.state()
    lab.expect('titan was started once more', state['boots'] == boots + 2 and state['ready'])
    nothing_went_down(lab, 'the connection, on which nothing more was said,', began, ended)
    fall_asleep_unused(lab)


def backups(lab: Lab) -> None:
    """The night without any trouble is in the lab "backup-cuts"."""
    armed(lab, Wishes(photos_s=LONG_S, bad_backups=True))
    lab.step('A backup window wakes titan, and it sleeps again afterwards')
    boots = _asleep_before_the_window(lab)
    lab.shown(200, 'the window wakes titan', 'it["phase"] == "waking" and it["backup"]["open"]')
    began = lab.cluster.now()
    lab.shown(LONG_S + 300, 'the window is over', 'it["ready"] and not it["backup"]["open"]')
    ended = lab.cluster.now()
    nothing_went_down(lab, 'the window', began, ended)
    _backups_are_there(lab)
    lab.say(lab.hostnap('backup', 'history'))
    states = {run['job']: run['state'] for run in _last_window(lab)['runs']}
    lab.expect('a backup counts only if its command, and its own check, end well', states == {
        'letters': 'failed', 'music': 'failed', 'photos': 'ok', 'database': 'ok', 'guests': 'ok'}, states)
    lab.within(60, 'the owner is told', lab.alerts)
    told = [alert['text'] for alert in lab.alerts()]
    lab.expect('with one message, which names the two that are missing', len(told) == 1 and all(
        name in told[0] for name in ('3 of 5', 'letters', 'music')), told)
    lab.say(told[0])
    is_asleep(lab)      # soon: a backup is no use, so the idle time has gone on meanwhile
    lab.expect('titan was started once for it', lab.cluster.state()['boots'] == boots + 1)


def _last_window(lab: Lab) -> dict[str, Any]:
    window: dict[str, Any] = json.loads(lab.hostnap('--json', 'backup', 'history'))['windows'][0]
    return window


def _asleep_before_the_window(lab: Lab) -> int:
    """Set the window to a few minutes from now, and let titan go to sleep before. Returns how often
    titan was started until then."""
    opens = time.gmtime(lab.cluster.now() + 240)
    change_config(lab, r'(?m)^at = "\d\d:\d\d"', f'at = "{time.strftime("%H:%M", opens)}"')
    fall_asleep(lab)
    lab.expect('the next planned wake is the window', lab.status()['next_wake']['source'] == 'backup:nightly')
    boots: int = lab.cluster.state()['boots']
    return boots


def _all_backups_were_made(lab: Lab) -> None:
    history = lab.hostnap('backup', 'history')
    lab.say(history)
    lab.expect('hostnap has recorded all three as made', 'all backups made, 3 of 3' in history)
    _backups_are_there(lab)
    lab.expect('no alert was sent', not lab.alerts(), lab.alerts())


def _backups_are_there(lab: Lab) -> None:
    """What hostnap calls made really is."""
    state = lab.cluster.state()
    dumps = [run for run in state['runs'] if run['job'] == f'vzdump:{MEDIA}']
    lab.expect('Proxmox made one backup of the guest, and it is in the storage',
               len(dumps) == 1 and dumps[0]['ok'] and len(state['volumes']) == 1, (dumps, state['volumes']))
    photos = lab.desk.must('cat', '/home/jobs/photos').split()
    lab.expect('the command ran once over real SSH, to its end, and then its backup was checked',
               photos == ['begun', 'ended', 'checked'], photos)
    saves = lab.desk.must('cat', '/var/lib/database-saves').split()
    lab.expect('the service ran once', saves == ['ended'], saves)


def claims(lab: Lab) -> None:
    armed(lab)
    fall_asleep(lab)
    lab.step('A command that needs the graphics card of a guest')
    # Proxmox itself starts the desktop with the host, so it has the card when the claim comes.
    lab.cluster.set(f'guest:{DESKTOP}', onboot=True)
    began = lab.cluster.now()
    # It takes longer than the claim lasts, so the claim has to be renewed.
    done = lab.on_controller(
        'hostnap', 'claim', 'run', '--gpu', 'card0', '--ttl', '2m', '--reason', 'render', '--',
        'sh', '-c', f'date +%s; hostnap claim list; sleep {LONG_S}; date +%s; exit 7')
    lab.say(done.text)
    lab.expect('the exit code of the command is passed on', done.code == 7, done.code)
    lines = done.out.splitlines()
    started, ended = int(lines[0]), int(lines[-1])
    lab.expect('the claim was granted while it ran', any(
        'card0' in line and 'granted' in line for line in lines), lines)
    nothing_went_down(lab, 'the command', started, ended)
    entries = [entry for entry in lab.cluster.state()['ledger'] if entry['at'] >= began]

    def when(what: str, actor: str) -> list[float]:
        return [entry['at'] for entry in entries if (entry['what'], entry['actor']) == (what, actor)
                and entry['subject'] == f'guest:{DESKTOP}']
    lab.expect('titan was woken for it', sum(entry['what'] == 'host.on' for entry in entries) == 1, entries)
    lab.expect('the desktop was asked to give up the card, and had stopped before the command began',
               len(when('guest.shutdown', 'controller')) == 1 and when('guest.stopped', 'host')[0] < started,
               entries)
    lab.truth(120, 'the desktop gets its card back', f'it["guests"]["{DESKTOP}"]["ready"]')
    again = [entry['at'] for entry in lab.cluster.changes(began)
             if (entry['what'], entry['subject']) == ('guest.start', f'guest:{DESKTOP}')]
    lab.expect('but not before the command had ended', len(again) == 1 and again[0] >= ended - 1, again)
    lab.shown(30, 'nobody has a card any more', 'not it["claims"]')

    lab.step('The desktop runs, so somebody uses titan')
    lab.expect('"hostnap why" names it', 'desktop' in lab.hostnap('why'))
    lab.cluster.set(f'guest:{DESKTOP}', onboot=False)
    lab.cluster.do('stop_guest', vmid=DESKTOP)
    fall_asleep_unused(lab)


def holds(lab: Lab) -> None:
    armed(lab)
    lab.step('A pause keeps titan on')
    lab.hostnap('pause', '1h', '--reason', 'a new disk')
    # The reasons are those of the last look, and the pause can arrive in the middle of one.
    lab.shown(30, 'hostnap has seen the pause', '"pause" in [one["key"] for one in it["reasons"]]')
    _stays_on(lab, 'a new disk')
    lab.controller.must('touch', '/etc/build-runs')
    lab.hostnap('resume')

    lab.step('A check of the owner that says "busy" keeps it on')
    lab.shown(30, 'only the check is left', '[one["key"] for one in it["reasons"]] == ["check:build-queue"]')
    _stays_on(lab, 'build-queue')
    lab.controller.must('rm', '/etc/build-runs')
    fall_asleep_unused(lab)


def _stays_on(lab: Lab, named: str) -> None:
    """Twice as long as nobody needs to use it for a sleep."""
    boots = lab.cluster.state()['boots']
    said = lab.hostnap('why')
    lab.say(said)
    lab.expect(f'"hostnap why" names "{named}"', named in said)
    time.sleep(120)
    state = lab.cluster.state()
    lab.expect('two minutes later titan is still on, with all guests',
               state['host'] == 'on' and state['boots'] == boots and _guests_run(state))
    lab.expect('and the reason is still given', named in lab.hostnap('why'))


def controller_cuts(lab: Lab) -> None:
    armed(lab)
    cluster = lab.cluster
    only_hostnap_starts_guests(lab)

    lab.step('The controller loses power while the guests go down')
    guests = [f'guest:{vmid}' for vmid in (MEDIA, NAS)]
    for guest in guests:
        cluster.set(guest, shutdown_s=200.0)        # twenty seconds each
    boots, began, before = cluster.state()['boots'], cluster.now(), lab.last_event()
    sleep_now(lab)
    lab.truth(SLEEPS_WITHIN_S, 'the first guest was asked to go down',
              f'any(entry["what"] == "guest.shutdown" and entry["at"] >= {began} for entry in it["ledger"])')
    lab.cut_controller()
    state = cluster.state()
    lab.expect('that was in the middle of it', state['host'] == 'on' and _guests_run(state), state['guests'])
    lab.start_controller()
    lab.shown(SLEEPS_WITHIN_S, 'titan is asleep without any help', ASLEEP)
    slept_as_asked(lab, before)
    lab.expect('it was never started meanwhile', cluster.state()['boots'] == boots)
    lab.expect('hostnap is still armed', lab.status()['mode'] == 'armed')
    _comes_back(lab)
    for guest in guests:
        cluster.set(guest, shutdown_s=12.0)

    lab.step('The controller loses power just after it has told titan to shut down')
    cluster.set('host', shutdown_s=250.0)
    asked, again = _times_told(lab), lab.last_event()
    sleep_now(lab)
    lab.truth(SLEEPS_WITHIN_S, 'titan was told to shut down',
              f'sum(entry["what"] == "host.shutdown" for entry in it["ledger"]) == {asked + 1}')
    lab.cut_controller()
    lab.expect('that was before titan was off', cluster.state()['host'] != 'off')
    lab.truth(60, 'titan goes off while nobody looks', OFF)
    lab.start_controller()
    lab.shown(90, 'hostnap finds titan asleep', ASLEEP)
    time.sleep(20)
    slept_as_asked(lab, again)
    state = cluster.state()
    lab.expect('titan stays off, and was told only once',
               state['host'] == 'off' and _times_told(lab) == asked + 1)
    lab.expect('the last start was that of the person', state['boots'] == boots + 1)

    lab.step('A hostnap that has only ever seen titan asleep still wakes it')
    _comes_back(lab)
    kept_its_journal(lab, before)
    lab.expect('no alert was sent', not lab.alerts(), lab.alerts())


def _comes_back(lab: Lab) -> None:
    lab.hostnap('wake', '--wait')
    lab.truth(60, 'titan comes back with all its guests', BACK)


def _times_told(lab: Lab) -> int:
    return sum(entry['what'] == 'host.shutdown' for entry in lab.cluster.state()['ledger'])


def cuts_in_a_window(lab: Lab) -> None:
    armed(lab)
    lab.step('The controller loses power while titan sleeps, shortly before a backup window')
    boots, before = _asleep_before_the_window(lab), lab.last_event()
    only_hostnap_starts_guests(lab)
    lab.cut_controller()
    lab.start_controller()

    lab.step('The window opens all the same, and the controller loses power twice more while backups run')
    # The photos come first and take twenty seconds, which no simulator knows of.
    photos = '/home/jobs/photos'
    lab.within(260, 'the first backup runs over SSH', lambda: lab.desk.run('test', '-e', photos).code == 0)
    lab.cut_controller()
    lab.expect('that was in the middle of it', lab.desk.must('cat', photos).split() == ['begun'])
    time.sleep(22)
    lab.expect('the backup went on alone', lab.desk.must('cat', photos).split() == ['begun', 'ended'])
    lab.start_controller()
    lab.truth(120, 'Proxmox makes its backup', 'any(run["ok"] is None for run in it["runs"])')
    lab.cut_controller()
    lab.expect('that was in the middle of it as well',
               any(run['ok'] is None for run in lab.cluster.state()['runs']))
    lab.start_controller()
    lab.shown(300, 'the window is over', 'it["ready"] and not it["backup"]["open"]')
    _all_backups_were_made(lab)
    lab.truth(60, 'titan and its guests are back', BACK)
    kept_its_journal(lab, before)
    is_asleep(lab)
    lab.expect('titan was started once for it', lab.cluster.state()['boots'] == boots + 1)


def mains_cuts(lab: Lab) -> None:
    armed(lab)
    only_hostnap_starts_guests(lab)
    fall_asleep(lab)
    boots = lab.cluster.state()['boots']

    lab.step('The whole cluster loses power while titan sleeps')
    _cut_mains(lab)
    lab.expect('nobody answers a ping any more', not any(
        lab.answers_ping(address) for address in (TITAN, ATLAS, BMC)))
    time.sleep(200)         # longer than hostnap waits before it says that it does not know
    status = lab.status()
    lab.expect('hostnap does not claim to know that titan is off', status['power']['state'] == 'unknown',
               status['power'])
    _restore_mains(lab)
    lab.shown(120, 'hostnap finds titan asleep again', f'{ASLEEP} and it["power"]["state"] == "off"')
    lab.expect('titan was not started', lab.cluster.state()['boots'] == boots)

    lab.step('The whole house loses power while somebody uses titan')
    _comes_back(lab)
    for vmid in (MEDIA, NAS):       # after a power cut that is the work of Proxmox
        lab.cluster.set(f'guest:{vmid}', onboot=True)
    lab.cluster.do('person_arrives', vmid=MEDIA)
    lab.shown(120, 'hostnap sees the use', f'any(one["key"] == "traffic:{MEDIA}" for one in it["reasons"])')
    _cut_mains(lab)
    lab.cut_controller()
    time.sleep(10)
    _restore_mains(lab)
    lab.start_controller()
    lab.shown(180, 'titan is awake', AWAKE)
    lab.truth(60, 'its guests run', BACK)
    lab.cluster.do('person_leaves', vmid=MEDIA)
    fall_asleep_unused(lab)


def _cut_mains(lab: Lab) -> None:
    lab.cluster.do('cut_mains')
    lab.cluster.set('peer:atlas', up=False)


def _restore_mains(lab: Lab) -> None:
    lab.cluster.set('peer:atlas', up=True)
    lab.cluster.do('restore_mains')


def wrong_token(lab: Lab) -> None:
    _somebody_is_there(lab)
    lab.step('Proxmox does not accept the token any more')
    secret = next(secret for secret, what in lab.secrets.items() if what == 'the token for Proxmox')
    lab.cluster.set('token', secret='00000000-0000-4000-8000-000000000000')
    _is_told_once(lab, r'API token')
    lab.cluster.set('token', secret=secret)
    _is_over(lab)
    _sleeps_after_all(lab, alerts=1)


def no_bmc(lab: Lab) -> None:
    _somebody_is_there(lab)
    lab.step('The BMC is away')
    lab.cluster.set('bmc', reachable=False)
    _is_told_once(lab, r'BMC', within_s=200)    # some missed answers in a row are normal for a BMC
    lab.cluster.set('bmc', reachable=True)
    _is_over(lab)
    _sleeps_after_all(lab, alerts=1)


def other_certificate(lab: Lab) -> None:
    """A lab of its own: for hostnap a wrong token and a wrong certificate are the same trouble, that
    Proxmox cannot be read, and it is reported once even if it comes back within ten minutes."""
    _somebody_is_there(lab)
    lab.step('The members of the cluster show another certificate')
    for server in ('pve', 'host'):
        lab.cluster.do('show_certificate', server=server, file='/lab/stranger.pem')
    _is_told_once(lab, r'certificate')
    for server, name in (('pve', 'atlas'), ('host', 'titan')):
        lab.cluster.do('show_certificate', server=server, file=f'/lab/{name}.pem')
    _is_over(lab)
    _sleeps_after_all(lab, alerts=1)


def _somebody_is_there(lab: Lab) -> None:
    """So that titan stays on, and what is broken is all that there is to tell."""
    armed(lab, Wishes(fault_tolerance='1m'))
    lab.cluster.do('person_arrives', vmid=MEDIA)


def _sleeps_after_all(lab: Lab, *, alerts: int) -> None:
    lab.cluster.do('person_leaves', vmid=MEDIA)
    fall_asleep_unused(lab)
    told = [alert['text'] for alert in lab.alerts() if alert['kind'] == 'alert']
    lab.expect(f'the owner got no more alerts, {alerts} in all', len(told) == alerts, told)


def _is_told_once(lab: Lab, about: str, within_s: float = 60) -> None:
    """A clear sentence in the status, one alert after the fault tolerance, and then silence."""
    before = len(lab.alerts())
    lab.shown(within_s, 'the status has a sentence about it',
              f'__import__("re").search({about!r}, str([one["text"] for one in it["reasons"]]))')
    lab.say(lab.hostnap('why'))
    lab.within(150, 'the owner is told', lambda: len(lab.alerts()) > before)
    time.sleep(60)
    told: list[dict[str, Any]] = lab.alerts()[before:]
    lab.expect('with one message, which names it', len(told) == 1 and re.search(about, told[0]['text'])
               and told[0]['kind'] == 'alert', [alert['text'] for alert in told])
    lab.say(f'{told[0]["subject"]}: {told[0]["text"]}')


def _is_over(lab: Lab) -> None:
    """The message about it comes ten minutes later, in case it comes back. That is not waited for."""
    lab.shown(60, 'once it is repaired, the sentence is gone', f'{AWAKE} and [one["key"] for one in '
              f'it["reasons"] if not one["settling"]] == ["traffic:{MEDIA}"]')


def packets(lab: Lab) -> None:
    """The second pass: no cluster and no BMC. Magic packets wake titan, and a watt meter sees it off."""
    armed(lab, Wishes(packets=True))
    lab.step('Nobody uses titan, so it goes to sleep')
    fall_asleep_unused(lab)
    power = lab.status()['power']
    lab.expect('the watt meter has shown that it is off', any(
        source['source'] == 'meter' and source['state'] == 'off' for source in power['sources']), power)
    lab.expect('nobody answers a real ping to titan', not lab.answers_ping(TITAN))

    lab.step('A magic packet for a guest wakes titan and starts the guest')
    state = lab.cluster.state()
    lab.desk.must('bash', '-c', 'packet="\\xff\\xff\\xff\\xff\\xff\\xff"; '
                  'for _ in {1..16}; do packet="$packet\\x00\\x00\\x5E\\x00\\x53\\x42"; done; '
                  f'printf "$packet" > /dev/udp/{CONTROLLER}/9')
    lab.truth(120, 'titan runs again, and the desktop too', f'{BACK} and it["guests"]["{DESKTOP}"]["ready"]')
    after = lab.cluster.state()
    lab.expect('a real magic packet of hostnap has woken it', after['wake_packets'] > state['wake_packets']
               and after['boots'] == state['boots'] + 1)
    lab.cluster.do('stop_guest', vmid=DESKTOP)
    fall_asleep_unused(lab)


@dataclass(frozen=True)
class Plan:
    run: Callable[[Lab], None]
    shows: str
    cluster_options: tuple[str, ...] = ()


LABS = {
    'first-night': Plan(first_night, 'from setup to the first sleep, and a power cut in a wake (1 to 4, 9)'),
    'fronts': Plan(fronts, 'a web page and a TCP service wake the host (5)'),
    'backups': Plan(backups, 'a backup window with Proxmox and SSH jobs (6)'),
    'claims': Plan(claims, 'a command that needs a graphics card (7)'),
    'holds': Plan(holds, 'a pause and a check of the owner keep the host on (8)'),
    'controller-cuts': Plan(controller_cuts, 'the controller loses power on the way down (9)'),
    'backup-cuts': Plan(cuts_in_a_window, 'the controller loses power during backups (9)'),
    'mains-cuts': Plan(mains_cuts, 'the cluster loses power, asleep and in use (10)'),
    'wrong-token': Plan(wrong_token, 'Proxmox refuses the token (11)'),
    'no-bmc': Plan(no_bmc, 'the BMC is away (11)'),
    'other-certificate': Plan(other_certificate, 'Proxmox shows a certificate that is not known (11)'),
    'packets': Plan(packets, 'one host with Wake-on-LAN and a watt meter', ('--standalone',)),
}
