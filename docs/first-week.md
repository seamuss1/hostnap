# The first week

hostnap begins by watching. It does everything it would do for real, up to the moment when it would
switch something off, and writes that down instead. This page leads from there to a host that sleeps
by itself. Take your time: nothing happens before you say so, twice.

| When | What | Changes something? |
| --- | --- | --- |
| Day 1 | [Look at the reasons](#day-1-look-at-the-reasons) | no |
| Day 2 or 3 | [Read the report](#day-2-or-3-read-the-report) and adjust | no |
| When it suits you | [Run a drill](#the-drill) | the host is away for some minutes |
| After that | [Arm it](#arm-it) | from now on the host sleeps |

## Day 1: look at the reasons

```console
$ hostnap why
OBSERVE: will not switch anything off.

titan is on because it is in use.

Why it is on
  in use    test (4300) is running and is not in the configuration, so it counts as use.
            For 2 minutes. It counts for as long as it lasts.

Time without use    not yet; 30 minutes are needed
Next planned wake   02:30 tomorrow, for the backup window "nightly"
When all of this is over, the whole time without use has to pass.
```

`OBSERVE` in the first line means that hostnap only watches. Each reason has a word in front:

| Word | Meaning | How long it keeps the host on |
| --- | --- | --- |
| `in use` | Somebody uses the host or has asked for it. | As long as it lasts, and then the whole idle time |
| `not safe` | Data or the way to wake the host is at risk. | As long as it lasts; you get an alert after 4 hours |
| `working` | A backup or another task runs. | Until it is done; the idle time goes on meanwhile |
| `broken` | Something cannot be read or is set up wrongly. It is not use. | At most 1 hour, then hostnap tells you and passes over it |
| `checking` | A measurement has only begun. | Until the next look |

The **idle time** is how long nobody may have used the host before it sleeps, 30 minutes unless you
change it. It starts again after every use, every start and every restart of hostnap.

When the idle time has passed for the first time, you see this:

```console
$ hostnap why
OBSERVE: will not switch anything off.

titan is on, but it is not used. If hostnap were armed, titan would have been asleep
since 07:31.

Time without use    30 minutes of 30 minutes
Next planned wake   02:30 tomorrow, for the backup window "nightly"
```

hostnap now pretends that the host sleeps, until somebody uses it. So the report can tell how often
that would have been, and how often a sleep would have come at a bad time.

## Day 2 or 3: read the report

```console
$ hostnap report --days 1
In 1 day the host slept for 68 seconds in 1 sleep.
While hostnap only observed, it would have slept for 3 hours 29 minutes in 2 sleeps.
hostnap has records of 6 hours 7 minutes of this time.
1 sleep ended within 15 minutes because somebody needed the host. If that happens often,
"idle" in [host.sleep] is too short.

Where the time went
     3.5 h    57 %  on, would have slept
     2.6 h    42 %  on
       1 min   0 %  waking up
       1 min   0 %  asleep
       1 min   0 %  switching off
       1 min   0 %  going to sleep
     < 1 min   0 %  on or off, not known

What kept it on
     1.5 h    25 %  media was in use
     1.0 h    17 %  nothing: the time without use has to pass
       2 min   1 %  the traffic of nas was not measured yet
```

Between the two parts shown here, the report has one line for each day: its hours off, on and
unlogged, and what kept the host on that day. Unlogged is the time in which hostnap did not run,
or did not know whether the host was on.

Look at the last part first. What keeps your host on although nobody uses it?

- A guest that always has some traffic. Raise its `traffic_limit`. If the limit is below what the
  guest needs in its quietest time, the report suggests a better one. The usual limit is 64 KiB/s,
  counted in both directions together.
- A guest whose traffic never means use, such as monitoring: give it `role = "ignore"`.
- A guest that is not in the configuration: add it.
- Something that is broken: repair it. It costs an hour of every evening until then.

Then the third line. A sleep that ends after a few minutes saves little and is a nuisance. If that
happens often, make `idle` longer.

And one question that no report can answer: does anybody use the host without traffic? hostnap does
not look at processor load. A long calculation inside a `service` guest looks unused. Read
[what hostnap cannot see](safety.md#use-that-hostnap-cannot-see) before you arm it.

After a change:

```sh
sudo -u hostnap hostnap config check
sudo systemctl restart hostnapd
```

## The drill

A drill switches the host off and on once, while you watch. It proves three things that nobody can
know beforehand: that your guests shut down when they are asked, that hostnap can tell when the host
is off, and that the host comes back.

Choose a moment when nobody needs the host for a quarter of an hour. For the first drill, be near the
machine, in case it has to be switched on by hand.

```console
$ hostnap drill
A drill shows that titan can be switched off and comes back. This will happen:
  1.  hostnap waits until nobody uses titan, for at most 20 minutes.
  2.  It asks the guests that run now to shut down, one after the other (media, nas).
  3.  It shuts titan down and leaves it off for a minute.
  4.  It wakes titan and starts the same guests again.
With Wake-on-LAN this happens twice, because some network cards wake a machine only
once.
Everything on titan is out of reach meanwhile. Nothing is ever forced. If titan does
not come back, switch it on by hand.

Type the name of the host (titan) to go on: titan
The drill is under way. You may stop watching with Ctrl-C; it goes on without you.
Monday 2 March 2026
  07:33:30   ann started a drill: titan goes off and is woken again.
  07:33:30   titan would have slept for 2 minutes until now. Now it goes off for a drill.
  07:33:30   titan goes off for the drill that ann started.
  07:33:45   nas (4101) has shut down.
  07:34:00   media (4001) has shut down.
  07:34:00   titan was asked to shut down.
  07:34:46   titan is off after 76 seconds.
  07:35:50   The drill asked for the host: the second half of the drill
  07:35:54   The drill wakes titan: the second half of the drill
  07:37:21   titan is awake 87 seconds after it was called.
  07:37:21   The drill no longer needs the host.
  07:37:21   The drill passed: titan was off after 76 seconds and back with its guests
             87 seconds after it was switched on.

The drill passed. titan was off after 76 seconds and ready again 87 seconds after it was switched on.
"hostnap arm" lets hostnap switch titan off by itself.
```

These times are from the simulator. A big server can need several minutes to start. If yours needs
more than ten, raise `ready_timeout` in `[host.wake]`.

If the drill fails, hostnap says why, starts the guests again if it can, and stays unarmed:
[The drill fails](troubleshooting.md#the-drill-fails). After you change how the host is switched on, a
new drill is needed.

A passed drill is worth sharing: [add your hardware](hardware.md).

## Before you arm it

- Alerts reach you: set up `[notify]`, then `hostnap notify test`. See
  [Monitoring and alerts](monitoring.md#alerts).
- Nothing important is in the list "What goes dark" of `hostnap check`.
- Backup jobs that write to the host, or run on it at night, are moved into a
  [backup window](backups.md). A backup in Proxmox's own schedule does not wake the host.
- The firmware of the host is set to start again after a power failure, if you want that.
- The others in the house know how to wake it: a [wake front](wake-fronts.md) does it when they open the
  service, and `hostnap wake` does it by hand.

## Arm it

```console
$ hostnap arm
Until now hostnap only watches. Once it is armed, it switches titan off:
  -  After 30 minutes without use it asks the guests to shut down, and then titan.
  -  It wakes titan on demand, for its schedules and for backup windows.
  -  "hostnap why" always says what keeps it on, "hostnap pause" keeps it on, and
     "hostnap disarm" goes back to watching.

Type the name of the host (titan) to go on: titan
hostnap is armed. titan goes to sleep after 30 minutes without use, counted from now.
```

hostnap refuses this without a passed drill, and if the idle time has not passed at least once while it
was watching.

It also refuses this, and a drill, if it runs on the host itself or in one of its guests: it would go off
together with the host, and nobody would be left to wake it. If it cannot tell, it says what is missing.
Only if you are sure that your controller is another machine, add `--confirm-other-machine`.

## The life of a night

```mermaid
stateDiagram-v2
    direction LR
    awake: Awake
    draining: Guests shut down
    off: Machine shuts down
    asleep: Asleep
    waking: Waking up
    restoring: Guests start again
    awake --> draining: unused for the idle time
    draining --> off: every guest has stopped
    draining --> restoring: somebody needs the host,<br>or a guest does not stop
    restoring --> awake
    off --> asleep: proven off
    asleep --> waking: somebody asks, a set time,<br>or a backup window
    waking --> awake: host and guests are ready
```

Until the machine itself is told to shut down, any use stops the way to sleep, and the guests that
have stopped already are started again. After that hostnap waits until the machine is off and then
wakes it.

## Everyday commands

| You want | Command |
| --- | --- |
| to know why it is on or off | `hostnap why` |
| to wake it, and to know when it is ready | `hostnap wake --wait` |
| that it sleeps now | `hostnap sleep` |
| that it stays on for a job | `hostnap lease acquire 3h --reason "copy photos"` |
| that it stays on while you work on it | `hostnap pause 3h --reason "new disk"` |
| that it stays on until you say otherwise | `hostnap pause --until-resumed` |
| to end the pause | `hostnap resume` |
| that hostnap only watches again | `hostnap disarm` |
| to see what happened at night | `hostnap events --limit 50` |

A **lease** is a promise with an end. It keeps a host on that is on, ends by itself after 24 hours at
the latest, and does not wake a sleeping host. A **pause** is the same for the owner, 2 hours unless
you say more.

You can also keep the host on from the Proxmox web page, without any command: give a running guest the
tag `keep-awake`. While that guest runs, the host stays on.
