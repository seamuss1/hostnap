"""Ready-made worlds with invented names, for tests, the demo and the acceptance test."""
from __future__ import annotations

from .systemd import Program, Service
from .world import START, Guest, Host, Peer, Storage, World


def small_lab(*, start: float = START, speed: float = 1.0, awake: bool = True) -> World:
    """An always-on member (atlas), a vote from a third machine, and the sleeping host (titan):
    a media VM, a desktop VM with a graphics card that is started on demand, and a NAS container
    that is also an SSH target with one command and one unit to back up."""
    world = World(start=start, speed=speed)
    world.add_peer(Peer())
    world.qdevice_votes = 1
    _furnish(world, awake=awake)
    return world


def standalone_lab(*, start: float = START, speed: float = 1.0, awake: bool = True) -> World:
    """The same host without a cluster. While it sleeps there is no Proxmox to ask."""
    world = World(start=start, speed=speed, host=Host(nodeid=0))
    _furnish(world, awake=awake)
    return world


def _furnish(world: World, *, awake: bool) -> None:
    world.known_cards = ('0000:03:00', '0000:04:00')
    world.add_storage(Storage())
    world.add_guest(Guest(4001, 'media', order=2, agent=True, address='192.0.2.41', ports=(8096,)))
    world.add_guest(Guest(4002, 'desktop', onboot=False, agent=True, gpus=('0000:03:00,pcie=1',),
                          tags=('gpu',), address='192.0.2.42', ports=(3389,), shutdown_s=30.0))
    world.add_guest(Guest(4101, 'nas', type='lxc', order=1, address='192.0.2.51', ports=(445,)))
    nas = world.add_machine('nas', vmid=4101)
    nas.programs['/usr/local/bin/save-photos'] = Program(duration_s=600.0 / world.speed)
    nas.services['save-database.service'] = Service(Program(duration_s=300.0 / world.speed))
    world.add_machine(world.host.name)
    if awake:
        world.already_on()
