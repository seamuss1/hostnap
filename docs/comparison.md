# Comparison with other projects

Other projects solve parts of the same problem. This page follows their own documentation as of
December 2026.

| | hostnap | [autosuspend](https://autosuspend.readthedocs.io/) | [Desomnia](https://desomnia.readthedocs.io/) | [Wakezilla](https://docs.rs/crate/wakezilla/latest) | Cron script |
| --- | --- | --- | --- | --- | --- |
| Runs on | another machine | the machine that sleeps | the machine that sleeps, its clients, or a proxy in the network | a proxy, and a program on the machine for switching it off | the machine that sleeps |
| Made for | Proxmox VE | any Linux | Windows, Linux and macOS; the only hypervisor it names is Hyper-V | any machine | whatever you write |
| Kind of sleep | shuts down | suspends | suspends | shuts down | what you write |
| Decides by | traffic of guests, tasks, consoles, claims, your checks | many ready-made checks: users, processes, network, calendars | network traffic, processes, user sessions | a time without activity | what you write |
| Shuts guests down in order and checks each | yes | not its subject | not for Proxmox | not its subject | what you write |
| Wakes on demand | wake fronts, commands, HTTP | no, at planned times | yes | yes | no |

## When something else is the better choice

- Your server is one Linux machine without guests, and suspends well: take autosuspend. It has
  ready-made checks for logged-in users, media players, calendars and more, and Debian has a package.
- You want to wake several different machines when somebody uses them, and no Proxmox is involved:
  look at Desomnia or Wakezilla.
- Your host has to run around the clock anyway because of one small guest: move that guest to a mini
  PC first. That is what makes sleep possible, with whatever program.

## What Proxmox can do itself

- `pvenode wakeonlan` wakes a member of the cluster from another one.
- Schedules for backups, but they do not wake a machine that is off.
- Shutting down a node stops its guests in order. After a time limit it stops the rest hard, unless you
  tell it not to. hostnap shuts each guest down first, looks whether it has stopped, and only then asks
  the node to shut down.

Proxmox has no function that switches an idle machine off.

## What hostnap does not try to be

It looks after one host. It moves no guests to other machines, makes no backups itself, and does not
replace your monitoring.
