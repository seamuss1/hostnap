# Contract tests

hostnap starts backups on other machines through SSH and systemd, and `hostnap claim run` lives under
systemd or at a terminal. The unit tests play these parts with recordings and a simulator. The tests
here ask the real ones whether they still behave like that.

```sh
bash tests/contract/run.sh                                   # everything on Debian 13, 15 minutes
bash tests/contract/run.sh debian:12                         # or ubuntu:24.04
bash tests/contract/run.sh debian:13 check_remote.Answers    # a part, by its name for unittest
```

You need Docker and nothing else. The script starts two containers with systemd as their first process,
on a network of their own: `controller`, where hostnap runs, and `target`, which it logs in to. The key
for the login is made at that moment, and everything is deleted at the end. The containers are
privileged, because systemd needs that. No port is opened on your computer.

| File | What it proves |
| --- | --- |
| `check_remote.py` | What `RemoteHost` says about a command or service is what happened to it: it ended well, failed, was killed, was skipped, was busy, took too long, was stopped or refused to stop, left a child behind, was started twice, or the machine restarted or lost its power. Also with a login that is not root. |
| `check_connection.py` | A connection that fails is judged correctly: a wrong or unknown key of the machine, a refused login, nobody there, a machine that hangs. A start is cut off at more than a hundred moments, and each time hostnap finds out whether it arrived. Nothing runs twice. |
| `check_claim_run.py` | `hostnap claim run` with a real `hostnapd` gives the exit code and the signals on, and gives the card back only when the command is gone. hostnapd is restarted, killed and taken away meanwhile, the wrapper is stopped and killed, and the terminal is closed. |

Each scenario in `check_remote.py` also runs on the simulated machine of `hostnap.sim`, and both must
give the same answers, down to what `systemctl show` prints. Otherwise hostnap's other tests would prove
something about a systemd that does not exist. `KNOWN_DIFFERENCES` lists what the simulator still gets
wrong. Such a test is skipped and shows both answers. Once the simulator is repaired the test fails until
the entry is taken out.

## What was learned here

- A unit that waits for a service needs `Before=` and not `After=`. Both keep the service loaded, so that
  its outcome can be read, but with `After=` the unit queues behind a service that is just starting.
- With `SendSIGKILL=no` a command that ignores the request to stop is asked twice, for `TimeoutStopSec`
  each. Then its unit is `failed`, and the command works on in it. `TasksCurrent` shows that.
- `TasksCurrent` is `[not set]` for a unit without processes, and `0` for a moment before.
- `systemctl stop` on a unit that is only kept for its result also ends a child that was left behind.
- `systemctl start --wait` ends with 0 for a service that did not do its work: if `ExecCondition=` said no
  (`Result=exec-condition`, and a new invocation id), and if somebody stopped a service that is not a
  oneshot (`Result=success`, but `ExecMainCode=2`). It ends with 1 for a oneshot that somebody stopped,
  as for one that failed by itself, and only `ExecMainCode` tells the two apart. So hostnap asks how the main process ended.
- Our unit can fail while the service works on, and a later run of the service may be somebody else's.
  `InactiveExitTimestampMonotonic` of the service and `ExecMainExitTimestampMonotonic` of our unit tell
  the two apart. If systemd itself tries again (`Restart=on-failure`), `NRestarts` is not 0.
- systemd forgets a unit that was ended by `SIGTERM`. With `KillSignal=SIGUSR1` it is `failed` and kept.
- systemd takes one level of backslashes away from a name in `Before=`.
- systemd ends what a service leaves behind when its main process ends, unless its unit file says
  `KillMode=process`.
- OpenSSH 9.8 and later turns away everybody from an address that has failed to log in several times,
  for a while and without a reason. A refused login then looks like a broken connection.
- If a connection breaks after the first greeting, `ssh` says nothing that would tell whether the
  command had been sent. hostnap then has to look, and does.
- A terminal that goes away tells only the first process of its session, and not the program in front.
- Ctrl-Z stops only the group in front of the terminal. A command that does not read from the terminal
  has a group of its own, so the wrapper must not let itself be stopped then.
- A command in a group of its own that asks at `/dev/tty` is stopped by the kernel, and most signals wait
  until it goes on. So hostnap sends `SIGCONT` after a request to end.
- `signal.sigtimedwait` of Python gives back random numbers as a signal if the process was stopped until the
  time was over. `sigwaitinfo` with a timer does not.
- `systemctl stop` sends its signal to the wrapper and to the command, and the wrapper passes its own
  one on. With `KillMode=mixed` in the unit file the command gets it once.

## Outside these tests

The real Proxmox, a real BMC, and a target that is an LXC container. If a target shares its boot id with
other machines, as a container of Docker does, a restart looks to hostnap like a run that vanished. It is
then never taken for a success.
