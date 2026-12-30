# Troubleshooting

Begin with these three. They answer most questions:

```sh
hostnap why
hostnap events --limit 50
sudo -u hostnap hostnap check
```

If hostnap itself does not answer: `systemctl status hostnapd` and `journalctl -u hostnapd`.

- [It never sleeps](#it-never-sleeps)
- [It slept while I was using it](#it-slept-while-i-was-using-it)
- [It does not wake](#it-does-not-wake)
- [It wakes for no reason](#it-wakes-for-no-reason)
- [The drill fails](#the-drill-fails)
- [A guest does not shut down](#a-guest-does-not-shut-down)
- [The status says "not known"](#the-status-says-not-known)
- [hostnap arm is refused](#hostnap-arm-is-refused)
- [The service does not start](#the-service-does-not-start)
- [The command says that the service does not answer](#the-command-says-that-the-service-does-not-answer)
- [A backup is missing](#a-backup-is-missing)
- [No alert arrives](#no-alert-arrives)
- [Ask for help](#ask-for-help)

## It never sleeps

Does the status begin with `OBSERVE`? Then hostnap only watches, and that is right until you
[arm it](first-week.md#arm-it).

Otherwise `hostnap why` names what keeps the host on, and `hostnap report --days 7` what did so most of
the time.

| What it says | What to do |
| --- | --- |
| "is in use: it transfers 90 KiB/s, and its limit is 64 KiB/s", day and night | The guest always talks a little. Raise its `traffic_limit`, or give it `role = "ignore"` if its traffic never means use. |
| "is running and is not in the configuration" | Add the guest with a role, and restart hostnapd. |
| an `on_demand` guest is running | Shut it down when you have finished, or make it a `service`. |
| "keeps the host on" or "paused sleeping" | `hostnap lease list` shows who. `hostnap resume` ends a pause. |
| "A connection is open through the front" | Somebody has a page or a remote desktop open. The address is in the text. |
| "has a console open" | Close the console in the Proxmox web page. |
| "has just begun to measure the traffic", again and again | The guest restarts all the time. Look into its log. |
| "waits before it tries again" | [A guest does not shut down](#a-guest-does-not-shut-down) |
| `not safe` in front of it | The text says what is missing. Nothing overrules this. |
| `broken` in front of it | It keeps the host on for an hour. Then it is only reported. Repair it all the same. |

A short use every 20 minutes also keeps the host on for ever if `idle` is 30 minutes. In the report
that looks like "nothing: the time without use has to pass". Make `idle` shorter, or find out who it
is.

## It slept while I was using it

First, wake it: `hostnap wake --wait`. Then look why it went:

```sh
hostnap events --cause drain-started
```

hostnap sees network traffic, not work. The usual causes are:

- Less traffic than the limit. Reading over SSH or a quiet video call needs little. Lower
  `traffic_limit` for this guest, or make `idle` longer.
- A calculation without traffic. hostnap cannot see it. Give the guest `role = "on_demand"`, let the
  program take a lease, or write [a check](faq.md#can-hostnap-ask-a-program-of-mine-whether-the-host-is-busy).
- You worked on the host itself, not in a guest. Run `hostnap pause` before you do that.
- The guest has `role = "ignore"`. Then its traffic does not count.
- Somebody ran `hostnap sleep`. Then the events say "titan goes to sleep because ann asked for it".
  Behind `sudo` the name is always root. It skips the idle time, but never use that hostnap can see.

If hostnap switched the host off although `hostnap why` showed a use at that moment, that is a serious
bug. Please [tell us](#ask-for-help).

## It does not wake

```console
$ hostnap status
OBSERVE: will not switch anything off.

titan has not woken up yet. The last attempt to wake titan failed: titan did not switch on.
hostnap tries again soon.

Needs your attention
  !  titan did not wake up within 10 minutes. titan did not switch on. (since 07:13)
```

1. Switch it on by hand if you need it now. hostnap notices that and does nothing against it.
2. "did not switch on": the request does not reach it. `hostnap power check` shows whether the
   management controller answers. With Wake-on-LAN: [If it does not wake](power.md#if-it-does-not-wake).
3. It is on, but hostnap says that it is not ready: it needs longer than `ready_timeout`
   (10 minutes) to start, or its Proxmox API does not answer. Look at its screen.
4. "is on but not in its cluster": the machine runs, but the other members do not see it. Look at
   `pvecm status` there. hostnap leaves the host on meanwhile, because Proxmox starts no guest without
   a quorum.
5. Nothing asked for it. Look at `hostnap events --cause wake-started`. Automatic wakes have a
   limit: "The host has already been woken automatically 12 times within 24 hours". `hostnap wake`
   still works.

## It wakes for no reason

```sh
hostnap events --cause wake-started --limit 50
```

- "A client of the wake front": the text names the address that opened it. If it is no person,
  narrow `allow`, or see [what wakes](wake-fronts.md#what-wakes-the-host-and-what-does-not).
- The backup window or a schedule: that is what you have set up.
- There is no such line, but the host is on: something else has switched it on. `hostnap events`
  then says "was switched on, and not by hostnap". Look at `Wake-on` on the host: only `g` is right, see
  [Prepare the host](power.md#prepare-the-host). Also look for timers in the firmware.

## The drill fails

hostnap says at which step. It starts the guests again if it can, and stays unarmed. If an earlier drill had
passed, and this one ended before the host was to be switched off, the earlier one still counts.

```console
$ hostnap drill --confirm titan
The drill is under way. You may stop watching with Ctrl-C; it goes on without you.
Monday 2 March 2026
  07:01:00   ann started a drill: titan goes off and is woken again.
  07:01:00   titan goes off for the drill that ann started.
  07:01:15   nas (4101) has shut down.
  07:04:45 ! titan could not go to sleep: media (4001) did not shut down in time. Its
             guests are started again.
  07:04:45 ! The drill failed: media (4001) did not shut down in time.

The drill failed. media (4001) did not shut down in time.
hostnap will not switch titan off by itself. Repair the cause and run "hostnap drill" again. If titan is off now, wake it with "hostnap wake" or switch it on by hand.
```

| What it says | What to do |
| --- | --- |
| a guest "did not shut down in time" | [A guest does not shut down](#a-guest-does-not-shut-down) |
| the host "did not switch on" | [It does not wake](#it-does-not-wake) |
| the drill waits and then gives up | Somebody uses the host. `hostnap why` says who. |
| it cannot be seen that the host is off | `hostnap power check` while the host is off. The BMC or the plug must say "off". |
| the second round fails with Wake-on-LAN | The card forgets its setting: [step 3](power.md#prepare-the-host) |

## A guest does not shut down

hostnap asks the guest, waits for `stop_timeout` (3 minutes), and never forces it. Then it starts the
others again and waits: 5 minutes, 15, an hour, 4 hours.

Try the same in the Proxmox web page: the button "Shutdown", not "Stop". If that takes long or does
nothing:

- Windows waits for programs that ask whether to save, and for updates. Install the QEMU guest
  agent, and switch it on in the options of the guest.
- Linux without the guest agent must react to the power button (ACPI). Install `qemu-guest-agent`.
- A guest that waits for another one, for example with a network folder of a file server that has
  gone down before. Stop it first: a smaller `stop_order`.
- It only needs longer. Raise its `stop_timeout`, up to an hour.

```toml
[[host.guest]]
vmid = 4001
name = "media"
stop_order = 10
stop_timeout = "10m"
```

## The status says "not known"

```console
$ hostnap why
OBSERVE: will not switch anything off.

It is not known whether titan is on. The host is silent on the network, but nothing
confirms that it is off.

What speaks against sleeping
  not safe  hostnap cannot see which guests run on titan, so it could not shut titan
            down properly. Could not read the state of titan: 192.0.2.10:8006 could not
            pass the request on (595 No route to host).
            For 10 minutes. It counts for as long as it lasts.
  not safe  titan would not wake again: The BMC did not open an IPMI session, and no
            ping came back from it. Check its network connection and address. If it
            never answers pings, check the user and the password too.
            For 7 minutes. It counts for as long as it lasts.
```

hostnap has no proof that the host is on, and none that it is off. It switches nothing off meanwhile.
`hostnap wake` still sends the request to switch on, which does no harm to a host that is on.

- Look at the network first: a cable, a switch, a changed address.
- `hostnap power check` asks every source once and says what each answers.
- "The signals contradict each other" means that one says on and another says off. If the BMC says
  "off" while the host runs, restart the BMC or update its firmware, and run a new drill.
- If only Wake-on-LAN is there and nothing measures the power, hostnap cannot tell why the host is
  silent when it was not hostnap that switched it off. Switch the host on once, or add
  [a watt meter](power.md#a-watt-meter-as-witness).

## hostnap arm is refused

```console
$ hostnap arm --confirm titan
hostnap is armed only after a drill has passed: nobody has seen yet that titan goes off
and comes back.
Run "hostnap drill".
```

Two things are needed: a passed drill with the present power settings, and an idle time that has passed
at least once while hostnap was watching. `hostnap why` shows how far the idle time is.

"runs on titan" or "could not be checked fully" in the answer means that hostnap is on the very
machine that it is to switch off, or cannot rule that out. There nobody would be left to wake it. A drill
is refused for the same reason. [Move it to another machine](install.md). If the host is off just now,
wake it and try again: only
a host that is on can be compared. If hostnap cannot tell even then, and you are sure that it is on another
machine, add `--confirm-other-machine`.

## The service does not start

```sh
systemctl status hostnapd
sudo -u hostnap hostnapd --check
```

| What you see | What it means |
| --- | --- |
| `skipped because of an unmet condition check` | There is no configuration yet. Run `sudo hostnap setup`. |
| `status=2` | hostnapd refused to start, and the lines above it say why: a mistake in the configuration, a file that it may not or should not read, another hostnapd that runs already, or a socket that it cannot make. |
| `status=226/NAMESPACE` | In a container without nesting: [In a container](install.md#in-a-container-on-proxmox) |

After `status=2` hostnapd tries again about once a minute. So a start by hand is not needed once the reason
is gone, and a file that comes late, for example after a power failure, is no trouble.
`sudo systemctl stop hostnapd` ends these tries as well.

If the service runs, but says that it cannot write to its disk, look at `state_dir`:
[Another place for the records](configuration.md#another-place-for-the-records).

## The command says that the service does not answer

```console
$ hostnap status
The hostnap service does not answer.
If it was just started or restarted, try again in a moment. Otherwise start it with
"systemctl start hostnapd"; "journalctl -u hostnapd" shows why it stopped.
```

A script sees the same in the exit code, which is 3. With `--json` the output is then
`{"error": {...}}` and not a status, so look at the exit code first.

If it says that you may not use the socket, put `sudo` in front, or join the group `hostnap` and log in
again.

## A backup is missing

`hostnap backup history` says what each job ended with.

- "no new backup in the storage": Proxmox said OK, but there is no file. Look at the storage and at
  the log of the task in Proxmox.
- a job "waits": the text says for what. Jobs with the same `slot` run one after another.
- the window did not open: look at `hostnap events --cause window-missed`. The controller was off,
  its clock was not set, or the window was new and its time had just passed when hostnapd started.
- the target "refuses the login" or breaks the connection, although nothing has changed: newer versions
  of OpenSSH (since 9.8, as in Debian 13) turn an address away for a while after a few failed logins. Repair
  the login, then wait some minutes before you try again.
- a service "was stopped before it was done, or it gave systemd no exit status": a unit with
  `Type=forking` can end without a main process. See [what such a service needs](backups.md#commands-and-services-over-ssh).
- the job runs twice: a timer on the target or a job in Proxmox starts it as well.
  `hostnap check` names both.

## No alert arrives

`hostnap notify test` sends one now and says what went wrong. For a program of your own, try it as the
service would:

```sh
echo '{"subject": "test", "text": "test"}' | sudo -u hostnap /usr/local/lib/hostnap/notify
```

The service may write only where the user `hostnap` may, never to `/usr`, `/boot`, `/etc` or a home folder,
and it has a `/tmp` of its own. `sudo` does not work in it. If your program needs more,
`systemctl edit hostnapd` can allow it.

## Ask for help

```sh
sudo hostnap support-bundle
```

This collects what a report needs into one file: the checks, the settings, the state and the last
events. Names and addresses are replaced and secrets are never in it. It shows you the list first and
sends nothing. Please read it before you pass it on: a name in an unusual place can slip through. Then
[open an issue](https://github.com/seamuss1/hostnap/issues).
