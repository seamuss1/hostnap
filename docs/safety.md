# What can go wrong, and security

This page says what hostnap promises, what it does when something breaks, what it does not cover, and
who can do what with it.

## The promises

1. hostnap never forces a guest or the host off, never cuts the power, and never changes the votes of
   a cluster.
2. It switches nothing off until you have run a drill and armed it.
3. It always says why the host is on, in one sentence for each reason.
4. Only use and real danger keep the host on without limit. Whatever is only broken is reported and
   stops counting after one hour, or what `fault_tolerance` says.
5. A crash or a power cut at any moment, of the controller or the host or both, needs no person
   afterwards.
6. A backup counts as made only on evidence, is never started twice, and is never cut off by a
   shutdown that hostnap started, as long as hostnap can see that it runs. If the machine that makes
   it does not answer for an hour, you get an alert, and
   [the host goes to sleep when it is idle](backups.md#if-a-target-falls-silent).
7. Nothing is installed on the host. No telemetry, no calls to the internet.

If you see one of these broken, please [report it](../SECURITY.md) as you would a security hole.

## If something goes wrong

| What happens | What hostnap does |
| --- | --- |
| A guest does not shut down in time | It forces nothing. It starts the guests again that had stopped, names the guest, and waits 5 minutes, then 15, 60 and 240 before the next tries. |
| Somebody opens a service while the guests shut down | It stops, and starts the guests again. |
| Somebody opens a service just after the host was told to shut down | It waits until the host is off and then wakes it. |
| The host hangs while it shuts down | It waits and tells you. It never pulls the plug. |
| The host does not wake | It repeats the request every 30 seconds, gives up an attempt after 10 minutes, tells you, and tries again as long as somebody waits. |
| The BMC says "off" while the host runs | It reports the BMC and no longer believes it. A new drill is needed. |
| It is not known whether the host is on | It switches nothing off and tells you. Somebody who asks for the host still gets the request to wake sent. |
| The Proxmox API does not answer | No reading is not the same as "nobody is there": the host stays on. |
| A guest is hidden from hostnap in Proxmox, by a role without rights for that guest or its pool | The host stays on, and `hostnap why` names the place. A host that only looks empty is not switched off. |
| The API answers, but does not show the running tasks | The host stays on for as long as that lasts. A backup could be among them, and would be cut off. |
| A single look fails, or two in a row | The host does not go to sleep in that moment. The time without use goes on. |
| The cluster would lose its majority without the host | The host stays on, and `hostnap why` says so. |
| The host itself has lost its cluster | The host stays on, and after 10 minutes you are told. Its guests still run, and after a sleep Proxmox could not start them until the cluster is whole again. |
| A guest is under high availability | The host stays on. HA would move or restart the guest elsewhere. |
| Something on the network wakes the host all the time | At most 12 automatic wakes a day, at least 5 minutes apart. Then you are told. |
| The host sleeps and wakes too often | After 6 sleeps in 24 hours it stays on, and you are told once. |
| The disk of the controller is full, or its database is damaged | hostnap switches nothing off any more and tells you. Waking still works. |
| The clock of the controller is not synchronised | Set times wait until it is, and after an hour you are told. Waking on demand works at once. A clock that was synchronised once since the controller started stays trusted if its time source is away for a while. |
| The controller starts with a wrong clock | A lease, a pause or a granted card that has ended by the wrong clock keeps the time it had left, until the clock is right. |

## If hostnap itself stops

hostnap writes down what it is about to do, does it, and goes on only when it sees the result. So the
next start finds in its notes where it was. Nobody has to help.

| When it stops | What happens after the next start |
| --- | --- |
| while guests shut down | It looks at every guest and goes on, or starts them again. |
| after the host was told to shut down | It does not say it again. It waits until the host is off, or sees that it has started again. |
| while the host sleeps | The host goes on sleeping. Until hostnap is back, nothing wakes it. |
| while the host wakes up | It looks whether it is on, and repeats the request if not. |
| during a backup | The backup goes on where it runs. hostnap finds it again. |
| The whole house loses power | If the host starts again by itself, hostnap sees a new start and lets the full idle time pass. If it stays off, it stays off until somebody asks for it. |

You can see this in the simulator:

```sh
hostnap simulate --days 4 --fault power-cut
```

## What hostnap does not cover

### Use that hostnap cannot see

hostnap sees what Proxmox can tell from outside: running guests, their network traffic, open consoles,
tasks such as backups and migrations, and whatever goes through its [wake fronts](wake-fronts.md). It
does not look into guests, and it does not look at processor load. So it does not notice

- a calculation in a `service` guest that sends nothing over the network,
- somebody who is logged in over SSH and only reads,
- a program that waits for an answer from the internet all night,
- work on the host itself, such as a scrub of a ZFS pool or an upgrade that you started over SSH. A
  scrub goes on after the next start; an upgrade must not be interrupted.

There is a remedy for each:

| If this is you | Do this |
| --- | --- |
| A guest is only started to work in it | give it `role = "on_demand"`: the host stays on while it runs |
| A program knows that it is working | let it take a lease: `hostnap lease acquire 3h --reason "build"` |
| Something can tell whether work goes on, also inside a guest | [let hostnap ask it](faq.md#can-hostnap-ask-a-program-of-mine-whether-the-host-is-busy) |
| You work on the host yourself | `hostnap pause` first, or keep a console open in the Proxmox web page |

### Hardware

- A machine that does not start, after a hundred times when it did.
- A firmware setting that is reset by an update, and Wake-on-LAN with it.
- More starts and stops for the disks. A longer `idle` and `max_per_day` limit them.

### Other people and programs

- Everybody with the rights in Proxmox can still switch the host off hard. So can a power button, and
  so can the management controller.
- A guest that says that it has shut down properly although it has not.
- Services that others need. `hostnap check` lists what goes dark, but it cannot know that your
  daughter's homework is on the file server.

## Security

hostnap holds keys to your server. It is built so that there are few of them and each opens little.

### Who can do what

| Who | Can |
| --- | --- |
| root on the controller | everything |
| members of the group `hostnap` | everything that hostnap can do: read, wake, put to sleep, drill, arm, run backups. They cannot read its secrets. |
| other users of the controller | see that hostnap runs, and read `/run/hostnap/hostnap.prom`. If `listen` is a loopback address such as 127.0.0.1 and there is no `[[api.token]]`, also the status page and the metrics: names of people, their reasons and all guests. |
| a program with an [API token](api.md#tokens) | what its rights say, see below |
| everybody in `allow` of a wake front | use that service, and wake the host by it |
| everybody on the network | nothing, unless you open the HTTP interface or a wake front |

| Right of a token | Allows |
| --- | --- |
| `read` | status, events, reports, the configuration without secrets. It shows names of people and what they do. |
| `wake` | wake the host |
| `lease` | keep the host on for up to 24 hours, again and again |
| `claim` | claim graphics cards. That wakes the host, starts guests, and can shut down guests that are `reclaimable`. |
| `operate` | the rest: put to sleep, pause, drill, arm, disarm, run backups, send a test alert |

Give each program a token of its own, with the fewest rights that will do.

The id of a lease or a claim is a key as well: whoever knows it can renew it or give it back. Readers
do not get to see ids, and the journal of the service has none. It has names of people and what they
wanted, so treat it as private all the same.

### If somebody steals a secret

| Secret | What a thief can do with it | How to take it back |
| --- | --- | --- |
| the Proxmox token | see all guests and storages, start and stop every guest of the cluster, also hard, and switch the host off. It gives no login and no console. If hostnap starts backups in Proxmox, also read and delete the backups of exactly the guests that it backs up, in that storage, and perhaps put an old backup in the place of such a guest. | `pveum user token remove hostnap@pve controller`, then `hostnap setup` |
| the BMC password (role Operator) | switch the host on and off, also hard | change it on the BMC |
| the SSH key for backups | everything on the backup targets, if it may use `sudo systemd-run` | remove it from `authorized_keys` |
| an API token | what its rights say | remove it from the configuration and restart hostnapd |

The Proxmox token can stop all guests and delete the backups that hostnap makes through Proxmox. So have
a second copy that it cannot reach: [how](backups.md#backups-by-proxmox-vzdump).

### What hostnap does about it

- It runs as a user of its own without a login, and cannot become another one. systemd lets it write
  nothing below `/usr`, `/boot`, `/etc` and the home folders.
- Secrets are in files that only this user can read. hostnap refuses a file that others can read. No
  secret appears in the log, in an error message, in a list of processes or in a support bundle.
- It sends a password or token only to a server whose certificate it recognises.
- The HTTP interface is off until you set `listen`. It keeps only a hash of each token.
- A web page of somebody else cannot use the HTTP interface through your browser. A wake front turns
  such requests away too, as far as the browser says where they come from. Over plain HTTP not every
  browser does, and then a strange page could wake the host, within the limit for automatic wakes.

### What to do yourself

- Keep the management controller, the plug and the controller in a network that guests and strangers
  cannot reach.
- The HTTP interface and the wake fronts speak plain HTTP. On a network that you do not trust, put a
  proxy with HTTPS in front, or use a VPN. Never forward them from the internet.
- If other people or a proxy use the controller, set at least one `[[api.token]]`. As long as there is
  none, hostnap shows the status page and the metrics to every program on the controller, and takes
  everybody who comes through a proxy there for one: [behind a proxy](api.md#behind-a-proxy).
- Run nothing on the controller that you do not trust. Whoever has the controller has the host.

How to report a hole: [SECURITY.md](../SECURITY.md).
