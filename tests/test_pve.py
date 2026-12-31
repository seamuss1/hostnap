import unittest
from collections.abc import Callable
from functools import partial
from typing import Any

from hostnap.model import BadConfig, HostnapError, Power, Unavailable
from hostnap.ports import Answer
from hostnap.pve import LOOK_S, Endpoint, PeerUnreachable, PveClient, Rejected

SECRET = '11111111-2222-3333-4444-555555555555'
TOKEN = f'hostnap@pve!controller={SECRET}'
STARTED = 0x6B2C3D40
NOW = STARTED + 240.0
UPTIME = 3600               # of the host at NOW
UPID = 'UPID:titan:0004F2A1:00052080:6B2C3D40:{}:{}:{}:'    # started at an uptime of 3360 s
MINE = 'hostnap@pve!controller'
START_TASK = UPID.format('qmstart', 4001, MINE)
BACKUP_TASK = UPID.format('vzdump', 4001, MINE)


class FakeClock:
    def __init__(self) -> None:
        self.passed = 0.0

    def now(self) -> float:
        return NOW + self.passed

    def monotonic(self) -> float:
        return self.passed


def data(value: Any, **more: Any) -> Answer:
    return Answer(200, 'OK', {'data': value, **more}, {})


def error(status: int, reason: str = 'Error', body: Any = None) -> Answer:
    return Answer(status, reason, body, {})


class Api:
    """One endpoint. ``answers`` maps 'GET /path' to an answer, an exception, or a list of them
    that is used up from the front. Anything else is refused the way Proxmox does."""

    def __init__(self, answers: dict[str, Any] | None = None) -> None:
        self.answers = answers or {}
        self.calls: list[tuple[str, dict[str, Any], dict[str, str], float]] = []

    def request(self, method, path, params=None, *, headers=None, timeout_s=10.0):
        assert path.startswith('/api2/json/')
        key = f'{method} {path.removeprefix("/api2/json")}'
        self.calls.append((key, dict(params or {}), dict(headers or {}), timeout_s))
        answer = self.answers.get(key, error(501, 'Not implemented'))
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def asked(self, start: str = '') -> list[str]:
        return [call[0] for call in self.calls if call[0].startswith(start)]


def standalone() -> dict[str, Any]:
    """Recorded shapes: integers for booleans, absent optional fields, numbers as text."""
    return {
        'GET /cluster/status': data([{'type': 'node', 'id': 'node/titan', 'name': 'titan', 'ip': '192.0.2.20',
                                      'local': 1, 'nodeid': 0, 'online': 1, 'level': ''}]),
        'GET /nodes/titan/status': data({'uptime': UPTIME, 'loadavg': ['0.10', '0.05', '0.01']}),
        'GET /access/permissions': data({'/': {'Sys.Audit': 1, 'VM.Audit': 1}, '/vms': {'VM.Audit': 1},
                                         '/access': {'Sys.Audit': 1, 'VM.Audit': 1}}),
        'GET /access/acl': data([{'path': '/', 'type': 'token', 'ugid': 'hostnap@pve!controller',
                                  'roleid': 'HostnapRead', 'propagate': 1}]),
        'GET /nodes/titan/qemu': data([{'vmid': 4001, 'name': 'media', 'status': 'running'},
                                       {'vmid': 4009, 'name': 'golden', 'status': 'stopped', 'template': 1}]),
        'GET /nodes/titan/lxc': data([{'vmid': '4101', 'name': 'dns', 'status': 'stopped', 'type': 'lxc'}]),
        'GET /nodes/titan/qemu/4001/status/current': data({
            'vmid': 4001, 'name': 'media', 'status': 'running', 'qmpstatus': 'running', 'uptime': 3000,
            'netin': '123', 'netout': 456, 'agent': 1, 'ha': {'managed': 0}, 'tags': 'gpu;keep-awake',
            'lock': 'backup'}),
        'GET /nodes/titan/lxc/4101/status/current': data({
            'vmid': 4101, 'name': 'dns', 'status': 'stopped', 'type': 'lxc', 'uptime': 0, 'netin': 0}),
        'GET /nodes/titan/tasks': data([]),
        'GET /cluster/ha/resources': data([]),
    }


def clustered(*, titan: int = 1, quorate: int = 1, others: dict[str, int] | None = None,
              qdevice: dict[str, str] | None = None) -> dict[str, Any]:
    members = {'titan': titan, **(others or {'atlas': 1, 'hermes': 1})}
    return standalone() | {
        'GET /cluster/status': data([
            {'type': 'node', 'id': f'node/{name}', 'name': name, 'online': online, 'local': 0}
            for name, online in members.items()
        ] + [{'type': 'cluster', 'id': 'cluster', 'name': 'lab', 'nodes': len(members), 'quorate': quorate}]),
        'GET /cluster/config/nodes': data([{'node': name, 'name': name, 'quorum_votes': '1'}
                                           for name in members]),
        'GET /cluster/config/qdevice': data(qdevice or {}),
    }


def client(*apis: Api, node: str = 'titan') -> PveClient:
    names = ('atlas', 'titan')
    return PveClient(node, [Endpoint(names[i], api) for i, api in enumerate(apis)], TOKEN, FakeClock())


class Case(unittest.TestCase):
    def raises(self, kind: type[HostnapError], act: Callable[[], Any]) -> Any:
        with self.assertRaises(kind) as caught:
            act()
        self.assertNotIn(SECRET, f'{caught.exception} {caught.exception.hint} {caught.exception!r}')
        return caught.exception


class Requests(Case):
    def test_invalid_uptime_is_never_a_boot_time(self) -> None:
        for uptime in (None, 0, -5, float('nan'), True, 'unknown'):
            with self.subTest(uptime=uptime):
                api = Api(standalone() | {'GET /nodes/titan/status': data({'uptime': uptime})})
                self.raises(Unavailable, client(api).booted_at)
                self.assertFalse(client(api).view().api)

    def test_default_and_overridden_timeouts_reach_the_transport(self) -> None:
        for settings, expected in (({}, 10.0), ({'timeout_s': 7.0}, 7.0)):
            with self.subTest(settings=settings):
                api = Api(standalone())
                subject = PveClient('titan', [Endpoint('titan', api)], TOKEN, FakeClock(), **settings)
                subject.booted_at()
                subject.booted_at(offline=True)
                self.assertEqual([call[3] for call in api.calls], [expected, 5.0])

    def test_the_token_goes_into_the_header_and_nowhere_else(self) -> None:
        api = Api(standalone())
        subject = client(api)
        subject.view()
        for _, params, headers, _ in api.calls:
            self.assertEqual({'Authorization': f'PVEAPIToken={TOKEN}'}, headers)
            self.assertNotIn(SECRET, str(params))
        self.assertNotIn(SECRET, repr(subject))

    def test_an_unusable_token_is_refused_without_showing_it(self) -> None:
        for token in (SECRET, f'hostnap@pve={SECRET}', f'hostnap!controller={SECRET}', f'{TOKEN} x', ''):
            with self.subTest(token):
                self.raises(BadConfig, lambda token=token: PveClient(
                    'titan', [Endpoint('titan', Api())], token, FakeClock()))
        self.raises(BadConfig, lambda: client(Api(), node='../x'))

    def test_failures_keep_their_kind(self) -> None:
        for status, code in ((400, 'bad_request'), (401, 'unauthorised'), (403, 'forbidden'),
                             (500, 'server_error'), (501, 'server_error'), (302, 'unexpected')):
            with self.subTest(status):
                api = Api({'GET /version': error(status, 'why it\nfailed')})
                caught = self.raises(Rejected, client(api).version)
                self.assertEqual((status, code), (caught.status, caught.code))
                self.assertIn('why it failed', str(caught))

    def test_a_good_status_with_a_foreign_body_is_no_answer(self) -> None:
        for body in (None, [], {'hello': 1}):
            with self.subTest(body):
                api = Api({'GET /version': Answer(200, 'OK', body, {})})
                self.assertTrue(self.raises(Unavailable, client(api).version).sent)

    def test_a_read_moves_on_to_the_next_endpoint_and_stays_there(self) -> None:
        for failure in (Unavailable('silent', sent=False), Unavailable('silent'), error(595), error(596)):
            with self.subTest(failure):
                atlas, titan = Api({'GET /version': failure}), Api({'GET /version': data({'release': '9.1'})})
                subject = client(atlas, titan)
                self.assertEqual(9, subject.version().major)
                subject.version()
                self.assertEqual((1, 2), (len(atlas.calls), len(titan.calls)))

    def test_a_write_moves_on_only_if_it_certainly_had_no_effect(self) -> None:
        path = 'POST /nodes/titan/status'
        for failure in (Unavailable('refused', sent=False), error(595, 'No route to host')):
            with self.subTest(failure):
                atlas, titan = Api({path: failure}), Api({path: data(None)})
                client(atlas, titan).shutdown_host()
                self.assertEqual((1, 1), (len(atlas.calls), len(titan.calls)))
        for failure in (Unavailable('lost'), error(596), error(597), error(599), error(502), error(504)):
            with self.subTest(failure):
                atlas, titan = Api({path: failure}), Api({path: data(None)})
                self.assertTrue(self.raises(Unavailable, client(atlas, titan).shutdown_host).sent)
                self.assertEqual((1, 0), (len(atlas.calls), len(titan.calls)))

    def test_595_everywhere_is_an_unreachable_peer_and_not_sent(self) -> None:
        api = Api({'POST /nodes/titan/status': error(595, 'Connection refused')})
        caught = self.raises(PeerUnreachable, client(api).shutdown_host)
        self.assertFalse(caught.sent)
        self.assertIn('atlas', str(caught))

    def test_a_refusal_is_not_asked_again_elsewhere(self) -> None:
        atlas = Api({'POST /nodes/titan/status': error(500)})
        titan = Api({'POST /nodes/titan/status': data(None)})
        self.raises(Rejected, client(atlas, titan).shutdown_host)
        self.assertEqual([], titan.calls)

    def test_a_write_that_may_have_arrived_at_the_second_endpoint_is_open(self) -> None:
        path = 'POST /nodes/titan/vzdump'
        atlas, titan = Api({path: error(595, 'Connection refused')}), Api({path: Unavailable('lost')})
        caught = self.raises(Unavailable, lambda: client(atlas, titan).vzdump(4001, 'backup1'))
        self.assertTrue(caught.sent)
        self.assertNotIsInstance(caught, PeerUnreachable)

    def test_a_write_waits_for_the_verdict_of_the_member_that_forwards(self) -> None:
        api = Api({'POST /nodes/titan/status': data(None)})
        subject = client(api)
        subject.shutdown_host()
        self.raises(HostnapError, lambda: subject.stop_task(START_TASK))
        self.raises(HostnapError, subject.version)
        post, delete, read = (call[3] for call in api.calls)
        self.assertGreater(post, 30.0)
        self.assertGreater(delete, 30.0)
        self.assertLessEqual(read, 10.0)


class LosesTheHost(Api):
    """An endpoint whose calls take time: once ``after`` calls were answered, none is any more."""

    def __init__(self, answers: dict[str, Any], clock: FakeClock, *, after: int, silence_s: float,
                 answer_s: float = 0.0) -> None:
        super().__init__(answers)
        self.clock, self.after, self.silence_s, self.answer_s = clock, after, silence_s, answer_s

    def request(self, method, path, params=None, *, headers=None, timeout_s=10.0):
        answer = super().request(method, path, params, headers=headers, timeout_s=timeout_s)
        lost = len(self.calls) > self.after
        self.clock.passed += min(timeout_s, self.silence_s if lost else self.answer_s)
        if lost:
            raise Unavailable('silent', sent=True, code='timeout')
        return answer


class LookLimit(Case):
    GUESTS = 40

    def look(self, **options: Any) -> tuple[Any, FakeClock]:
        clock = FakeClock()
        vmids = range(4001, 4001 + self.GUESTS)
        answers = standalone() | {
            'GET /nodes/titan/qemu': data([{'vmid': vmid} for vmid in vmids]),
            'GET /nodes/titan/lxc': data([]),
            **{f'GET /nodes/titan/qemu/{vmid}/status/current': data({'status': 'running'}) for vmid in vmids}}
        atlas = LosesTheHost(answers, clock, **options)
        titan = LosesTheHost({}, clock, after=0, silence_s=4.0)
        subject = PveClient('titan', [Endpoint('atlas', atlas), Endpoint('titan', titan)], TOKEN, clock)
        view = subject.view(configs=True)
        self.assertGreater(min(call[3] for call in atlas.calls + titan.calls), 0.0)
        return view, clock

    def test_a_host_lost_in_the_middle_of_a_look_does_not_hold_the_engine(self) -> None:
        for after in range(12):
            with self.subTest(after):
                view, clock = self.look(after=after, silence_s=10.0)
                self.assertLessEqual(clock.passed, LOOK_S + 1e-6)
                self.assertTrue(view.errors)
                self.assertLess(len(view.errors), 10, 'the same news for each guest')

    def test_guests_that_were_not_asked_are_unknown_and_stay_in_the_list(self) -> None:
        view, _ = self.look(after=7, silence_s=10.0)
        self.assertEqual({'running': 1, 'unknown': self.GUESTS - 1},
                         {status: sum(guest.status == status for guest in view.guests)
                          for status in ('running', 'unknown')})
        self.assertIsNone(view.tasks)

    def test_a_host_that_answers_slowly_is_bounded_too(self) -> None:
        view, clock = self.look(after=9999, silence_s=0, answer_s=3.0)
        self.assertLessEqual(clock.passed, LOOK_S + 1e-6)
        self.assertIn('unknown', [guest.status for guest in view.guests])

    def test_the_limit_ends_with_the_look(self) -> None:
        clock = FakeClock()
        api = Api(standalone())
        subject = PveClient('titan', [Endpoint('atlas', api)], TOKEN, clock)
        subject.view()
        clock.passed += 10 * LOOK_S
        self.assertEqual('running', subject.guest(4001, 'qemu').status)
        self.assertEqual((), subject.view().errors)

    def test_a_look_and_what_is_read_after_it_can_share_one_limit(self) -> None:
        clock = FakeClock()
        answers = standalone() | {'GET /nodes/titan/qemu/4001/config': data({'name': 'media'})}
        api = LosesTheHost(answers, clock, after=9999, silence_s=0, answer_s=1.0)
        whole = PveClient('titan', [Endpoint('atlas', api)], TOKEN, clock)
        subject = whole.limited()
        subject.view()
        clock.passed = LOOK_S - 1.0
        subject.read('read it', '/nodes/titan/qemu/4001/config')
        asked = len(api.calls)
        with self.assertRaises(Unavailable):
            subject.read('read it', '/nodes/titan/qemu/4001/config')
        self.assertTrue(subject.view().errors)
        self.assertEqual((len(api.calls), clock.passed), (asked, LOOK_S))
        whole.read('read it', '/nodes/titan/qemu/4001/config')       # which has no such limit

    def test_the_endpoint_that_answered_a_look_is_asked_first_afterwards(self) -> None:
        atlas, titan = Api({'GET /cluster/status': Unavailable('silent')}), Api(standalone())
        subject = client(atlas, titan)
        subject.view()
        subject.guest(4001, 'qemu')
        self.assertEqual(1, len(atlas.calls))


class View(Case):
    def test_a_standalone_host(self) -> None:
        view = client(Api(standalone())).view()
        self.assertEqual((), view.errors)
        self.assertEqual((Power.ON, True, NOW - 3600), (view.power, view.api, view.booted_at))
        self.assertEqual((None, True, True, ()),
                         (view.quorate, view.joined, view.keeps_quorum, view.ha_guests))
        media, dns = view.guests
        self.assertEqual((4001, 'qemu', 'running', 123, 456, 3000, 'backup', True, ('gpu', 'keep-awake')),
                         (media.vmid, media.type, media.status, media.netin, media.netout, media.uptime_s,
                          media.lock, media.agent, media.tags))
        self.assertEqual((4101, 'lxc', 'stopped', None, None), (dns.vmid, dns.type, dns.status, dns.lock,
                                                                 dns.netout))
        self.assertIsNone(media.onboot)

    def test_configs_add_the_autostart(self) -> None:
        api = Api(standalone() | {
            'GET /nodes/titan/qemu/4001/config': data({'onboot': 1, 'startup': 'order=2,up=30',
                                                       'hostpci0': 'mapping=gpu0,pcie=1', 'memory': '4096'}),
            'GET /nodes/titan/lxc/4101/config': data({'hostname': 'dns', 'startup': 'up=30'})})
        subject = client(api)
        self.assertEqual([True, False], [guest.onboot for guest in subject.view(configs=True).guests])
        config = subject.guest_config(4001, 'qemu')
        self.assertEqual((2, ('mapping=gpu0,pcie=1',)), (config.start_order, config.devices))
        self.assertIsNone(subject.guest_config(4101, 'lxc').start_order)
        self.assertEqual({'current': 1}, api.calls[-1][1])

    def test_no_decision_uses_the_lists_of_the_whole_cluster(self) -> None:
        api = Api(clustered())
        client(api).view()
        for stale in ('GET /cluster/resources', 'GET /cluster/tasks', 'GET /nodes'):
            self.assertNotIn(stale, api.asked())

    def test_an_unreachable_host_is_unknown_and_never_off(self) -> None:
        api = Api(clustered(titan=0) | {'GET /nodes/titan/status': error(595, 'No route to host')})
        view = client(api).view()
        self.assertEqual((Power.UNKNOWN, False, None, None, None, False),
                         (view.power, view.api, view.booted_at, view.guests, view.tasks, view.quorate))
        self.assertTrue(view.errors)
        self.assertLessEqual(api.calls[-1][3], 5.0)

    def test_when_nobody_answers_nothing_is_asked_twice(self) -> None:
        silent = Unavailable('refused', sent=False)
        atlas, titan = Api({'GET /cluster/status': silent}), Api({'GET /cluster/status': silent})
        view = client(atlas, titan).view()
        self.assertEqual((Power.UNKNOWN, False), (view.power, view.api))
        self.assertEqual((1, 1), (len(atlas.calls), len(titan.calls)))

    def test_up_but_not_joined(self) -> None:
        for answers in (clustered(titan=0), clustered(quorate=0)):
            view = client(Api(answers)).view()
            self.assertEqual((True, False, False), (view.api, view.quorate, view.joined))

    def test_a_dead_daemon_on_the_member_does_not_hide_the_host(self) -> None:
        view = client(Api(clustered() | {'GET /cluster/status': error(595)})).view()
        self.assertEqual((True, None, None, None), (view.api, view.quorate, view.joined, view.keeps_quorum))
        self.assertIsNotNone(view.guests)

    def test_a_failed_list_is_none_and_not_empty(self) -> None:
        for path, field in (('qemu', 'guests'), ('lxc', 'guests'), ('tasks', 'tasks')):
            for answer in (error(500), data(None), data([None]), data({'x': 1})):
                with self.subTest(path=path, answer=answer):
                    view = client(Api(standalone() | {f'GET /nodes/titan/{path}': answer})).view()
                    self.assertIsNone(getattr(view, field))
                    self.assertTrue(view.api and view.errors)

    def test_a_guest_that_does_not_answer_is_neither_running_nor_stopped(self) -> None:
        api = Api(standalone() | {'GET /nodes/titan/qemu/4001/status/current': error(500, 'got timeout')})
        view = client(api).view()
        self.assertEqual(['unknown', 'stopped'], [guest.status for guest in view.guests])
        self.assertIn('4001', view.errors[0])

    def test_a_refused_token_is_named(self) -> None:
        """The number and the words of Proxmox alone tell nobody what to do."""
        refused = error(401, 'Authentication failed!')
        view = client(Api({'GET /cluster/status': refused, 'GET /nodes/titan/status': refused})).view()
        self.assertEqual((view.api, len(view.errors)), (False, 2))
        for told in view.errors:
            self.assertIn('answered 401 Authentication failed. ', told)
            self.assertIn('The API token is wrong, expired or deleted.', told)

    def test_guests_hidden_from_the_token_are_not_an_empty_host(self) -> None:
        audit = {'/access': {'Sys.Audit': 1}}
        trees = [{'/': {'Sys.Audit': 1}} | audit, {'/': {'VM.Audit': 1}, '/vms': {'VM.Audit': 0}} | audit,
                 {'/': {'VM.Audit': 1}, '/vms': {'VM.Audit': 1}, '/vms/4001': {'VM.PowerMgmt': 1}} | audit]
        for tree in trees:
            with self.subTest(tree):
                api = Api(standalone() | {
                    'GET /access/permissions': data(tree),
                    'GET /nodes/titan/qemu': data([]), 'GET /nodes/titan/lxc': data([])})
                view = client(api).view()
                self.assertIsNone(view.guests)
                self.assertIn('VM.Audit', view.errors[0])

    def test_a_guest_where_the_token_holds_nothing_is_found_in_the_entries_of_rights(self) -> None:
        """Proxmox leaves such a place out of the tree. A role without rights on one guest, or on
        a pool, hides guests that way."""
        seen = {'/': {'Sys.Audit': 1, 'VM.Audit': 1}, '/vms': {'VM.Audit': 1}, '/access': {'Sys.Audit': 1}}
        for place in ('/vms/4002', '/pool/lab'):
            with self.subTest(place):
                entries = [{'path': '/vms', 'type': 'token', 'ugid': 'hostnap@pve!controller',
                            'roleid': 'HostnapGuest', 'propagate': 1},
                           {'path': place, 'type': 'user', 'ugid': 'hostnap@pve', 'roleid': 'NoAccess',
                            'propagate': 1}]
                api = Api(standalone() | {'GET /access/permissions': data(seen),
                                          'GET /access/acl': data(entries)})
                view = client(api).view()
                self.assertIsNone(view.guests)
                self.assertIn(f'VM.Audit is missing on {place}.', view.errors[0])
        other = [{'path': '/vms/4002', 'type': 'user', 'ugid': 'ann@pve', 'roleid': 'PVEVMUser',
                  'propagate': 1}]
        shown = seen | {'/vms/4002': {'VM.Audit': 1}}       # the token inherits there, so the place is shown
        api = Api(standalone() | {'GET /access/permissions': data(shown), 'GET /access/acl': data(other)})
        self.assertIsNotNone(client(api).view().guests)

    def test_a_token_that_may_not_read_the_entries_cannot_tell(self) -> None:
        tree = {'/': {'Sys.Audit': 1, 'VM.Audit': 1}, '/vms': {'VM.Audit': 1}}
        api = Api(standalone() | {'GET /access/permissions': data(tree)})
        view = client(api).view()
        self.assertIsNone(view.guests)
        self.assertIn('Sys.Audit is missing on /access.', view.errors[0])
        self.assertEqual(api.asked('GET /access/acl'), [], 'Proxmox would send a shorter list and no error')

    def test_counters_that_are_missing_or_absurd_are_unknown(self) -> None:
        for value in (None, -1, 'x', True, float('inf'), []):
            with self.subTest(value):
                api = Api(standalone() | {'GET /nodes/titan/qemu/4001/status/current': data(
                    {'status': 'running', 'netin': value})})
                self.assertIsNone(client(api).guest(4001, 'qemu').netin)

    def test_no_uptime_is_no_boot_time(self) -> None:
        for status in ({}, {'uptime': 0}, {'uptime': None}):
            view = client(Api(standalone() | {'GET /nodes/titan/status': data(status)})).view()
            self.assertEqual((Power.UNKNOWN, None), (view.power, view.booted_at))

    def test_the_memory_the_node_can_give_comes_with_the_view(self) -> None:
        status = {'uptime': UPTIME, 'memory': {'total': 137438953472, 'used': 17179869184,
                                               'free': 120259084288, 'available': 118000000000}}
        view = client(Api(standalone() | {'GET /nodes/titan/status': data(status)})).view()
        self.assertEqual((118000000000, NOW - UPTIME), (view.memory_available, view.booted_at))

    def test_a_memory_figure_that_cannot_be_read_is_none(self) -> None:
        for memory in (None, 'a lot', {'free': 5}, {'available': 'x'}, {'available': True}):
            with self.subTest(memory):
                status = {'uptime': UPTIME}
                if memory is not None:
                    status['memory'] = memory
                view = client(Api(standalone() | {'GET /nodes/titan/status': data(status)})).view()
                self.assertIsNone(view.memory_available)
                self.assertEqual(NOW - UPTIME, view.booted_at)

    def test_the_backup_of_a_stopped_vm_does_not_look_like_use(self) -> None:
        api = Api(standalone() | {'GET /nodes/titan/qemu/4001/status/current': data(
            {'status': 'running', 'qmpstatus': 'prelaunch', 'lock': 'backup'})})
        guest = client(api).guest(4001, 'qemu')
        self.assertEqual((False, 'prelaunch'), (guest.running, guest.status))

    def test_a_guest_whose_processor_is_stopped_is_marked_paused(self) -> None:
        current = 'GET /nodes/titan/qemu/4001/status/current'
        paused = client(Api(standalone() | {current: data(
            {'status': 'running', 'qmpstatus': 'paused'})})).guest(4001, 'qemu')
        self.assertTrue(paused.paused)
        running = client(Api(standalone() | {current: data(
            {'status': 'running', 'qmpstatus': 'running'})})).guest(4001, 'qemu')
        self.assertFalse(running.paused)
        stopped = client(Api(standalone() | {current: data({'status': 'stopped'})})).guest(4001, 'qemu')
        self.assertFalse(stopped.paused)

    def test_only_active_ha_guests_of_this_host_are_named(self) -> None:
        api = Api(standalone() | {'GET /cluster/ha/resources': data([
            {'sid': 'vm:4001', 'state': 'started'}, {'sid': 'ct:4101', 'state': 'ignored'},
            {'sid': 'vm:4555', 'state': 'started'}])})
        self.assertEqual((4001,), client(api).view().ha_guests)

    def test_an_unknown_node_name_is_explained(self) -> None:
        self.assertIn('hermes', str(self.raises(BadConfig, client(Api(standalone()), node='hermes').cluster)))


class Quorum(Case):
    def keeps(self, **options: Any) -> bool | None:
        return client(Api(clustered(**options))).would_keep_quorum_without_host()

    def test_votes_are_counted_without_the_host(self) -> None:
        ffsplit = {'Algorithm': 'Fifty-Fifty split', 'State': 'Connected'}
        lms = {'Algorithm': 'LMS', 'State': 'Connected'}
        for expected, options in (
                (True, {}),                                                  # 2 of 3
                (False, {'others': {'atlas': 1}}),                           # 1 of 2
                (False, {'others': {'atlas': 1, 'hermes': 0}}),              # 1 of 3
                (True, {'others': {'atlas': 1}, 'qdevice': ffsplit}),        # 2 of 3
                (False, {'others': {'atlas': 1}, 'qdevice': {**ffsplit, 'State': 'Connect failed'}}),
                (True, {'others': {'atlas': 1, 'hermes': 0}, 'qdevice': lms}),   # 3 of 5
                (False, {'others': {'atlas': 1, 'hermes': 1}, 'qdevice': {**lms, 'State': 'Connecting'}}),
                (None, {'qdevice': {'Algorithm': 'new', 'State': 'Connected'}})):
            with self.subTest(options):
                self.assertIs(expected, self.keeps(**options))

    def test_weights_are_respected(self) -> None:
        api = Api(clustered(others={'atlas': 1}) | {'GET /cluster/config/nodes': data([
            {'node': 'titan', 'quorum_votes': '1'}, {'node': 'atlas', 'quorum_votes': '2'}])})
        self.assertIs(True, client(api).would_keep_quorum_without_host())

    def test_a_host_alone_takes_quorum_from_nobody(self) -> None:
        self.assertIs(True, client(Api(standalone())).would_keep_quorum_without_host())

    def test_a_look_hands_back_the_endpoint_that_answered(self) -> None:
        """The host is the first endpoint and is off. One look waits for it once; the next look
        begins with the member that answered."""
        clock = FakeClock()
        titan = LosesTheHost({}, clock, after=0, silence_s=4.0)
        atlas = Api(clustered(titan=0))
        subject = PveClient('titan', [Endpoint('titan', titan), Endpoint('atlas', atlas)], TOKEN, clock)
        for _ in range(3):
            look = subject.limited()
            self.assertTrue(look.cluster().quorate)
            subject.keep(look)
        self.assertEqual((len(titan.calls), len(atlas.calls)), (1, 3))
        self.assertEqual(clock.passed, 4.0)

    def test_regain_quorum_with_host(self) -> None:
        """The mirror of ``would_keep_quorum_without_host``, for a host that is asleep: would its
        vote give the short cluster a majority once it is back online?"""
        def regains(**options: Any) -> bool | None:
            return client(Api(clustered(quorate=0, titan=0, **options))).would_regain_quorum_with_host()
        ffsplit = {'Algorithm': 'Fifty-Fifty split', 'State': 'Connected'}
        for expected, options in (
                (True, {'others': {'atlas': 1, 'hermes': 0}}),                    # 1 + the host: 2 of 3
                (False, {'others': {'atlas': 0, 'hermes': 0}}),                   # the host alone: 1 of 3
                (True, {'others': {'atlas': 0}, 'qdevice': ffsplit}),             # device + the host: 2 of 3
                (False, {'others': {'atlas': 0},
                         'qdevice': {**ffsplit, 'State': 'Connect failed'}}),     # device down: 1 of 3
                (None, {'qdevice': {'Algorithm': 'new', 'State': 'Connected'}})):
            with self.subTest(options):
                self.assertIs(expected, regains(**options))
        # A host that is not among the votes, or votes that cannot be read, authorizes nothing.
        not_a_member = clustered(quorate=0, titan=0, others={'atlas': 1}) | {
            'GET /cluster/config/nodes': data([{'node': 'atlas', 'quorum_votes': '1'}])}
        self.assertIsNone(client(Api(not_a_member)).would_regain_quorum_with_host())
        unreadable = clustered(quorate=0, titan=0, others={'atlas': 1}) | {
            'GET /cluster/config/nodes': data([{'node': 'titan', 'quorum_votes': 'x'}])}
        self.assertIsNone(client(Api(unreadable)).would_regain_quorum_with_host())
        for answers in ({'GET /cluster/config/nodes': error(500)},
                        {'GET /cluster/config/qdevice': error(500)}):
            with self.subTest(answers):
                self.raises(Rejected, lambda answers=answers: client(
                    Api(clustered(quorate=0, titan=0) | answers)).would_regain_quorum_with_host())
        self.assertIsNone(client(Api(standalone())).would_regain_quorum_with_host())

    def test_unreadable_votes_are_unknown_in_the_view(self) -> None:
        for change in ({'GET /cluster/config/nodes': error(500)},
                       {'GET /cluster/config/qdevice': error(500)},
                       {'GET /cluster/config/nodes': data([{'node': 'titan', 'quorum_votes': 'x'}])},
                       {'GET /cluster/config/nodes': data([{'node': 'atlas'}])}):
            with self.subTest(change):
                view = client(Api(clustered() | change)).view()
                self.assertIsNone(view.keeps_quorum)
                self.assertEqual(1, len(view.errors))


class Guests(Case):
    def test_start_and_shutdown_return_the_task(self) -> None:
        stop_task = UPID.format('qmshutdown', 4001, MINE)
        api = Api({'POST /nodes/titan/qemu/4001/status/start': data(START_TASK),
                   'POST /nodes/titan/qemu/4001/status/shutdown': data(stop_task)})
        self.assertEqual(START_TASK, client(api).start_guest(4001, 'qemu'))
        self.assertEqual(stop_task, client(api).shutdown_guest(4001, 'qemu', 180.0))

    def test_a_shutdown_is_never_forced(self) -> None:
        api = Api({'POST /nodes/titan/lxc/4101/status/shutdown': data(UPID.format('vzshutdown', 4101, MINE))})
        client(api).shutdown_guest(4101, 'lxc', 90.5)
        self.assertEqual([({'timeout': 91, 'forceStop': 0})], [call[1] for call in api.calls])

    def test_already_there_counts_only_if_the_guest_says_so(self) -> None:
        for action, status in (('start', 'running'), ('shutdown', 'stopped')):
            for seen in ('running', 'stopped', None):
                with self.subTest(action=action, seen=seen):
                    current = error(500) if seen is None else data({'status': seen})
                    api = Api({f'POST /nodes/titan/lxc/4101/status/{action}': error(500, 'CT 4101 ...'),
                               'GET /nodes/titan/lxc/4101/status/current': current})
                    subject = client(api)
                    act = partial(subject.start_guest, 4101, 'lxc') if action == 'start' else \
                        partial(subject.shutdown_guest, 4101, 'lxc', 60)
                    if seen == status:
                        self.assertIsNone(act())
                    else:
                        self.raises(Rejected, act)

    def test_a_refusal_for_lack_of_rights_is_never_taken_for_success(self) -> None:
        api = Api({'POST /nodes/titan/lxc/4101/status/start': error(403),
                   'GET /nodes/titan/lxc/4101/status/current': data({'status': 'running'})})
        self.raises(Rejected, lambda: client(api).start_guest(4101, 'lxc'))

    def test_an_answer_without_a_task_leaves_the_outcome_open(self) -> None:
        api = Api({'POST /nodes/titan/qemu/4001/status/start': data('something else')})
        self.assertTrue(self.raises(Unavailable, lambda: client(api).start_guest(4001, 'qemu')).sent)

    def test_the_host_is_asked_to_shut_down(self) -> None:
        api = Api({'POST /nodes/titan/status': data(None)})
        client(api).shutdown_host()
        self.assertEqual([('POST /nodes/titan/status', {'command': 'shutdown'})],
                         [call[:2] for call in api.calls])


class Tasks(Case):
    def test_running_tasks_include_consoles_and_leave_out_ended_ones(self) -> None:
        console = UPID.format('vncproxy', 4001, 'owner@pam')
        ended = UPID.format('qmstop', 4001, 'owner@pam')
        api = Api(standalone() | {'GET /nodes/titan/tasks': data([
            {'upid': console, 'status': 'RUNNING', 'saved': '0'}, {'upid': BACKUP_TASK},
            {'upid': ended, 'status': 'OK', 'endtime': STARTED + 9}])})
        view = client(api).view()
        self.assertEqual([('vncproxy', '4001', 'owner@pam'), ('vzdump', '4001', MINE)],
                         [(task['type'], task['id'], task['user']) for task in view.tasks])
        self.assertEqual(STARTED, view.tasks[0]['starttime'])
        asked = next(call[1] for call in api.calls if call[0].endswith('/tasks'))
        self.assertEqual('active', asked['source'])

    def test_a_task_that_cannot_be_read_spoils_the_list(self) -> None:
        rows = [{'upid': 'rubbish', 'status': 'RUNNING'}]
        api = Api(standalone() | {'GET /nodes/titan/tasks': data(rows)})
        self.assertIsNone(client(api).view().tasks)

    def test_results(self) -> None:
        escaped = START_TASK.replace(':', '%3A').replace('@', '%40').replace('!', '%21')
        path = f'GET /nodes/titan/tasks/{escaped}'
        for text, ok, warnings, lost in (
                ('OK', True, False, False),
                ('WARNINGS: 2', True, True, False),
                ('job errors', False, False, False),
                ('unexpected status', False, False, True),
                ('unable to read tail (got 0 bytes)', False, False, True),
                (None, False, False, True)):
            with self.subTest(text):
                api = Api({path + '/status': data({'status': 'stopped', 'exitstatus': text})})
                task = client(api).task(START_TASK)
                self.assertEqual((ok, warnings, lost, False),
                                 (task.ok, task.warnings, task.lost, task.running))
        running = client(Api({path + '/status': data({'status': 'running'})})).task(START_TASK)
        self.assertEqual((True, False, False), (running.running, running.ok, running.lost))

    def test_an_unknown_task_is_none_and_an_unreadable_one_is_an_error(self) -> None:
        class Always(Api):
            def __init__(self, answer: Answer) -> None:
                super().__init__()
                self.answer = answer

            def request(self, *_, **__):
                return self.answer

        self.assertIsNone(client(Always(error(400))).task(START_TASK))
        self.raises(Rejected, lambda: client(Always(error(500))).task(START_TASK))
        self.raises(Unavailable, lambda: client(Always(data({}))).task(START_TASK))
        for upid in ('UPID:../../x', '', 'text ' + START_TASK):
            self.raises(Unavailable, lambda upid=upid: client(Always(data({}))).task(upid))

    def find(self, *rows: dict[str, Any], since: float = STARTED - 5.0, ignore: tuple[str, ...] = ()) -> Any:
        api = Api(standalone() | {'GET /nodes/titan/tasks': data(list(rows))})
        found = client(api).find_task('vzdump', 4001, since, ignore=ignore)
        # Proxmox shows only finished tasks and only 50 by default, and would compare a 'since' with
        # the clock of the host. What it hides here would pass for "never started".
        asked = next(call[1] for call in api.calls if call[0].endswith('/tasks'))
        self.assertEqual({'source': 'all', 'vmid': 4001, 'typefilter': 'vzdump', 'limit': 500}, asked)
        return found

    def test_a_lost_request_is_found_again(self) -> None:
        self.assertTrue(self.find({'upid': BACKUP_TASK, 'status': 'RUNNING'}).running)
        self.assertTrue(self.find({'upid': BACKUP_TASK, 'status': 'OK', 'endtime': STARTED + 60}).ok)
        both = self.find({'upid': BACKUP_TASK, 'status': 'RUNNING'},
                         {'upid': BACKUP_TASK, 'status': 'OK', 'endtime': STARTED + 60})
        self.assertFalse(both.running)

    def test_foreign_and_earlier_tasks_are_not_adopted(self) -> None:
        for upid in (UPID.format('vzdump', 4001, 'root@pam'), UPID.format('vzdump', 4001, 'hostnap@pve'),
                     UPID.format('vzdump', '', MINE), UPID.format('qmstart', 4001, MINE),
                     UPID.format('vzdump', 40011, MINE)):
            with self.subTest(upid):
                self.assertIsNone(self.find({'upid': upid, 'status': 'RUNNING'}))
        ended = {'upid': BACKUP_TASK, 'status': 'OK', 'endtime': STARTED + 60}
        self.assertIsNone(self.find(ended, since=STARTED + 200.0))
        self.assertIsNotNone(self.find(ended, since=STARTED + 30.0), 'clocks may differ a little')
        for row in (ended, {'upid': BACKUP_TASK, 'status': 'RUNNING'}):
            self.assertIsNone(self.find(row, ignore=(BACKUP_TASK,)))

    def test_our_task_is_found_although_the_clock_of_the_host_is_wrong(self) -> None:
        for behind_s in (90, 3600, 8 * 3600):
            slow = BACKUP_TASK.replace('6B2C3D40', f'{STARTED - behind_s:08X}')
            for row in ({'upid': slow, 'status': 'RUNNING'},
                        {'upid': slow, 'status': 'OK', 'endtime': STARTED - behind_s + 9}):
                with self.subTest(behind_s=behind_s, status=row['status']):
                    self.assertEqual(slow, self.find(row).upid)

    def test_a_task_that_runs_is_ours_whatever_the_clocks_say(self) -> None:
        lost = BACKUP_TASK.replace('6B2C3D40', '00000E10')     # an empty clock battery: 1970
        self.assertEqual(lost, self.find({'upid': lost, 'status': 'RUNNING'}).upid)

    def test_the_backup_of_yesterday_at_the_same_uptime_is_not_ours(self) -> None:
        yesterday = BACKUP_TASK.replace('6B2C3D40', f'{STARTED - 86400:08X}')
        self.assertIsNone(self.find({'upid': yesterday, 'status': 'OK', 'endtime': STARTED - 86000}))

    def test_a_task_of_an_earlier_boot_today_is_not_ours(self) -> None:
        # Three hours ago, 5000 s after that boot; the present boot is only 3600 s old.
        earlier = UPID.replace('00052080:6B2C3D40', f'{500_000:08X}:{STARTED - 10800:08X}').format(
            'vzdump', 4001, MINE)
        row = {'upid': earlier, 'status': 'OK', 'endtime': STARTED - 10000}
        self.assertIsNone(self.find(row))
        # At the same uptime as ours it cannot be told apart, except by its id.
        alike = {**row, 'upid': earlier.replace(f'{500_000:08X}', '00052080')}
        self.assertIsNone(self.find(alike, ignore=(alike['upid'],)))

    def test_the_first_of_several_is_the_answer_to_the_request(self) -> None:
        later = BACKUP_TASK.replace('6B2C3D40', f'{STARTED + 20:08X}')
        rows = [{'upid': later, 'status': 'RUNNING'}, {'upid': BACKUP_TASK, 'status': 'RUNNING'}]
        self.assertEqual(BACKUP_TASK, self.find(*rows).upid)

    def test_not_being_able_to_look_is_not_the_same_as_nothing_found(self) -> None:
        for path in ('GET /nodes/titan/tasks', 'GET /nodes/titan/status'):
            api = Api(standalone() | {path: error(596)})
            self.raises(Unavailable, lambda api=api: client(api).find_task('vzdump', 4001, NOW))

    def test_stop(self) -> None:
        class Stop(Api):
            def request(self, method, path, params=None, **_):
                self.calls.append((method, dict(params or {}), {}, 0))
                return data(None)

        api = Stop()
        client(api).stop_task(START_TASK)
        self.assertEqual('DELETE', api.calls[-1][0])


class Backups(Case):
    def test_a_backup_is_one_task_for_one_guest(self) -> None:
        api = Api({'POST /nodes/titan/vzdump': data(BACKUP_TASK)})
        self.assertEqual(BACKUP_TASK, client(api).vzdump(4001, 'backup1'))
        self.assertEqual({'vmid': '4001', 'storage': 'backup1', 'mode': 'snapshot', 'compress': 'zstd',
                          'lockwait': 5}, api.calls[0][1])

    def test_ok_instead_of_a_task_means_nothing_was_backed_up(self) -> None:
        api = Api({'POST /nodes/titan/vzdump': data('OK')})
        self.assertEqual('nothing_done',
                         self.raises(Rejected, lambda: client(api).vzdump(4001, 'backup1')).code)

    def test_volumes(self) -> None:
        api = Api({'GET /nodes/titan/storage/backup1/content': data([
            {'volid': 'backup1:backup/a.zst', 'vmid': '4001', 'size': '1024', 'ctime': STARTED},
            {'volid': 'backup1:backup/b.zst', 'vmid': 4101, 'size': 5},
            {'volid': 'backup1:backup/odd'}])})
        volume, = client(api).volumes('backup1', 4001)
        self.assertEqual((1024, float(STARTED)), (volume.size, volume.created))
        self.assertEqual(3, len(client(api).volumes('backup1')))
        self.raises(BadConfig, lambda: client(api).volumes('../../x'))


class Rights(Case):
    PVE8 = ('VM.Monitor',)
    PVE9 = ('VM.GuestAgent.Audit', 'VM.GuestAgent.Unrestricted')

    def api(self, extra: tuple[str, ...], **changes: Any) -> Api:
        everything = {'Sys.Audit': 1, 'VM.Audit': 1, 'Datastore.Audit': 1}
        guests = {name: 1 for name in ('VM.Audit', 'VM.PowerMgmt', *extra)}
        tree = {'/': everything, '/access': everything, '/vms': guests} | changes.get('tree', {})
        entries = [{'path': path} for path in changes.get('entries', ['/', '/vms'])]
        dumped = changes.get('dumped', guests | {'VM.Backup': 1})
        node = changes.get('node', {'Sys.Audit': 1, 'Sys.PowerMgmt': 1})
        store = changes.get('store', {'Datastore.AllocateSpace': 1})

        class Tree(Api):
            def request(self, method, path, params=None, **_):
                if path.endswith('/access/acl'):
                    return data(entries)
                asked = (params or {}).get('path')
                return data({'/nodes/titan': {asked: node}, '/storage/backup1': {asked: store},
                             '/vms/4001': {asked: dumped}, None: tree}[asked])
        return Tree()

    def missing(self, extra: tuple[str, ...], **changes: Any) -> list[tuple[str, str]]:
        found = client(self.api(extra, **changes)).missing_privileges(
            backed_up=[4001], storages=['backup1'])
        return [(item.privilege, item.path) for item in found]

    def test_a_complete_token_lacks_nothing_on_both_versions(self) -> None:
        for extra in (self.PVE8, self.PVE9):
            self.assertEqual([], self.missing(extra))

    def test_each_missing_right_is_named_with_its_place(self) -> None:
        for extra in (self.PVE8, self.PVE9):
            with self.subTest(extra):
                self.assertEqual(
                    [('Sys.Audit', '/'), ('Sys.Audit', '/nodes/titan'), ('Sys.PowerMgmt', '/nodes/titan'),
                     ('VM.Audit', '/vms'), ('VM.PowerMgmt', '/vms'), ('VM.Backup', '/vms/4001'),
                     ('Datastore.AllocateSpace', '/storage/backup1')],
                    self.missing(extra, tree={'/': {}, '/vms': dict.fromkeys(extra, 1)}, node={}, store={},
                                 dumped={}))

    def test_a_right_that_is_not_inherited_is_not_enough(self) -> None:
        self.assertEqual([('Sys.Audit', '/')], self.missing((), tree={'/': {'Sys.Audit': 0}}))
        self.assertEqual([('VM.Audit', '/vms')], self.missing((), tree={
            '/vms': {'VM.Audit': 0, 'VM.PowerMgmt': 1}}))

    def test_an_entry_for_one_guest_that_hides_it_is_found(self) -> None:
        self.assertEqual([('VM.Audit', '/vms/4001')],
                         self.missing((), tree={'/vms/4001': {'VM.PowerMgmt': 1, 'VM.Backup': 1}}))

    def test_a_guest_where_nothing_is_held_lacks_both_rights(self) -> None:
        self.assertEqual([('VM.Audit', '/vms/4002'), ('VM.PowerMgmt', '/vms/4002')],
                         self.missing((), entries=['/', '/vms', '/vms/4002', '/storage/backup1']))

    def test_whoever_may_not_read_the_entries_is_told_which_right_shows_them(self) -> None:
        self.assertEqual([('Sys.Audit', '/access')], self.missing((), tree={'/access': {}}))

    def test_the_right_to_back_up_is_needed_only_for_the_guests_that_hostnap_backs_up(self) -> None:
        """With it, a thief can delete the backups of a guest. So nobody has to give it for all of them."""
        self.assertEqual([], self.missing(()))      # nothing of it on /vms, all of it on /vms/4001
        self.assertEqual([('VM.Backup', '/vms/4001')],
                         self.missing((), dumped={'VM.Audit': 1, 'VM.PowerMgmt': 1}))

    def test_watching_needs_no_power_rights(self) -> None:
        api = self.api((), tree={'/vms': {'VM.Audit': 1}}, node={'Sys.Audit': 1})
        self.assertEqual((), client(api).missing_privileges(sleep=False))
        self.assertIn('shut', str(client(api).missing_privileges()[0]))


if __name__ == '__main__':
    unittest.main()
