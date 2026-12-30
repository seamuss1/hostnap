"""The guided setup against the simulated lab: a scripted person, or an answers file and nobody."""
import os
import pwd
import re
import stat
import tempfile
import tomllib
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from hostnap import setup as module
from hostnap.config import IpmiPower, RedfishPower, WolPower, file_problems, load, parse, read_secret
from hostnap.doctor import GuestSheet, check
from hostnap.model import BadConfig, GuestState, HostnapError, Refused, Role, Unavailable
from hostnap.setup import (
    NewFile,
    SetupEnded,
    SystemFiles,
    Terminal,
    proposed_role,
    read_answers,
    render,
    setup,
)
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.pve import Token
from hostnap.sim.world import Guest
from tests.test_doctor import NAS_CARD, Lab, link

TOKEN_VALUE = Token().secret
NOBODY = 'nobody'
needs_root = unittest.skipUnless(os.geteuid() == 0, 'only root can give files to another user')


class Person:
    """Answers by what was asked last. ``script`` maps a part of the question to the answer, or to a
    list of answers, one for each time. Everything else is answered with Enter."""

    def __init__(self, script=None, *, leaves_at=0):
        self.script = {question: list(answer) if isinstance(answer, list) else answer
                       for question, answer in (script or {}).items()}
        self.leaves_at = leaves_at
        self.said, self.asked, self.hidden = [], [], []

    @property
    def heard(self):
        return '\n'.join(self.said)

    def say(self, text):
        self.said.append(text)

    def ask(self, question):
        self.asked.append(question)
        if len(self.asked) == self.leaves_at:
            raise EOFError
        if len(self.asked) > 150:
            raise AssertionError('This never ends:\n' + '\n'.join(self.said[-6:]))
        latest = next((text for text in reversed(self.said) if not text.startswith('  ')), '') + question
        for part, answer in self.script.items():
            if part in latest and answer != []:
                return answer.pop(0) if isinstance(answer, list) else answer
        return ''

    def ask_secret(self, question):
        answer = self.ask(question)
        self.hidden.append(answer)
        return answer


class Case(unittest.TestCase):
    ANSWERS = """
        [host]
        name = "titan"
        address = "192.0.2.20"
        [host.proxmox]
        endpoints = ["https://192.0.2.10:8006", "https://192.0.2.20:8006"]
        [host.power]
        driver = "ipmi"
        address = "192.0.2.21"
        user = "hostnap"
        [setup]
    """

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.folder.chmod(0o755)            # the user of the service must get to the files
        self.etc = self.folder / 'etc'
        self.file = self.etc / 'hostnap.toml'
        self.use(Lab(small_lab()))

    def use(self, lab):
        self.lab, self.world = lab, lab.world

    def fingerprint(self, url):
        member = {'192.0.2.10': 'atlas', '192.0.2.20': 'titan', '192.0.2.21': 'bmc'}.get(
            url.split('/')[2].rpartition(':')[0])
        if member is None:
            raise Unavailable(f'The certificate of {url} could not be read.', sent=False)
        return self.world.certificate_of(member)

    def run_setup(self, answers=None, person=None, **options):
        self.person = person or Person()
        files = options.pop('files', SystemFiles(NOBODY))
        return setup(answers, self.lab.ports(), files, self.person, config_file=self.file,
                     fingerprint=self.fingerprint, **options)

    def answers(self, *more):
        """A complete answers file, with secrets in files beside it."""
        answers = tomllib.loads(self.ANSWERS)
        marks = [self.world.certificate_of('atlas'), self.world.certificate_of('titan')]
        answers['host']['proxmox']['fingerprints'] = marks
        answers['setup'] = {'token_from': self.put('token', f'hostnap@pve!controller={TOKEN_VALUE}\n'),
                            'power_password_from': self.put('bmc', self.world.bmc.password + '\n')}
        for path, value in more:
            module._put(answers, path, value)
        return answers

    def put(self, name, content):
        path = self.folder / name
        path.write_text(content, 'utf-8')
        path.chmod(0o600)
        return str(path)

    def unattended(self, *more):
        return self.run_setup(self.answers(*more), unattended=True)

    def written(self):
        return sorted(path.name for path in self.etc.iterdir()) if self.etc.exists() else []

    def assert_no_secret_shown(self):
        for secret in (TOKEN_VALUE, self.world.bmc.password, self.world.plug.password):
            self.assertNotIn(secret, self.person.heard)
            if self.file.exists():
                self.assertNotIn(secret, self.file.read_text('utf-8'))


BMC_SCRIPT = {
    'What is the Proxmox machine called': 'titan', 'network address of titan': '192.0.2.20',
    'another machine in the same Proxmox cluster': '192.0.2.10', 'Is it the right one': 'y',
    'value of the token': TOKEN_VALUE, 'How can titan be switched on': 'ipmi',
    'address of the management controller': '192.0.2.21', 'password of that user': 'bmc-example-password'}


class Conversation(Case):
    def test_a_server_with_a_management_controller(self):
        done = self.run_setup(person=Person(BMC_SCRIPT))
        config = load(self.file)
        self.assertEqual(done.config, config)
        self.assertEqual((config.host.name, config.host.address), ('titan', '192.0.2.20'))
        self.assertEqual(config.host.proxmox.endpoints, ('https://192.0.2.10:8006', 'https://192.0.2.20:8006'))
        self.assertIsInstance(config.host.power, IpmiPower)
        self.assertEqual({guest.vmid: guest.role for guest in config.host.guests},
                         {4001: Role.SERVICE, 4002: Role.ON_DEMAND, 4101: Role.SERVICE})
        self.assertEqual(done.written, (self.etc / 'proxmox-token', self.etc / 'power-password', self.file))
        self.assertEqual((self.etc / 'proxmox-token').read_text(), f'hostnap@pve!controller={TOKEN_VALUE}\n')
        self.assertEqual((self.etc / 'power-password').read_text(), 'bmc-example-password\n')

    def test_the_file_holds_what_was_chosen_and_nothing_else(self):
        self.run_setup(person=Person(BMC_SCRIPT))
        self.assertEqual({re.sub(r'\[\d\]', '', path) for path in load(self.file).given}, {
            'host.name', 'host.address', 'host.proxmox.endpoints', 'host.proxmox.fingerprints',
            'host.proxmox.token_file', 'host.power.address', 'host.power.user', 'host.power.password_file',
            'host.sleep.idle', 'host.guest.vmid', 'host.guest.name', 'host.guest.role',
            'host.guest.stop_order'})

    def test_every_question_says_why_and_offers_what_it_can(self):
        person = Person(BMC_SCRIPT)
        self.run_setup(person=person)
        questions = [text for text in person.said if '?' in text.partition('\n  ')[0]]
        self.assertGreater(len(questions), 10)
        for text in questions:
            if 'Write them?' not in text:
                self.assertIn('\n  ', text, 'no reason is given')
        self.assertNotIn('!', re.sub(r'hostnap@pve!controller', '', person.heard))
        self.assertIn('  [30m] ', person.asked)

    def test_what_enter_means_is_shown_where_there_is_nothing_to_suggest(self):
        person = Person(BMC_SCRIPT)
        self.run_setup(person=person)
        self.assertEqual(person.asked.count('  [none] '), 2)    # another cluster member, and a plug

    def test_the_commands_for_proxmox_and_no_password_of_root(self):
        person = Person(BMC_SCRIPT)
        self.run_setup(person=person)
        self.assertIn('pveum user token add hostnap@pve controller --privsep 1', person.heard)
        self.assertIn('pveum acl modify /nodes/titan --roles HostnapNode', person.heard)
        self.assertIn('never needs the password of root', person.heard)
        self.assertNotIn('VM.Backup', person.heard)

    def test_secrets_are_typed_unseen_and_never_shown(self):
        person = Person(BMC_SCRIPT)
        self.run_setup(person=person)
        self.assertEqual(person.hidden, [TOKEN_VALUE, 'bmc-example-password'])
        self.assert_no_secret_shown()
        self.assertEqual(self.world.violations, [])
        self.assertNotIn('hush', repr(NewFile(self.file, 'hush', secret=True)))

    def test_a_certificate_that_is_not_the_right_one(self):
        """Nothing may be sent to it, and nobody may slip past with Enter."""
        for answer in ('n', ''):
            with self.subTest(answer), self.assertRaises(SetupEnded) as caught:
                self.run_setup(person=Person(BMC_SCRIPT | {'Is it the right one': answer}))
            self.assertIn('not confirmed', str(caught.exception))
            self.assertEqual(self.lab.asked, [])
            self.assertIn(self.world.certificate_of('atlas'), self.person.heard)
        self.assertEqual(self.written(), [])

    def test_a_computer_at_home_with_wake_on_lan(self):
        self.use(Lab(standalone_lab()))
        self.lab.neighbours['192.0.2.20'] = '00:00:5E:00:53:01'
        script = {'What is the Proxmox machine called': 'titan', 'network address of titan': '192.0.2.20',
                  'Is it the right one': 'y', 'value of the token': TOKEN_VALUE}
        self.run_setup(person=Person(script))      # everything else with Enter
        config = load(self.file)
        self.assertIsInstance(config.host.power, WolPower)
        power = config.host.power
        self.assertEqual((power.mac, power.broadcast, power.presumed_off),
                         ('00:00:5e:00:53:01', '192.0.2.255', True))
        self.assertEqual(config.host.proxmox.endpoints, ('https://192.0.2.20:8006',))
        self.assertIn('Wake-on: g', self.person.heard)
        with self.assertRaises(SetupEnded):
            self.file.unlink()
            self.run_setup(person=Person(script | {'three minutes of silence': 'n'}))

    def test_a_plug_as_witness(self):
        script = {key: value for key, value in BMC_SCRIPT.items() if 'management' not in key}
        script |= {'How can titan be switched on': 'wol', 'Does a Shelly plug': '192.0.2.22',
                   'password of the plug': self.world.plug.password}
        self.run_setup(person=Person(script))
        power = load(self.file).host.power
        self.assertEqual((power.meter.url, power.meter.mac), ('http://192.0.2.22:80', '00:00:5e:00:53:02'))
        self.assertFalse(power.presumed_off)
        self.assertIn('98 W', self.person.heard)
        self.assert_no_secret_shown()
        self.assertEqual(self.written(), ['hostnap.toml', 'plug-password', 'proxmox-token'])

    def test_redfish_with_its_certificate(self):
        self.run_setup(person=Person(BMC_SCRIPT | {'How can titan be switched on': 'redfish'}))
        power = load(self.file).host.power
        self.assertIsInstance(power, RedfishPower)
        self.assertEqual(power.url, 'https://192.0.2.21:443')
        self.assertEqual(power.fingerprints, (self.world.certificate_of('bmc').replace(':', '').lower(),))

    def test_a_wrong_answer_is_explained_and_asked_again(self):
        self.run_setup(person=Person(BMC_SCRIPT | {
            'network address of titan': ['https://titan', '192.0.2.20'],
            'unused before it may sleep': ['soon', '45m'],
            'How can titan be switched on': ['magic', 'ipmi']}))
        self.assertIn('is neither an IP address nor a host name', self.person.heard)
        self.assertIn('is not a duration', self.person.heard)
        self.assertEqual(load(self.file).host.sleep.idle_s, 2700)

    def test_a_wrong_token_can_be_corrected(self):
        wrong = '00000000-0000-4000-8000-000000000000'
        self.run_setup(person=Person(BMC_SCRIPT | {'value of the token': ['nonsense', wrong, TOKEN_VALUE],
                                                   'What do you want to do': '2'}))
        self.assertIn('The API token is wrong', self.person.heard)
        self.assertIn(TOKEN_VALUE, (self.etc / 'proxmox-token').read_text())

    def test_missing_rights_are_named_until_they_are_there(self):
        del self.lab.token.acl['/nodes/titan']['Sys.PowerMgmt']
        person = Person(BMC_SCRIPT)
        ask = person.ask

        def repair(question):
            if 'What do you want to do' in person.said[-1]:
                self.lab.token.acl['/nodes/titan']['Sys.PowerMgmt'] = 1
            return ask(question)
        person.ask = repair
        self.run_setup(person=person)
        self.assertIn('Sys.PowerMgmt on /nodes/titan', person.heard)
        self.assertIn('--roles HostnapNode', person.heard)
        self.assertTrue(self.file.exists())

    def test_a_password_that_the_controller_refuses(self):
        self.run_setup(person=Person(BMC_SCRIPT | {'password of that user': ['wrong', 'bmc-example-password'],
                                                   'Keep the password': 'n'}))
        self.assertIn('fail', self.person.heard)
        self.assertEqual((self.etc / 'power-password').read_text(), 'bmc-example-password\n')
        self.file.unlink()
        self.run_setup(person=Person(BMC_SCRIPT | {'password of that user': 'wrong',
                                                   'correct this now': 'n'}))
        self.assertTrue(self.file.exists())         # the owner may go on without it

    def test_another_power_method_after_a_failure_leaves_no_old_password(self):
        self.world.bmc.reachable = False
        self.run_setup(person=Person(BMC_SCRIPT | {'How can titan be switched on': ['ipmi', 'wol']}))
        self.assertIsInstance(load(self.file).host.power, WolPower)
        self.assertEqual(self.written(), ['hostnap.toml', 'proxmox-token'])

    def test_a_controller_with_several_machines(self):
        self.world.bmc.reachable = False
        self.run_setup(person=Person(BMC_SCRIPT | {
            'How can titan be switched on': 'redfish', 'correct this now': ['y', 'n'],
            'Which of its machines': '1'}))
        self.assertEqual(load(self.file).host.power.system, '1')

    def test_a_program_of_the_owner(self):
        self.lab.files['/opt/power'] = ''
        self.lab.simulation.runner.programs['power'] = self.lab._program('power', lambda argv: 'on\n')
        self.run_setup(person=Person(BMC_SCRIPT | {
            'How can titan be switched on': 'command',
            'Which command switches titan on': ['/opt/power --on "my', '/opt/power --on "my host"'],
            'Which command prints': '/opt/power --read'}))
        power = load(self.file).host.power
        self.assertEqual(power.turn_on, ('/opt/power', '--on', 'my host'))
        self.assertEqual(power.read, ('/opt/power', '--read'))
        self.assertFalse(power.presumed_off)

    def test_a_guest_gets_another_role(self):
        self.run_setup(person=Person(BMC_SCRIPT | {'Number of a guest': ['4999', '4001', '4001', ''],
                                                   'Its role': ['boss', 'ignore']}))
        roles = {guest.vmid: guest.role for guest in load(self.file).host.guests}
        self.assertEqual(roles, {4001: Role.IGNORE, 4002: Role.ON_DEMAND, 4101: Role.SERVICE})
        self.assertIn('no guest with this number', self.person.heard)

    def test_wake_times_and_their_time_zone(self):
        self.run_setup(person=Person(BMC_SCRIPT | {
            'wake by itself at fixed times': 'y', 'At what time': ['25:00', '18:00'], 'Until when': '22:30',
            'On which days': 'mon, fri'}))
        config = load(self.file)
        wake, = config.host.wake.schedules
        self.assertEqual((wake.name, wake.at.hour, wake.until.minute, wake.days), ('daily', 18, 30, {0, 4}))
        self.assertEqual(str(config.controller.time_zone), 'Europe/Berlin')

    def test_a_way_to_tell_the_owner(self):
        address = 'https://alerts.example.net/secret-path'
        self.run_setup(person=Person(BMC_SCRIPT | {'How should hostnap tell you': '2',
                                                   'address of the webhook': address}))
        self.assertEqual(load(self.file).notify.webhook_url_file, self.etc / 'webhook-url')
        self.assertEqual((self.etc / 'webhook-url').read_text(), address + '\n')
        self.assertNotIn('secret-path', self.person.heard + self.file.read_text())

    def test_an_address_for_alerts_that_hostnapd_would_refuse(self):
        address = 'https://alerts.example.net/x'
        self.run_setup(person=Person(BMC_SCRIPT | {
            'How should hostnap tell you': '2',
            'address of the webhook': ['http://alerts.example.net/x', 'my phone', address]}))
        self.assertEqual((self.etc / 'webhook-url').read_text(), address + '\n')
        self.assertEqual(self.person.heard.count('begins with https://'), 2)
        self.assertNotIn('my phone', self.person.heard)

    def test_a_choice_that_is_not_understood_is_asked_again(self):
        """Else somebody who types a word instead of a number has no alerts and does not know it."""
        self.run_setup(person=Person(BMC_SCRIPT | {
            'How should hostnap tell you': ['webhook', '4', '3'], 'Which command?': '/usr/local/bin/notify'}))
        self.assertEqual(load(self.file).notify.command, ('/usr/local/bin/notify',))
        self.assertEqual(self.person.heard.count('a number from 1 to 3'), 2)

    def test_a_password_with_a_strange_character_is_asked_again(self):
        self.run_setup(person=Person(BMC_SCRIPT | {
            'password of that user': ['bell\a', '', 'bmc-example-password']}))
        self.assertIn('one line of ordinary characters', self.person.heard)
        self.assertEqual((self.etc / 'power-password').read_text(), 'bmc-example-password\n')

    def test_a_token_that_was_made_before(self):
        """Proxmox shows its value only once, so whoever left setup after the commands needs a new one."""
        self.run_setup(person=Person(BMC_SCRIPT))
        self.assertIn('  pveum user token remove hostnap@pve controller\n', self.person.heard)
        self.assertIn('paste all of the above again', self.person.heard)

    def test_the_card_that_proxmox_knows_counts_before_the_one_that_answers(self):
        """The host may answer from a bridge or from another card."""
        self.lab.neighbours['192.0.2.20'] = '00:00:5E:00:53:99'
        self.run_setup(person=Person(BMC_SCRIPT | {'How can titan be switched on': 'wol'}))
        self.assertEqual(load(self.file).host.power.mac, '00:00:5e:00:53:01')

    def test_a_network_that_is_not_known_gets_the_general_broadcast_address(self):
        self.lab.missing_programs = {'ip'}
        self.run_setup(person=Person(BMC_SCRIPT | {'How can titan be switched on': 'wol'}))
        self.assertEqual(load(self.file).host.power.broadcast, '255.255.255.255')

    def test_a_guest_whose_settings_cannot_be_read(self):
        """An empty answer must not become a role with an invented reason."""
        self.world.faults.add('pve GET /nodes/titan/lxc/4101/config', 'status', times=None)
        self.run_setup(person=Person(BMC_SCRIPT))
        self.assertRegex(self.person.heard, r'4101 +nas +on_demand: its settings could not be read')
        self.assertIn('not be checked fully whether this machine runs on titan', self.person.heard)
        self.assertNotIn('4101   nas                 on_demand: it was started by hand', self.person.heard)

    def test_a_storage_that_the_token_cannot_see_is_named(self):
        del self.lab.token.acl['/']['Datastore.Audit']
        self.run_setup(person=Person(BMC_SCRIPT))
        self.assertIn('The token lacks Datastore.Audit on /', self.person.heard)
        self.assertNotIn('has every right it needs.', self.person.heard)

    def test_hostnap_on_the_host_itself_is_refused(self):
        self.lab.links = [link('192.0.2.51/24', card=NAS_CARD)]
        with self.assertRaises(Refused) as caught:
            self.run_setup(person=Person(BMC_SCRIPT))
        self.assertIn('nas (4101)', str(caught.exception))
        self.assertEqual(self.written(), [])

    def test_hostnap_on_a_host_that_is_known_by_name(self):
        self.lab.links = [link('192.0.2.20/24')]
        with self.assertRaises(Refused) as caught:
            self.unattended(('host.address', 'titan.example.net'))
        self.assertIn('it has the address 192.0.2.20', str(caught.exception))


class Leaving(Case):
    def test_leaving_at_any_question_leaves_nothing(self):
        self.run_setup(person=Person(BMC_SCRIPT))
        questions = len(self.person.asked)
        self.assertGreater(questions, 12)
        for path in self.etc.iterdir():
            path.unlink()
        self.etc.rmdir()
        for number in range(1, questions + 1):
            with self.subTest(question=number), self.assertRaises(SetupEnded):
                self.run_setup(person=Person(BMC_SCRIPT, leaves_at=number))
            self.assertFalse(self.etc.exists())

    def test_ctrl_c_and_no(self):
        person = Person(BMC_SCRIPT)
        person.ask = mock.Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(SetupEnded):
            self.run_setup(person=person)
        with self.assertRaises(SetupEnded):
            self.run_setup(person=Person(BMC_SCRIPT | {'Write them': 'n'}))
        self.assertEqual(self.written(), [])

    def test_an_end_in_the_middle_of_writing(self):
        """Before the last file is in its place nothing new may be left, whatever happens."""
        self.run_setup(person=Person(BMC_SCRIPT))
        old = {path.name: path.read_bytes() for path in self.etc.iterdir()}
        change = BMC_SCRIPT | {'unused before it may sleep': '2h', 'Replace what is there': 'y',
                               'Keep the API token': 'n', 'Keep the password': 'n'}
        self.lab.token.secret = '11111111-0000-4000-8000-000000000001'
        change['value of the token'] = self.lab.token.secret
        for error in (KeyboardInterrupt, OSError(28, 'No space left on device')):
            for step in (1, 2):
                with self.subTest(error=error, step=step):
                    calls, real = [], Path.replace

                    def cut(path, target, calls=calls, real=real, step=step, error=error):
                        calls.append(target)
                        if len(calls) == step:
                            raise error
                        return real(path, target)
                    with mock.patch.object(Path, 'replace', cut), self.assertRaises(HostnapError):
                        self.run_setup(person=Person(change))
                    self.assertEqual(len(calls), step)
                    self.assertEqual({path.name: path.read_bytes() for path in self.etc.iterdir()}, old)
        self.run_setup(person=Person(change))
        config = load(self.file)
        self.assertEqual(config.host.proxmox.token_file, self.etc / 'proxmox-token-2')
        self.assertIn('No longer used', self.person.heard)

    def test_ctrl_c_right_after_the_last_step_comes_too_late(self):
        real = Path.replace

        def late(path, target):
            real(path, target)
            if target == self.file:
                raise KeyboardInterrupt
        with mock.patch.object(Path, 'replace', late):
            self.run_setup(person=Person(BMC_SCRIPT))
        self.assertEqual(self.written(), ['hostnap.toml', 'power-password', 'proxmox-token'])

    def test_everything_is_on_the_disk_before_it_counts(self):
        """A power cut must not leave a new name with an empty file behind it."""
        steps, sync, rename = [], os.fsync, Path.replace

        def synced(descriptor):
            steps.append('folder' if stat.S_ISDIR(os.fstat(descriptor).st_mode) else 'file')
            sync(descriptor)

        def renamed(path, target):
            steps.append('rename')
            return rename(path, target)
        with mock.patch('os.fsync', synced), mock.patch.object(Path, 'replace', renamed):
            self.run_setup(person=Person(BMC_SCRIPT))
        self.assertEqual(steps, ['file'] * 3 + ['rename'] * 3 + ['folder'])

    def test_a_new_folder_can_only_be_changed_by_its_owner(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        self.run_setup(person=Person(BMC_SCRIPT))
        self.assertEqual(stat.S_IMODE(self.etc.stat().st_mode), 0o755)

    def test_remains_of_a_power_cut_do_not_matter(self):
        self.etc.mkdir()
        (self.etc / '.proxmox-token.new').write_text('half')
        self.run_setup(person=Person(BMC_SCRIPT))
        self.assertEqual(self.written(), ['hostnap.toml', 'power-password', 'proxmox-token'])


class Again(Case):
    def setUp(self):
        super().setUp()
        self.run_setup(person=Person(BMC_SCRIPT))
        front = ('\n[[front]]\nkind = "tcp"\nname = "desk"\nlisten = "192.0.2.5:3389"\n'
                 'target = "192.0.2.42:3389"\nguest = 4002\nallow = ["192.0.2.0/24"]\n')
        self.file.write_text(self.file.read_text() + front)

    def test_enter_keeps_everything_and_nothing_gets_lost(self):
        before = load(self.file)
        self.run_setup(person=Person({'Replace what is there': 'y'}))
        after = load(self.file)
        self.assertEqual(replace(after, given=frozenset()), replace(before, given=frozenset()))
        self.assertEqual(after.fronts[0].name, 'desk')
        self.assertIn('certificate that you confirmed before', self.person.heard)
        self.assertEqual(self.person.hidden, [])        # the secrets are kept too

    def test_a_change_is_shown_before_it_is_made(self):
        text = self.file.read_text()
        with self.assertRaises(SetupEnded):         # Enter does not replace anything
            self.run_setup(person=Person({'unused before it may sleep': '2h'}))
        self.assertEqual(self.file.read_text(), text)
        self.assertRegex(self.person.heard, r'(?m)^-idle = "30m"')
        self.assertRegex(self.person.heard, r'(?m)^\+idle = "2h"')
        self.run_setup(person=Person({'unused before it may sleep': '2h', 'Replace what is there': 'y'}))
        self.assertEqual(load(self.file).host.sleep.idle_s, 7200)

    def test_a_token_that_was_wrong_at_first_leaves_no_second_file(self):
        """The right one is in its file already."""
        self.run_setup(person=Person({
            'Keep the API token': 'n', 'What do you want to do': '2', 'Replace what is there': 'y',
            'value of the token': ['00000000-0000-4000-8000-000000000000', TOKEN_VALUE]}))
        self.assertEqual(self.written(), ['hostnap.toml', 'power-password', 'proxmox-token'])

    def change(self, *pairs):
        text = self.file.read_text()
        for old, new in pairs:
            self.assertIn(old, text)
            text = text.replace(old, new, 1)
        self.file.write_text(text)
        return text

    def test_a_mistake_in_the_old_file_is_told_before_the_first_question(self):
        good = self.file.read_text()
        for text, word in ((good + '\n[backup]\nwindwo = 3\n', 'backup.windwo'),
                           (good.replace('[host.proxmox]', '[host.proxmox]\ntimeout = "soon"'),
                            'host.proxmox.timeout'),
                           ('name = titan\n', 'not valid TOML')):
            with self.subTest(word):
                self.file.write_text(text)
                with self.assertRaises(BadConfig) as caught:
                    self.run_setup(person=Person())
                self.assertIn(word, str(caught.exception))
                self.assertIn('move it away', caught.exception.hint)
                self.assertEqual((self.person.asked, self.file.read_text()), ([], text))

    def test_more_servers_and_fingerprints_than_setup_asks_for_are_kept(self):
        spare = 'ab' * 32
        self.change(('endpoints = ["https://192.0.2.10:8006", "https://192.0.2.20:8006"]',
                     'endpoints = ["https://192.0.2.20:8006", "https://192.0.2.10:443", '
                     '"https://192.0.2.10:8006"]'),
                    ('fingerprints = [', f'fingerprints = ["{spare}", '))
        before = load(self.file)
        self.run_setup(person=Person({'unused before it may sleep': '2h', 'Replace what is there': 'y'}))
        after = load(self.file).host.proxmox
        self.assertEqual((after.endpoints, after.fingerprints),
                         (before.host.proxmox.endpoints, before.host.proxmox.fingerprints))
        self.assertIn('1 in host.proxmox.fingerprints that no server shows', self.person.heard)

    def test_fingerprints_of_other_servers_are_not_kept(self):
        self.change(('endpoints = ["https://192.0.2.10:8006", "https://192.0.2.20:8006"]',
                     'endpoints = ["https://192.0.2.98:8006"]'),
                    ('fingerprints = [', f'fingerprints = ["{"ab" * 32}", '))
        self.run_setup(person=Person({'another machine in the same Proxmox cluster': '192.0.2.10',
                                      'Replace what is there': 'y'}))
        self.assertEqual(len(load(self.file).host.proxmox.fingerprints), 2)

    def test_a_host_that_has_moved_is_not_offered_as_another_machine(self):
        self.change(('address = "192.0.2.20"', 'address = "192.0.2.99"'),
                    ('"https://192.0.2.20:8006"', '"https://192.0.2.99:8006"'))
        self.run_setup(person=Person({'network address of titan': '192.0.2.20',
                                      'Replace what is there': 'y'}))
        self.assertEqual(load(self.file).host.proxmox.endpoints,
                         ('https://192.0.2.10:8006', 'https://192.0.2.20:8006'))

    def test_another_member_replaces_the_one_before(self):
        self.run_setup(person=Person({'another machine in the same Proxmox cluster': 'none',
                                      'Replace what is there': 'y'}))
        self.assertEqual(load(self.file).host.proxmox.endpoints, ('https://192.0.2.20:8006',))
        self.run_setup(person=Person({'another machine in the same Proxmox cluster': '192.0.2.10, 192.0.2.20',
                                      'Replace what is there': 'y', 'Is it the right one': 'y'}))
        self.assertEqual(load(self.file).host.proxmox.endpoints,
                         ('https://192.0.2.10:8006', 'https://192.0.2.20:8006'))

    def test_the_way_to_recognise_the_servers_is_kept(self):
        """A pin would stop fitting at the next renewal, and Enter would end setup."""
        authority = self.put('ca.pem', 'x')
        self.file.write_text(re.sub(r'(?m)^fingerprints = .*$', f'ca_file = "{authority}"',
                                    self.file.read_text()))
        change = {'unused before it may sleep': '2h', 'Replace what is there': 'y'}
        self.run_setup(person=Person(change))
        proxmox = load(self.file).host.proxmox
        self.assertEqual((str(proxmox.ca_file), proxmox.fingerprints), (authority, ()))
        self.assertIn(authority, self.person.heard)
        self.run_setup(person=Person(change | {'So far hostnap recognises': 'n', 'Is it the right one': 'y'}))
        proxmox = load(self.file).host.proxmox
        self.assertEqual((proxmox.ca_file, len(proxmox.fingerprints)), (None, 2))

    def test_a_failure_loses_no_setting_of_the_power(self):
        """An old management controller may never answer without its cipher suite."""
        self.change(('# cipher_suite = 17', 'cipher_suite = 3'))
        self.run_setup(person=Person({
            'Replace what is there': 'y', 'Keep the password': 'n',
            'password of that user': ['wrong', 'bmc-example-password']}))
        self.assertIn('fail', self.person.heard)
        self.assertEqual(load(self.file).host.power.cipher_suite, 3)

    def test_silence_no_longer_counts_once_a_plug_can_tell(self):
        first = {'How can titan be switched on': 'wol', 'Replace what is there': 'y'}
        self.run_setup(person=Person(first))
        self.assertTrue(load(self.file).host.power.presumed_off)
        self.run_setup(person=Person(first | {'Does a Shelly plug': '192.0.2.22',
                                              'password of the plug': self.world.plug.password}))
        self.assertFalse(load(self.file).host.power.presumed_off)

    @needs_root
    def test_the_rights_of_a_file_that_is_kept_are_put_right_too(self):
        place = Path(self.put('webhook', 'https://alerts.example.net/x\n'))
        place.chmod(0o644)
        self.change(('\n[notify]\n', f'\n[notify]\nwebhook_url_file = "{place}"\n'))
        self.run_setup(person=Person({'Replace what is there': 'y'}))
        self.assertEqual(stat.S_IMODE(place.stat().st_mode), 0o600)

    def test_an_address_for_alerts_that_is_of_no_use(self):
        """It is asked for again; one that is fine is not talked about."""
        place = Path(self.put('webhook', 'http://alerts.example.net/x\n'))
        self.change(('\n[notify]\n', f'\n[notify]\nwebhook_url_file = "{place}"\n'))
        address = 'https://alerts.example.net/x'
        script = {'Replace what is there': 'y', 'address of the webhook': address}
        self.run_setup(person=Person(script))
        self.assertEqual(load(self.file).notify.webhook_url_file, self.etc / 'webhook-url')
        self.assertEqual((self.etc / 'webhook-url').read_text(), address + '\n')
        self.run_setup(person=Person(script))
        self.assertNotIn('webhook', self.person.heard)

    def test_a_plug_can_be_added_and_removed(self):
        self.run_setup(person=Person({'Does a Shelly plug': '192.0.2.22', 'Replace what is there': 'y',
                                      'password of the plug': self.world.plug.password}))
        self.assertIsNotNone(load(self.file).host.power.meter)
        self.run_setup(person=Person({'Does a Shelly plug': 'none', 'Replace what is there': 'y'}))
        self.assertIsNone(load(self.file).host.power.meter)
        self.assertIn(f'No longer used: {self.etc / "plug-password"}', self.person.heard)

    def test_another_power_driver_takes_nothing_over_from_the_old_one(self):
        self.run_setup(person=Person({'How can titan be switched on': 'wol', 'Replace what is there': 'y'}))
        self.assertIsInstance(load(self.file).host.power, WolPower)


class Unattended(Case):
    def test_an_answers_file_is_enough(self):
        done = self.unattended()
        self.assertEqual(self.person.asked, [])
        self.assertEqual(done.config.host.sleep.idle_s, 1800)
        self.assertNotIn('host.sleep.idle', done.config.given)     # nobody chose it
        self.assertEqual({guest.vmid for guest in done.config.host.guests}, {4001, 4002, 4101})
        self.assert_no_secret_shown()

    @needs_root
    def test_the_result_passes_the_checks(self):
        self.unattended(('notify.command', ['/usr/local/bin/notify']))
        with as_user(NOBODY):
            config = load(self.file)
            self.assertEqual(file_problems(config), ())
            checkup = check(config, self.lab.ports(read_secret), proven=['bmc'])
        self.assertEqual([one for one in checkup.findings if one.level != 'pass'], [])

    @needs_root
    def test_the_files_belong_to_the_right_user(self):
        self.unattended()
        nobody = pwd.getpwnam(NOBODY)
        for name, mode, owner in (('hostnap.toml', 0o644, 0), ('proxmox-token', 0o600, nobody.pw_uid),
                                  ('power-password', 0o600, nobody.pw_uid)):
            found = (self.etc / name).stat()
            self.assertEqual((stat.S_IMODE(found.st_mode), found.st_uid), (mode, owner), name)

    @needs_root
    def test_a_secret_is_never_readable_for_others_not_even_for_a_moment(self):
        seen, real = [], os.fchown

        def look(descriptor, *owner):
            seen.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
            real(descriptor, *owner)
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        with mock.patch('os.fchown', look):
            self.unattended()
        self.assertEqual(seen, [0o600, 0o600])

    @needs_root
    def test_a_secret_file_with_wrong_rights_is_put_right(self):
        """The right content is not enough: others could read it, or hostnapd could not."""
        nobody = pwd.getpwnam(NOBODY).pw_uid
        self.unattended()
        token = self.etc / 'proxmox-token'
        for mode, owner, word in ((0o644, 0, 'other users'), (0o640, nobody, 'other users'),
                                  (0o600, 0, 'cannot be read by the user nobody'),
                                  (0o600, 1234, 'another user')):
            with self.subTest(mode=oct(mode), owner=owner):
                os.chown(token, owner, 0)
                token.chmod(mode)
                self.assertEqual(self.unattended().written, (token,))
                found = token.stat()
                self.assertEqual((stat.S_IMODE(found.st_mode), found.st_uid), (0o600, nobody))
                self.assertIn(word, self.person.heard)
                self.assertIn('change that secret too', self.person.heard)
        self.file.chmod(0o600)
        self.assertEqual(self.unattended().written, (self.file,))
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o644)

    @needs_root
    def test_a_secret_file_that_the_owner_made_by_hand(self):
        self.etc.mkdir()
        token = self.etc / 'my-token'
        token.write_text(f'hostnap@pve!controller={TOKEN_VALUE}\n')
        token.chmod(0o644)
        self.unattended(('setup.token_from', None), ('host.proxmox.token_file', str(token)))
        with as_user(NOBODY):
            self.assertEqual(file_problems(load(self.file)), ())

    @needs_root
    def test_a_folder_that_the_service_cannot_enter(self):
        closed = self.folder / 'closed'
        closed.mkdir(mode=0o700)
        with self.assertRaises(HostnapError) as caught:
            self.unattended(('host.proxmox.token_file', str(closed / 'token')))
        self.assertIn(f'the folder {closed} is closed', str(caught.exception))
        self.assertEqual((self.written(), list(closed.iterdir())), ([], []))
        (closed / 'inner').mkdir()
        (self.folder / 'way-in').symlink_to(closed / 'inner')
        with self.assertRaises(HostnapError):
            self.unattended(('host.proxmox.token_file', str(self.folder / 'way-in' / 'token')))
        os.chown(closed, 0, pwd.getpwnam(NOBODY).pw_gid)
        closed.chmod(0o750)
        self.unattended(('host.proxmox.token_file', str(closed / 'token')))
        with as_user(NOBODY):
            self.assertEqual(file_problems(load(self.file)), ())

    def test_the_same_answers_again_change_nothing(self):
        self.unattended()
        times = {path: path.stat().st_mtime_ns for path in self.etc.iterdir()}
        self.assertEqual(self.unattended().written, ())
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.etc.iterdir()}, times)

    def test_an_existing_configuration_is_not_replaced_unasked(self):
        self.unattended()
        text = self.file.read_text()
        with self.assertRaises(Refused) as caught:
            self.unattended(('host.sleep.idle', '1h'))
        self.assertIn('overwrite = true', caught.exception.hint)
        self.assertRegex(self.person.heard, r'(?m)^\+idle = "1h"')
        self.assertEqual(self.file.read_text(), text)
        self.unattended(('host.sleep.idle', '1h'), ('setup.overwrite', True))
        self.assertEqual(load(self.file).host.sleep.idle_s, 3600)

    def test_what_is_missing_is_named(self):
        for path, word in (('host.name', 'host.name'), ('host.address', 'host.address'),
                           ('host.proxmox.endpoints', 'endpoints'), ('host.power.user', 'host.power.user'),
                           ('host.power.driver', 'host.power.driver'), ('setup.token_from', 'token_from'),
                           ('setup.power_password_from', 'power_password_from')):
            with self.subTest(path), self.assertRaises(BadConfig) as caught:
                self.unattended((path, None))
            self.assertIn(word, f'{caught.exception} {caught.exception.hint}')
        self.assertEqual(self.written(), [])

    def test_certificates_are_shown_and_not_trusted_unseen(self):
        with self.assertRaises(BadConfig) as caught:
            self.unattended(('host.proxmox.fingerprints', None))
        for member in ('atlas', 'titan'):
            self.assertIn(self.world.certificate_of(member), caught.exception.hint)
        self.assertEqual(self.lab.asked, [])

    def test_mistakes_in_the_answers(self):
        for path, value, word in (('host.address', 'https://titan', 'neither an IP address'),
                                  ('host.sleep.idle', 'soon', 'not a duration'),
                                  ('host.sleep.idel', '30m', 'Did you mean "idle"'),
                                  ('host.guest', [{'vmid': 4001, 'role': 'boss'}], 'not known'),
                                  ('host.guest', [{'role': 'service'}], 'is missing'),
                                  ('setup.token', TOKEN_VALUE, 'setup.token is not known'),
                                  ('setup.overwrite', 'yes', 'not usable'),
                                  ('setup.token_from', '/nowhere/token', 'no file /nowhere/token')):
            with self.subTest(path=path, value=value), self.assertRaises(BadConfig) as caught:
                self.unattended((path, value))
            self.assertIn(word, f'{caught.exception} {caught.exception.hint}')
            self.assertNotIn(TOKEN_VALUE, str(caught.exception))
        self.assertEqual(self.written(), [])

    def test_power_that_cannot_be_read_ends_it(self):
        self.world.bmc.reachable = False
        with self.assertRaises(HostnapError) as caught:
            self.unattended()
        self.assertIn('BMC', str(caught.exception))
        self.assertEqual(self.written(), [])

    def test_a_host_that_does_not_answer_ends_it(self):
        self.world.request_shutdown('outsider', 'person')
        self.world.advance(300)
        with self.assertRaises(HostnapError) as caught:
            self.unattended()
        self.assertIn('titan itself does not answer', str(caught.exception))
        self.assertEqual(self.written(), [])

    def test_a_secret_that_is_not_one_line(self):
        for content in ('', ' \n', 'one\ntwo\n', 'bell\a\n'):
            for order in ('token_from', 'power_password_from'):
                with self.subTest(content=content, order=order), self.assertRaises(BadConfig) as caught:
                    self.unattended((f'setup.{order}', self.put('odd', content)))
                self.assertIn('one line of text', str(caught.exception))
        self.assertEqual(self.written(), [])

    def test_an_address_for_alerts_that_is_of_no_use(self):
        bad, good = self.put('bad', 'http://alerts.example.net/x'), self.put('good', 'https://alerts.example.net/x')
        for setting in ('setup.webhook_from', 'notify.webhook_url_file'):
            with self.subTest(setting), self.assertRaises(BadConfig) as caught:
                self.unattended((setting, bad))
            self.assertIn('begins with https://', caught.exception.hint)
            self.assertNotIn('alerts.example.net', f'{caught.exception} {caught.exception.hint}')
        self.assertEqual(self.written(), [])
        self.unattended(('notify.webhook_url_file', good))
        self.assertEqual(str(load(self.file).notify.webhook_url_file), good)

    def test_a_guest_whose_settings_cannot_be_read_needs_a_role_from_the_owner(self):
        self.world.faults.add('pve GET /nodes/titan/lxc/4101/config', 'status', times=None)
        with self.assertRaises(Unavailable) as caught:
            self.unattended()
        self.assertIn('nas (4101)', str(caught.exception))
        self.assertEqual(self.written(), [])
        self.unattended(('host.guest', [{'vmid': 4101, 'role': 'service'}]))
        self.assertIn('not be checked fully whether this machine runs on titan', self.person.heard)

    def test_a_sign_that_this_is_the_host_itself_is_told(self):
        self.lab.machine_name = 'titan'
        self.unattended()
        self.assertIn('Signs that this machine runs on titan itself', self.person.heard)

    def test_a_guest_that_is_not_there(self):
        self.unattended(('host.guest', [{'vmid': 4999}]))
        self.assertIn('Guest 4999 from the answers is not on titan', self.person.heard)

    def test_a_password_that_ipmi_cannot_use(self):
        with self.assertRaises(HostnapError) as caught:
            self.unattended(('setup.power_password_from', self.put('long', 'x' * 21)))
        self.assertIn('longer than the 20 bytes', str(caught.exception))
        self.assertEqual(self.written(), [])

    def test_what_can_be_found_out_need_not_be_said(self):
        done = self.unattended(('host.power', {'driver': 'wol', 'mac': '00:00:5E:00:53:01',
                                               'presumed_off': True}))
        self.assertEqual(done.config.host.power.broadcast, '192.0.2.255')

    def test_an_address_for_alerts_from_the_answers_can_be_corrected(self):
        address = 'https://alerts.example.net/x'
        self.run_setup(self.answers(('setup.webhook_from', self.put('bad', 'my phone'))),
                       Person({'address of the webhook': address}))
        self.assertEqual((self.etc / 'webhook-url').read_text(), address + '\n')

    def test_a_mistake_that_no_question_is_about_does_not_ask_for_ever(self):
        with self.assertRaises(BadConfig) as caught:
            self.run_setup(self.answers(('host.proxmox.timeout', 'soon')), Person())
        self.assertIn('host.proxmox.timeout', str(caught.exception))

    def test_a_person_can_fill_the_gaps_of_the_answers(self):
        answers = self.answers(('host.address', 'https://titan'), ('host.power.user', None))
        self.run_setup(answers, Person({'network address of titan': '192.0.2.20'}))
        self.assertIn('neither an IP address', self.person.heard)
        self.assertNotIn('What is the Proxmox machine called', self.person.heard)
        self.assertEqual(load(self.file).host.power.user, 'hostnap')

    def test_all_other_settings_are_taken_over(self):
        window = {'name': 'nightly', 'at': '02:30', 'job': [
            {'kind': 'vzdump', 'name': 'vms', 'guests': [4001], 'storage': 'backup1', 'max_runtime': '1h'}]}
        done = self.unattended(('backup.window', [window]), ('host.wake.linger', '20m'),
                               ('host.guest', [{'vmid': 4001, 'traffic_limit': '1 MiB/s'}]))
        self.assertEqual(done.config.backup.windows[0].jobs[0].storage, 'backup1')
        self.assertEqual(done.config.host.wake.linger_s, 1200)
        self.assertEqual(str(done.config.controller.time_zone), 'Europe/Berlin')       # the machine's own
        self.assertEqual(done.config.host.guest(4001).traffic_limit, 1 << 20)
        self.assertEqual(len(done.config.host.guests), 3)

    def test_backups_need_their_rights_and_only_then(self):
        del self.lab.token.acl['/storage/backup1'], self.lab.token.acl['/vms/4001']
        self.unattended()
        self.file.unlink()
        window = {'name': 'nightly', 'at': '02:30', 'job': [
            {'kind': 'vzdump', 'name': 'vms', 'guests': [4001], 'storage': 'backup1', 'max_runtime': '1h'}]}
        with self.assertRaises(Refused) as caught:
            self.unattended(('backup.window', [window]))
        self.assertIn('VM.Backup on /vms/4001', str(caught.exception))
        self.assertIn('acl modify /vms/4001 --roles HostnapBackup', caught.exception.hint)
        self.assertIn('/storage/backup1', caught.exception.hint)

    def test_the_answers_file(self):
        path = self.put('answers.toml', '[setup]\ntoken_from = "/x"\n')
        self.assertEqual(read_answers(path), {'setup': {'token_from': '/x'}})
        for bad, word in ((self.put('bad.toml', 'name = titan\n'), 'not valid TOML'),
                          (str(self.folder / 'none'), 'no answers file')):
            with self.assertRaises(BadConfig) as caught:
                read_answers(bad)
            self.assertIn(word, str(caught.exception))

    @needs_root
    def test_a_folder_that_may_not_be_written_is_told_before_anything_else(self):
        self.etc.mkdir()
        with as_user(NOBODY), self.assertRaises(HostnapError) as caught:
            self.run_setup(person=Person(BMC_SCRIPT))
        self.assertIn('sudo hostnap setup', caught.exception.hint)
        self.assertEqual(self.person.asked, [])

    @needs_root
    def test_a_user_that_is_missing_is_told_before_anything_else(self):
        with self.assertRaises(HostnapError) as caught:
            self.run_setup(person=Person(BMC_SCRIPT), files=SystemFiles('nobody-like-this'))
        self.assertIn('nobody-like-this', str(caught.exception))
        self.assertEqual(self.person.asked, [])


class Proposals(unittest.TestCase):
    def sheet(self, vmid=4001, *, running=True, **settings):
        return GuestSheet(GuestState(vmid, 'qemu', f'g{vmid}', 'running' if running else 'stopped'), settings)

    def test_roles(self):
        for sheet, role, word in ((self.sheet(onboot=1), Role.SERVICE, 'starts with the host'),
                                  (self.sheet(), Role.ON_DEMAND, 'by hand'),
                                  (self.sheet(running=False), Role.ON_DEMAND, 'only when it is needed')):
            proposed, reason = proposed_role(sheet)
            self.assertIs(proposed, role)
            self.assertIn(word, reason)

    def test_the_order_is_the_reverse_of_the_start(self):
        sheets = [self.sheet(1, startup='order=1,up=30'), self.sheet(2, startup='3'), self.sheet(3)]
        orders = module._stop_orders(sheets)
        self.assertEqual(sorted(orders, key=orders.get), [3, 2, 1])     # what starts first stops last
        self.assertEqual(module._stop_orders([self.sheet(1), self.sheet(2)]), {})


class TheFile(Case):
    def test_every_example_of_a_default_is_a_valid_setting_with_that_default(self):
        """A comment that is wrong when its "#" is removed would be worse than none."""
        self.use(Lab(small_lab()))
        for driver in ('ipmi', 'wol'):
            power = [] if driver == 'ipmi' else [('host.power', {
                'driver': 'wol', 'mac': '00:00:5E:00:53:01', 'broadcast': '192.0.2.255',
                'presumed_off': True})]
            self.unattended(*power, ('setup.overwrite', True))
            text = self.file.read_text()
            opened, count = re.subn(r'(?m)^# ([a-z_]+ = )', r'\1', text)
            self.assertGreater(count, 30)
            plain, explicit = parse(text), parse(opened)
            self.assertEqual(replace(explicit, given=plain.given), plain)
            self.assertEqual(len(explicit.given), len(plain.given) + count)

    def test_it_explains_itself(self):
        self.unattended()
        text = self.file.read_text()
        self.assertIn('address = "192.0.2.20"  # its own network address', text)
        self.assertIn('role = "on_demand"  # it is off and does not start with the host', text)
        self.assertIn('# traffic_limit = "64 KiB/s"  # a guest', text)
        self.assertIn('# check_every = "1m"  # time between', text)
        self.assertIn('#   [[backup.window]]  backups', text)
        self.assertIn('#   reclaimable  ', text)
        self.assertNotIn('\r', text)

    def test_values_survive_the_way_into_the_file(self):
        command = ['/bin/say', 'a "quote"', 'back\\slash', 'tab\there', 'ümlaut', '\x7f', '']
        whole = {'host': {'name': 'titan', 'address': '192.0.2.20',
                          'proxmox': {'endpoints': ['https://192.0.2.20'], 'token_file': '/t',
                                      'system_trust': True},
                          'power': {'driver': 'command', 'turn_on': command, 'presumed_off': True},
                          'wake': {'schedule': [{'name': 'a', 'at': tomllib.loads('t = 07:05:00')['t']}]}},
                 'controller': {'time_zone': 'Europe/Berlin'}}
        config = parse(render(whole, {}))
        self.assertEqual(config.host.power.turn_on, tuple(command))
        self.assertEqual(config.host.wake.schedules[0].at.minute, 5)

    def test_guests_that_start_by_hand_on_a_busy_host(self):
        self.world.add_guest(Guest(4003, 'lab', onboot=False), running=True)
        self.unattended()
        self.assertIs(load(self.file).host.guest(4003).role, Role.ON_DEMAND)


class Addresses(unittest.TestCase):
    def test_what_people_type(self):
        for typed, address in (('192.0.2.20', 'https://192.0.2.20:8006'), ('titan:443', 'https://titan:443'),
                               ('2001:db8::7', 'https://[2001:db8::7]:8006'),
                               ('[2001:db8::7]:443', 'https://[2001:db8::7]:443'),
                               ('https://titan', 'https://titan')):
            self.assertEqual(module._as_url(typed, 8006), address)


class TheTerminal(unittest.TestCase):
    def test_a_password_is_read_unseen(self):
        with mock.patch('getpass.getpass', return_value='hush') as unseen, \
                mock.patch('builtins.input') as seen:
            self.assertEqual(Terminal().ask_secret('> '), 'hush')
        unseen.assert_called_once_with('> ')
        seen.assert_not_called()


class as_user:
    """For a while, be the user that hostnapd runs as; the tests themselves run as root."""

    def __init__(self, name):
        self.user = pwd.getpwnam(name)
        self.groups = os.getgroups()

    def __enter__(self):
        os.setgroups([])
        os.setegid(self.user.pw_gid)
        os.seteuid(self.user.pw_uid)

    def __exit__(self, *_):
        os.seteuid(0)
        os.setegid(0)
        os.setgroups(self.groups)


if __name__ == '__main__':
    unittest.main()
