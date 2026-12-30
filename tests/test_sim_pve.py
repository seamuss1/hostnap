"""The simulated Proxmox API against the documented answers."""
import unittest
from urllib.parse import quote

from hostnap.model import Unavailable
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.pve import PREFIX, PveApi, PveTransport, Token
from hostnap.sim.systemd import Program
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, Guest


class Case(unittest.TestCase):
    def setUp(self):
        self.use(small_lab())

    def use(self, world, member='atlas', token=None, release='9.1'):
        self.world = world
        self.token = token or Token()
        self.api = PveApi(world, member, tokens=[self.token], release=release)
        self.transport = PveTransport(self.api)

    def ask(self, method, path, params=None, **options):
        options.setdefault('headers', {'Authorization': self.token.header})
        return self.transport.request(method, PREFIX + path, params, **options)

    def get(self, path, params=None):
        answer = self.ask('GET', path, params, timeout_s=35)
        self.assertEqual(answer.status, 200, answer)
        return answer.body['data']

    def host_off(self):
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        self.world.advance(60)
        self.assertFalse(self.world.chassis_on)


class Access(Case):
    def test_a_wrong_token_is_refused_late_with_an_empty_body(self):
        begun = self.world.now
        wrong = {'Authorization': 'PVEAPIToken=hostnap@pve!controller=no'}
        answer = self.ask('GET', '/version', headers=wrong)
        self.assertEqual((answer.status, answer.body), (401, None))
        self.assertEqual(self.world.now - begun, 3)
        self.assertEqual(self.ask('GET', '/version', headers={}).reason, 'No ticket')

    def test_a_missing_privilege_is_a_403_even_when_the_node_is_off(self):
        self.host_off()
        del self.token.acl['/']['Sys.Audit']
        self.token.acl['/nodes/titan'] = {'Sys.PowerMgmt': 1}
        answer = self.ask('GET', '/nodes/titan/status')
        self.assertEqual(answer.status, 403)
        self.assertEqual(answer.body, {'data': None, 'message':
                                       'Permission check failed (/nodes/titan, Sys.Audit)\n'})

    def test_a_deeper_path_replaces_what_it_would_inherit(self):
        self.token.acl['/vms/4001'] = {'VM.PowerMgmt': 1}
        self.assertEqual(self.ask('GET', '/nodes/titan/qemu/4001/status/current').status, 403)
        self.assertEqual(self.ask('GET', '/nodes/titan/qemu/4002/status/current').status, 200)

    def test_a_privilege_without_the_propagate_bit_ends_at_its_path(self):
        self.token.acl = {'/': {'Sys.Audit': 0}}
        self.assertEqual(self.get('/access/permissions', {'path': '/'}), {'/': {'Sys.Audit': 0}})
        self.assertEqual(self.ask('GET', '/cluster/status').status, 200)
        self.assertEqual(self.ask('GET', '/nodes/titan/status').status, 403)

    def test_the_tree_of_rights_leaves_out_where_nothing_is_held_and_the_entries_show_it(self):
        """As Proxmox does. Asked for one path, it answers also when nothing is held there."""
        self.token.acl['/vms/4001'] = {}
        tree = self.get('/access/permissions')
        self.assertEqual(tree['/vms'], self.token.acl['/vms'])
        self.assertEqual(tree['/access'], {'Sys.Audit': 1, 'VM.Audit': 1, 'Datastore.Audit': 1},
                         'inherited from "/"')
        self.assertNotIn('/vms/4001', tree)
        self.assertEqual(self.get('/access/permissions', {'path': '/vms/4001'}), {'/vms/4001': {}})
        entries = {row['path']: row['roleid'] for row in self.get('/access/acl')}
        self.assertEqual((entries['/vms/4001'], entries['/vms']), ('NoAccess', 'Hostnap'))
        self.token.acl['/access'] = {}
        self.assertEqual(self.get('/access/acl'), [], 'a shorter list and no error')

    def test_a_weak_token_gets_shorter_lists_and_no_error(self):
        self.world.person_works('vncproxy', '4001', 600)
        self.token.acl = {'/vms/4001': {'VM.Audit': 1}}
        self.assertEqual([row['vmid'] for row in self.get('/nodes/titan/qemu')], [4001])
        self.assertEqual([row['id'] for row in self.get('/cluster/resources')], ['qemu/4001'])
        self.assertEqual(self.get('/nodes/titan/tasks', {'source': 'active'}), [])
        self.assertNotIn('uptime', self.get('/nodes')[1])

    def test_bad_parameters_are_named(self):
        answer = self.ask('POST', '/nodes/titan/qemu/4001/status/shutdown', {'timeout': 'x', 'skiplock': 1})
        self.assertEqual(answer.status, 400)
        self.assertEqual(sorted(answer.body['errors']), ['skiplock', 'timeout'])
        self.assertEqual(self.ask('POST', '/nodes/titan/qemu/4001/status/shutdown',
                                  {'forceStop': False}).status, 400, 'booleans are sent as 0 and 1')
        self.assertTrue(self.world.guests[4001].running)

    def test_an_unknown_address_is_501_and_noted_as_a_gap(self):
        self.assertEqual(self.ask('GET', '/foo').status, 501)
        self.assertEqual(len(self.world.unsupported), 1)


class ClusterViews(Case):
    def test_cluster_status_has_the_documented_fields(self):
        rows = self.get('/cluster/status')
        self.assertEqual(rows[0], {'type': 'cluster', 'id': 'cluster', 'name': 'lab', 'nodes': 2,
                                   'version': 2, 'quorate': 1})
        self.assertEqual(rows[1], {'type': 'node', 'id': 'node/atlas', 'name': 'atlas', 'nodeid': 1,
                                   'ip': '192.0.2.10', 'local': 1, 'online': 1, 'level': ''})
        self.host_off()
        self.assertEqual([row['online'] for row in self.get('/cluster/status')[1:]], [1, 0])

    def test_a_standalone_host_has_no_cluster_row_and_no_answer_when_off(self):
        self.use(standalone_lab(), member='titan')
        self.assertEqual(self.get('/cluster/status'), [
            {'type': 'node', 'id': 'node/titan', 'name': 'titan', 'ip': '192.0.2.20', 'local': 1, 'nodeid': 0,
             'online': 1, 'level': ''}])
        self.host_off()
        with self.assertRaises(Unavailable) as caught:
            self.ask('GET', '/cluster/status')
        self.assertFalse(caught.exception.sent)

    def test_a_node_that_is_off_is_a_595_without_a_body(self):
        self.host_off()
        begun = self.world.now
        answer = self.ask('GET', '/nodes/titan/status')
        self.assertEqual((answer.status, answer.reason, answer.body), (595, 'No route to host', None))
        self.assertEqual(self.world.now - begun, 3)

    def test_a_node_whose_api_is_not_up_yet_refuses_at_once(self):
        self.host_off()
        self.world.power_on(Actor.OUTSIDER, 'button')
        self.world.advance(55)
        self.assertEqual(self.ask('GET', '/nodes/titan/status').reason, 'Connection refused')

    def test_a_595_on_cluster_status_means_the_asked_member_itself(self):
        self.world.peers[0].pvedaemon = False
        self.assertEqual(self.ask('GET', '/cluster/status').status, 595)
        self.assertEqual(self.ask('GET', '/nodes').status, 200)

    def test_an_unknown_node_is_a_500(self):
        answer = self.ask('GET', '/nodes/nosuch/qemu')
        self.assertEqual(answer.status, 500)
        self.assertIn("hostname lookup 'nosuch' failed", answer.body['message'])

    def test_lists_repeat_the_last_figures_of_a_dead_node_for_five_minutes(self):
        self.world.force_off(Actor.MAINS, 'test')
        self.world.advance(60)
        guest = next(row for row in self.get('/cluster/resources', {'type': 'vm'}) if row['vmid'] == 4001)
        node = next(row for row in self.get('/cluster/resources', {'type': 'node'}) if row['node'] == 'titan')
        self.assertEqual(guest['status'], 'running')
        self.assertEqual(node['status'], 'offline')
        self.assertIn('maxcpu', node)
        self.assertNotIn('uptime', node)
        self.world.advance(300)
        guest = next(row for row in self.get('/cluster/resources', {'type': 'vm'}) if row['vmid'] == 4001)
        self.assertEqual(guest['status'], 'unknown')
        self.assertNotIn('name', guest)

    def test_a_node_back_within_five_minutes_shows_the_uptime_of_the_old_boot(self):
        self.world.force_off(Actor.MAINS, 'test')
        self.world.host.join_s = 1
        self.world.power_on(Actor.OUTSIDER, 'button')
        self.world.advance(72)
        row = next(row for row in self.get('/nodes') if row['node'] == 'titan')
        self.assertEqual(row['status'], 'online')
        self.assertGreater(row['uptime'], 80000)
        self.assertEqual(self.get('/nodes/titan/status')['uptime'], 22)
        self.world.advance(20)
        row = next(row for row in self.get('/nodes') if row['node'] == 'titan')
        self.assertLess(row['uptime'], 60)

    def test_the_shape_of_a_guest_row(self):
        row = next(row for row in self.get('/cluster/resources') if row['id'] == 'qemu/4002')
        documented = {'id', 'type', 'vmid', 'node', 'name', 'status', 'uptime', 'template', 'cpu', 'maxcpu',
                      'mem', 'maxmem', 'disk', 'maxdisk', 'netin', 'netout', 'diskread', 'diskwrite', 'tags'}
        self.assertEqual(set(row), documented, 'no lock, because none is set')


    def test_the_votes_are_strings_and_the_device_speaks_the_words_of_its_tool(self):
        self.assertEqual({row['name']: row['quorum_votes'] for row in self.get('/cluster/config/nodes')},
                         {'atlas': '1', 'titan': '1'})
        self.assertEqual(self.get('/cluster/config/qdevice')['State'], 'Connected')
        self.world.qdevice_up = False
        self.assertEqual(self.get('/cluster/config/qdevice')['State'], 'Connect failed')
        self.host_off()
        self.assertEqual(self.get('/cluster/status')[0]['quorate'], 0)
        self.world.qdevice_votes = 0
        self.assertEqual(self.get('/cluster/config/qdevice'), {})


    def test_the_jobs_of_proxmox_itself(self):
        self.assertEqual((self.get('/cluster/backup'), self.get('/cluster/replication')), ([], []))
        self.api.backup_jobs.append({'id': 'backup-1', 'all': 1, 'storage': 'backup1'})
        self.api.replication_jobs.append({'id': '4101-0', 'guest': 4101, 'target': 'titan'})
        self.assertEqual(self.get('/cluster/backup')[0]['id'], 'backup-1')
        self.assertEqual(self.get('/cluster/replication')[0]['target'], 'titan')
        self.token.acl['/vms/4101'] = {}
        self.assertEqual(self.get('/cluster/replication'), [], 'silently left out')
        self.token.acl['/'] = {}
        self.assertEqual(self.ask('GET', '/cluster/backup').status, 403)

    def test_the_settings_of_the_storages_are_there_while_the_host_sleeps(self):
        self.host_off()
        [storage] = self.get('/storage')
        self.assertEqual((storage['storage'], storage['type'], storage['content'], storage['server']),
                         ('backup1', 'nfs', 'backup', '192.0.2.60'))
        self.assertEqual(self.get('/storage', {'type': 'dir'}), [])
        self.token.acl['/storage/backup1'] = {}
        self.assertEqual(self.get('/storage'), [])

    def test_the_cards_in_the_list_of_devices(self):
        devices = {device['id']: device['class'] for device in self.get('/nodes/titan/hardware/pci')}
        self.assertEqual(devices, {'0000:03:00.0': '0x030000', '0000:03:00.1': '0x040300',
                                   '0000:04:00.0': '0x030000', '0000:04:00.1': '0x040300'})
        self.assertEqual(self.get('/nodes/atlas/hardware/pci'), [])
        self.host_off()
        self.assertEqual(self.ask('GET', '/nodes/titan/hardware/pci').status, 595)


class GuestCalls(Case):
    def test_current_status_of_a_running_vm(self):
        row = self.get('/nodes/titan/qemu/4001/status/current')
        self.assertEqual((row['status'], row['qmpstatus'], row['agent'], row['ha']),
                         ('running', 'running', 1, {'managed': 0}))
        self.assertGreaterEqual(row['uptime'], 86000)
        self.assertIn('pid', row)

    def test_counters_may_be_missing_which_is_not_zero(self):
        self.world.guests[4001].counters = False
        row = self.get('/nodes/titan/qemu/4001/status/current')
        self.assertFalse({'netin', 'netout'} & set(row))

    def test_a_stopped_vm_has_zeros_and_lacks_what_a_process_has(self):
        row = self.get('/nodes/titan/qemu/4002/status/current')
        self.assertEqual((row['status'], row['uptime'], row['netin'], row['netout']), ('stopped', 0, 0, 0))
        self.assertFalse({'pid', 'diskread', 'running-qemu', 'lock'} & set(row))

    def test_a_container_has_neither_agent_nor_qmpstatus(self):
        row = self.get('/nodes/titan/lxc/4101/status/current')
        self.assertFalse({'agent', 'qmpstatus'} & set(row))
        self.assertEqual(row['type'], 'lxc')

    def test_a_guest_under_the_wrong_type_does_not_exist(self):
        answer = self.ask('GET', '/nodes/titan/qemu/4101/status/current')
        self.assertEqual(answer.status, 500)
        self.assertIn("'nodes/titan/qemu-server/4101.conf' does not exist", answer.reason)

    def test_config_types_and_absent_options(self):
        vm, container = self.get('/nodes/titan/qemu/4002/config'), self.get('/nodes/titan/lxc/4101/config')
        self.assertNotIn('onboot', vm)
        self.assertEqual((vm['memory'], container['memory']), ('4096', 4096))
        self.assertEqual((container['onboot'], container['startup'], container['hostname']),
                         (1, 'order=1', 'nas'))
        self.assertEqual(vm['hostpci0'], '0000:03:00,pcie=1')

    def test_config_shows_pending_cards_unless_asked_for_the_current_ones(self):
        self.world.start_guest(self.world.guests[4002], PERSON)
        self.world.guests[4002].gpus = ()
        self.assertNotIn('hostpci0', self.get('/nodes/titan/qemu/4002/config'))
        self.assertIn('hostpci0', self.get('/nodes/titan/qemu/4002/config', {'current': 1}))

    def test_starting_what_runs_fails_in_the_task_of_a_vm_and_at_once_for_a_container(self):
        answer = self.ask('POST', '/nodes/titan/qemu/4001/status/start')
        self.assertEqual(answer.status, 200)
        task = self.get(f'/nodes/titan/tasks/{quote(answer.body["data"], safe="")}/status')
        self.assertEqual((task['status'], task['exitstatus']), ('stopped', 'VM 4001 already running'))
        answer = self.ask('POST', '/nodes/titan/lxc/4101/status/start')
        self.assertEqual((answer.status, answer.reason), (500, 'CT 4101 already running'))

    def test_a_shutdown_task_runs_until_the_guest_has_stopped(self):
        upid = self.ask('POST', '/nodes/titan/qemu/4001/status/shutdown', {'timeout': 180}).body['data']
        self.assertRegex(upid, r'^UPID:titan:[0-9A-F]{8}:[0-9A-F]{8}:[0-9A-F]{8}:qmshutdown:4001:'
                               r'hostnap@pve!controller:$')
        task = self.get(f'/nodes/titan/tasks/{upid}/status')
        self.assertEqual(task['status'], 'running')
        self.assertNotIn('exitstatus', task)
        self.world.advance(15)
        task = self.get(f'/nodes/titan/tasks/{upid}/status')
        self.assertEqual((task['exitstatus'], task['tokenid'], task['user']),
                         ('OK', 'controller', 'hostnap@pve'))

    def test_ok_from_a_guest_under_ha_only_means_that_the_manager_was_asked(self):
        self.world.guests[4001].ha = True
        self.assertEqual(self.get('/cluster/ha/resources')[0]['sid'], 'vm:4001')
        upid = self.ask('POST', '/nodes/titan/qemu/4001/status/shutdown').body['data']
        task = self.get(f'/nodes/titan/tasks/{upid}/status')
        self.assertEqual((task['type'], task['exitstatus']), ('hastop', 'OK'))
        self.assertTrue(self.world.guests[4001].running)
        self.world.advance(30)
        self.assertFalse(self.world.guests[4001].running)

    def test_a_paused_vm_cannot_be_shut_down(self):
        self.world.guests[4001].paused = True
        self.assertEqual(self.ask('POST', '/nodes/titan/qemu/4001/status/shutdown').status, 500)

    def test_no_guest_starts_without_quorum(self):
        self.world.host.out_of_cluster = True
        answer = self.ask('POST', '/nodes/titan/qemu/4002/status/start')
        self.assertEqual((answer.status, answer.reason), (500, 'cluster not ready - no quorum?'))

    def test_the_hard_stop_works_and_is_noticed(self):
        self.ask('POST', '/nodes/titan/qemu/4001/status/stop')
        self.assertFalse(self.world.guests[4001].running)
        self.assertEqual(self.world.violations[0].rule, 'guest_forced')


class HostPower(Case):
    def test_shutdown_answers_null_and_leaves_no_task(self):
        answer = self.ask('POST', '/nodes/titan/status', {'command': 'shutdown'})
        self.assertEqual((answer.status, answer.body), (200, {'data': None}))
        self.assertEqual(self.get('/nodes/titan/tasks', {'source': 'all'}), [])
        self.world.advance(60)
        self.assertFalse(self.world.chassis_on)

    def test_anything_but_a_shutdown_of_the_host_itself_is_harm(self):
        self.token.acl['/nodes/atlas'] = {'Sys.PowerMgmt': 1}
        for node, command in (('atlas', 'shutdown'), ('titan', 'reboot')):
            self.ask('POST', f'/nodes/{node}/status', {'command': command})
        self.assertEqual([found.rule for found in self.world.violations], ['wrong_host'] * 2)
        self.assertTrue(self.world.host_ready)

    def test_waking_needs_the_right_to_manage_power(self):
        self.host_off()
        self.token.acl['/nodes/titan'] = {'Sys.Audit': 1}
        self.assertEqual(self.ask('POST', '/nodes/titan/wakeonlan').status, 403)
        self.assertFalse(self.world.chassis_on)

    def test_wakeonlan_runs_on_the_asked_member(self):
        self.host_off()
        answer = self.ask('POST', '/nodes/titan/wakeonlan')
        self.assertEqual(answer.body, {'data': '00:00:5E:00:53:01'})
        self.assertTrue(self.world.chassis_on)

    def test_a_lost_answer_leaves_the_effect(self):
        self.world.faults.add('pve POST /nodes/titan/status', 'lose_reply')
        with self.assertRaises(Unavailable) as caught:
            self.ask('POST', '/nodes/titan/status', {'command': 'shutdown'})
        self.assertTrue(caught.exception.sent)
        self.assertEqual(self.world.host.shutdown_by, Actor.CONTROLLER)

    def test_an_answer_slower_than_the_patience_of_the_caller_is_lost(self):
        path = '/nodes/titan/qemu/4001/status/shutdown'
        self.world.faults.add('pve POST *', 'slow', seconds=5)
        self.assertEqual(self.ask('POST', path, timeout_s=10).status, 200)
        self.world.faults.add('pve POST *', 'slow', seconds=60)
        begun = self.world.now
        with self.assertRaises(Unavailable) as caught:
            self.ask('POST', '/nodes/titan/lxc/4101/status/shutdown', timeout_s=10)
        self.assertTrue(caught.exception.sent)
        self.assertEqual(self.world.now - begun, 10)
        self.world.advance(20)
        self.assertFalse(self.world.guests[4101].running, 'the request had arrived')

    def test_a_dropped_request_looks_the_same_and_leaves_none(self):
        self.world.faults.add('pve POST *', 'drop')
        begun = self.world.now
        with self.assertRaises(Unavailable) as caught:
            self.ask('POST', '/nodes/titan/status', {'command': 'shutdown'}, timeout_s=10)
        self.assertTrue(caught.exception.sent)
        self.assertEqual(self.world.now - begun, 10)
        self.assertIsNone(self.world.host.shutdown_by)


class Tasks(Case):
    def test_the_list_hides_running_tasks_and_ends_at_fifty_unless_asked(self):
        for _ in range(60):
            self.world.start_guest(self.world.guests[4001], PERSON)
        self.world.person_works('vncproxy', '4001', 600)
        listed = self.get('/nodes/titan/tasks')
        self.assertEqual((len(listed), {row['type'] for row in listed}), (50, {'qmstart'}))
        answer = self.ask('GET', '/nodes/titan/tasks', {'source': 'all', 'limit': 500})
        self.assertEqual((len(answer.body['data']), answer.body['total']), (61, 61))
        active = self.get('/nodes/titan/tasks', {'source': 'active'})
        self.assertEqual([(row['type'], row['status']) for row in active], [('vncproxy', 'RUNNING')])
        self.assertNotIn('endtime', active[0])

    def test_a_task_can_be_found_again_by_guest_type_user_and_time(self):
        begun = int(self.world.now)
        self.ask('POST', '/nodes/titan/vzdump', {'vmid': '4001', 'storage': 'backup1'})
        self.world.start_backup((4001,), 'backup1', PERSON)
        found = self.get('/nodes/titan/tasks', {'source': 'all', 'vmid': 4001, 'typefilter': 'vzdump',
                                                'since': begun - 60, 'userfilter': 'hostnap@pve!controller'})
        self.assertEqual([row['tokenid'] for row in found], ['controller'])
        for limits, count in (({'since': begun}, 2), ({'since': begun + 1}, 0), ({'until': begun - 1}, 0)):
            with self.subTest(limits):
                self.assertEqual(len(self.get('/nodes/titan/tasks', {'source': 'all', **limits})), count)

    def test_after_a_power_cut_the_active_list_shows_dead_tasks_for_a_moment(self):
        upid = self.ask('POST', '/nodes/titan/vzdump', {'vmid': '4001', 'storage': 'backup1'}).body['data']
        self.world.advance(30)
        self.world.cut_mains()
        self.world.restore_mains()
        self.world.advance(72)
        active = {'source': 'active', 'typefilter': 'vzdump'}
        self.assertEqual([row['upid'] for row in self.get('/nodes/titan/tasks', active)], [upid])
        self.assertEqual(self.get(f'/nodes/titan/tasks/{upid}/status')['exitstatus'], 'unexpected status')
        self.world.advance(20)
        self.assertEqual(self.get('/nodes/titan/tasks', active), [])

    def test_an_unknown_task_is_a_400(self):
        answer = self.ask('GET', '/nodes/titan/tasks/UPID:titan:00:00:00:x::root@pam:/status')
        self.assertEqual((answer.status, answer.body['errors']), (400, {'upid': 'no such task'}))


class Vzdump(Case):
    def test_guests_that_are_not_here_give_the_word_ok_and_no_backup(self):
        answer = self.ask('POST', '/nodes/titan/vzdump', {'vmid': '4999', 'storage': 'backup1'})
        self.assertEqual(answer.body, {'data': 'OK'})
        self.assertEqual(self.world.runs, {})

    def test_a_backup_on_another_member_is_a_task_of_that_member(self):
        self.token.acl['/nodes/atlas'] = {'Sys.Audit': 1}
        self.world.add_guest(Guest(4201, 'mail', node='atlas'), running=True)
        upid = self.ask('POST', '/nodes/atlas/vzdump', {'vmid': '4201', 'storage': 'backup1'}).body['data']
        self.assertTrue(upid.startswith('UPID:atlas:'), upid)
        asked = {'source': 'all', 'typefilter': 'vzdump'}
        self.assertEqual([row['upid'] for row in self.get('/nodes/atlas/tasks', asked)], [upid])
        self.assertEqual(self.get('/nodes/titan/tasks', asked), [])

    def test_the_id_of_the_task_is_empty_for_several_guests(self):
        ids = []
        for wanted in ('4001', '4001,4101'):
            answer = self.ask('POST', '/nodes/titan/vzdump', {'vmid': wanted, 'storage': 'backup1'})
            ids.append(answer.body['data'].split(':')[6])
        self.assertEqual(ids, ['4001', ''])

    def test_a_stopped_vm_looks_running_while_it_is_backed_up(self):
        self.ask('POST', '/nodes/titan/vzdump', {'vmid': '4002', 'storage': 'backup1'})
        row = self.get('/nodes/titan/qemu/4002/status/current')
        self.assertEqual((row['status'], row['qmpstatus'], row['lock']), ('running', 'prelaunch', 'backup'))
        self.assertFalse(self.world.guests[4002].running)

    def test_the_storage_lists_the_new_volume_only_to_those_who_may_back_up(self):
        self.ask('POST', '/nodes/titan/vzdump', {'vmid': '4001', 'storage': 'backup1'})
        begun = int(self.world.now)
        self.world.advance(301)
        content = {'content': 'backup', 'vmid': 4001}
        rows = self.get('/nodes/titan/storage/backup1/content', content)
        self.assertEqual([(row['vmid'], row['ctime'], row['size'] > 0) for row in rows],
                         [(4001, begun, True)])
        self.token.acl['/vms'] = {'VM.Audit': 1}
        self.assertEqual(self.get('/nodes/titan/storage/backup1/content', content), [])

    def test_a_running_backup_can_be_stopped_by_its_owner(self):
        upid = self.ask('POST', '/nodes/titan/vzdump', {'vmid': '4001', 'storage': 'backup1'}).body['data']
        self.assertEqual(self.ask('DELETE', f'/nodes/titan/tasks/{upid}').status, 200)
        self.assertEqual(self.get(f'/nodes/titan/tasks/{upid}/status')['exitstatus'],
                         'interrupted by signal')
        self.assertEqual(self.world.guests[4001].lock, '')


class Agent(Case):
    def setUp(self):
        super().setUp()
        machine = self.world.add_machine('media', vmid=4001)
        machine.programs['/usr/local/bin/busy'] = Program(duration_s=5, output='{"busy": true}\n')

    def test_the_result_of_a_command_can_be_read_once(self):
        path = '/nodes/titan/qemu/4001/agent'
        pid = self.ask('POST', f'{path}/exec', {'command': ['/usr/local/bin/busy']}).body['data']['pid']
        self.assertEqual(self.get(f'{path}/exec-status', {'pid': pid}), {'exited': 0})
        self.world.advance(5)
        self.assertEqual(self.get(f'{path}/exec-status', {'pid': pid}),
                         {'exited': 1, 'exitcode': 0, 'out-data': '{"busy": true}\n'})
        self.assertEqual(self.ask('GET', f'{path}/exec-status', {'pid': pid}).status, 500)

    def test_an_agent_that_does_not_run_costs_three_seconds(self):
        self.world.guests[4001].agent_runs = False
        begun = self.world.now
        answer = self.ask('POST', '/nodes/titan/qemu/4001/agent/ping')
        self.assertEqual((answer.status, answer.reason), (500, 'QEMU guest agent is not running'))
        self.assertEqual(self.world.now - begun, 3)

    def test_the_privilege_depends_on_the_version(self):
        self.token.acl['/vms/4001'] = {'VM.Audit': 1, 'VM.GuestAgent.Audit': 1}
        self.assertEqual(self.ask('POST', '/nodes/titan/qemu/4001/agent/ping').status, 200)
        self.api.release = '8.4'
        self.assertEqual(self.ask('POST', '/nodes/titan/qemu/4001/agent/ping').status, 403)


if __name__ == '__main__':
    unittest.main()
