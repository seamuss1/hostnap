# Questions and answers

## How much does it save?

Measure it: take the watts of your host when it has nothing to do, and the hours that
`hostnap report` shows as asleep. Watts times hours, divided by 1000, are kilowatt hours. A machine that
needs 100 watts and sleeps 16 hours a day saves 1.6 kWh a day.

What stays: the controller, and the management controller of a server, which takes a few watts also
while the server is off.

## Why shut down and not suspend?

A machine that is suspended to memory keeps its state and is back in seconds. On servers with many
guests, passed-through cards and big disk arrays, waking from that often goes wrong, and then in the
worst way: half awake. A shutdown and a start are the best tested things a computer can do. It costs one
or two minutes, on big servers more.

## Is it bad for the disks?

Starting puts more strain on a disk than running. How much that matters depends on the disk, and nobody
can promise you anything. If you worry, let the host sleep once a day and not five times: a longer
`idle`, or a small `max_per_day`.

## Can the controller be a guest of the host?

No. It would switch itself off, and nobody could wake the host. `hostnap check` finds that out. A guest
on another machine that stays on is fine.

## Can it look after several hosts?

Not in this version. One hostnap looks after one host.

## Does it work with a cluster?

Yes, if the others keep their majority (the **quorum**) without the host. With three machines, two are
enough. With two machines, each needs the other, unless you add a
[QDevice](https://pve.proxmox.com/wiki/Cluster_Manager), a small third voter that can run on the
controller. `hostnap check` counts the votes, and hostnap never changes them.

While the host sleeps, hostnap can watch the cluster for you. Turn it on with `watch` under
`[host.cluster]`. hostnap then checks the cluster now and then, and wakes the host when the cluster
has lost its quorum and the host's vote would bring it back. It waits for several looks in a row that
agree before it wakes (`confirmations`), so a single look does not wake the host. If the host's vote
would not bring the quorum back, waking would not help, and hostnap tells you instead; the alert names
the members that are offline. hostnap never changes the votes.

The watch asks a member that stays on, so `endpoints` under `[host.proxmox]` must name one. Such a
wake counts as an automatic wake: it waits for the cooldown and shares the daily limit of
`[host.wake]`. Once the host is on and the cluster needs its vote, the host stays on until the
others have their majority again without it.

Guests under high availability cannot be on the host. HA would see a sleeping host as a failure.

## What happens to guests that did not run before?

They stay off. hostnap starts after a wake what ran before the sleep and has not started by itself, and
nothing else.

## Can hostnap shut a guest down that nobody uses?

Yes. Give an on-demand guest an `idle_stop` time, and hostnap asks it to shut down after that long
without use. Traffic above the guest's limit counts as use, and so does a console, a claim, a wish, or
use through a wake front. The request is the guest's own shutdown, and hostnap never forces a guest
off. If the guest does not go, hostnap tells you and tries again with growing pauses for about a day,
then leaves it to you. The setting is `idle_stop` in `[[host.guest]]`, and it is only valid with
`role = "on_demand"`.

`hostnap events` shows `guest-idle-stop` each time hostnap asks. In observe mode it asks nothing and
writes `would-idle-stop` once for each idle run, so you can see whether the time fits before you arm
hostnap. `hostnap status` shows for each such guest how long it has not been used, or why it keeps
running.

## Can hostnap ask a program of mine whether the host is busy?

Yes. Write a program that prints `{"busy": true}` or `{"busy": false}` and ends with 0.

It runs on the controller, so it does not see by itself what runs in a guest or on the host. It has to
ask there. This one asks a guest over SSH whether `my-build` runs:

```sh
#!/bin/sh
ssh -i /etc/hostnap/check-key -o BatchMode=yes -o ConnectTimeout=10 \
    -o UserKnownHostsFile=/etc/hostnap/known_hosts -l ann 192.0.2.41 pgrep -x my-build > /dev/null
case $? in
    0) echo '{"busy": true}' ;;
    1) echo '{"busy": false}' ;;
    *) exit 1 ;;    # no answer is not the same as "not busy"
esac
```

Make the key and fetch the identity of the guest [as for backups](backups.md#commands-and-services-over-ssh),
but take a new key that can do nothing else. In `authorized_keys` of the guest, put this in front of it:

```text
restrict,command="pgrep -x my-build"
```

Run the program by hand while the build runs, and again when it does not. It must give both answers:

```sh
sudo -u hostnap /usr/local/lib/hostnap/build-is-running
```

Then add it to the configuration:

```toml
[[host.check]]
name = "build"
command = ["/usr/local/lib/hostnap/build-is-running"]
kind = "job"
```

- It runs at every look, once a minute, as the user `hostnap`. It must only look and never change
  anything.
- With `kind = "in_use"` the idle time starts again afterwards. With `kind = "job"` the host only waits
  until it is over.
- If it fails or takes longer than 20 seconds, that counts as broken: it keeps the host on for an hour
  at most.
- A job that hangs keeps the host on for as long as the check says `busy`. With `stuck_after = "6h"` a
  `job` check that has said so for six hours without a break is reported and no longer counts. Leave it
  out unless every honest run is much shorter: hostnap then switches the host off under the job.
- With `guest = 4001` the program runs only while that guest does. A guest that is down has nobody to
  answer, and the question would count as broken every time.

### A program that guards against a loss

Some states must not be slept through: a desktop with a document that nobody has saved, a disk array
that is rebuilding. Give such a check `kind = "unsafe"`:

```toml
[[host.check]]
name = "unsaved-work"
command = ["/usr/local/lib/hostnap/desktop-has-unsaved-work"]
kind = "unsafe"
guest = 4002
```

While it prints `{"busy": true}`, the host stays on, for as long as it takes. If it fails or gives no
answer, the host stays on too, because nobody has said that nothing would be lost. After four hours you
get an alert (`awake_alert`). So write such a check only for a loss that you can name, and make it
answer reliably.

## Your own programs at fixed moments

A check asks whether the host is busy. A hook does something else: it runs your own program at one of
four fixed moments, so that you can act before hostnap changes the host.

```toml
[[host.hook]]
moment = "before-drain"
name = "freeze"
command = ["/usr/local/lib/hostnap/freeze"]

[[host.hook]]
moment = "before-stop"
name = "pause-replication"
command = ["/usr/local/lib/hostnap/pause-replication"]
guest = 4001
```

The moments are `before-drain` (before the host starts to go to sleep), `before-stop` (before a guest
is asked to stop), `before-start` (before a guest is started), and `after-wake` (after the host is
awake again).

A hook gets nothing on its input. It is told of itself by environment: `HOSTNAP_HOOK`,
`HOSTNAP_MOMENT`, `HOSTNAP_HOST`, and, for `before-stop` and `before-start` of one guest,
`HOSTNAP_GUEST`. Its verdict is its exit status alone: 0 is done, and any other exit, a timeout (20
seconds by default), or a program that cannot start is the failure of the moment. What it printed is
never kept.

One hook runs in one tick, so a slow hook delays the next tick and no more. A hook without `guest`
runs for every guest that is stopped or started; one with `guest` only for that guest.

When a hook fails, hostnap tells you with an alert (`hook-failed`), once, and tells you again when
that hook next passes. What the failure does depends on the moment:

- `before-drain`: the host stays awake, as with any other fault, for the time of `fault_tolerance`
  at most (one hour unless you set it). After that the failure no longer keeps the host awake. The
  hook runs again each time hostnap is about to go to sleep.
- `before-stop`: the sleep is given up and no guest is stopped. hostnap tries again after the
  pauses of `drain_retry`.
- `before-start`: that guest is not started in this round. hostnap starts the other guests and
  runs the hook again in the next round.
- `after-wake`: the hook runs when the guests are back, also after a sleep that was given up. A
  failure changes nothing else.

`before-stop` and `before-start` run before every stop and start that hostnap itself asks for: for
a sleep and a wake, for a claim, for a client of a wake front, and for an on-demand guest that has
fallen idle. One program runs at a time. Outside a sleep and a wake, a failure does this:

- For a claim: the claim fails with the sentence of the hook. Its guest is not started, and a guest
  that holds its card is not stopped.
- For a wake front: the start is tried again, three times in all. Then hostnap gives up and tells
  you.
- For an idle guest: the guest keeps running, and hostnap asks again later.

Every hook needs a name of its own. After a hook has run, hostnap looks at the host again before it
acts, so use that began while the hook ran still counts.

## Can I wake the host from my phone?

Open a [wake front](wake-fronts.md) in the browser, or let an app send `POST /v1/wake` to the
[HTTP interface](api.md). From outside your home, use a VPN to the controller. A Wake-on-LAN app can also
use a front of the kind `wol`.

## Can I let it wake at set times?

Yes. With `until` the host also stays on to that time, used or not:

```toml
[controller]
time_zone = "Europe/Berlin"

[[host.wake.schedule]]
name = "evening"
days = ["mon", "tue", "wed", "thu", "fri"]
at = "18:00"
until = "22:30"
```

## What if I switch the host off or on myself?

hostnap notices both. A host that you switched off stays off until somebody asks for it. A host that you
switched on gets a full idle time before it may sleep again.

## Does it slow anything down?

Not on the host: nothing is installed there. hostnap asks the Proxmox API a few questions once a minute.
Services behind a wake front go through the controller, which can be slower for big files.

## Does it phone home?

No. It talks to the machines in your configuration, to nobody else, and there is no telemetry. It does
not look for updates either; watch the releases on GitHub.

## Why is there no page with buttons?

A page that can switch a server off has to be protected as well as the server. The status page only
shows. What changes something goes through the command line or needs a token.

## What does "hostnap" want with my cluster-wide read rights?

It has to see the votes of the cluster, whether HA manages guests of the host, and which storages other
machines use from it. You can leave `Datastore.Audit` out: hostnap works, but cannot say for every
storage whether it goes dark.
