# How hostnap is built

hostnap runs on a small always-on machine (the **controller**) and looks after one big
Proxmox VE machine (the **host**). It shuts the host down in an orderly way when nobody uses
it, wakes it on demand or on a schedule, runs backups in a bounded window and lends out its
GPUs with claims that expire.

This file is the contract between the modules. Behaviour described here is tested; if code
and this file disagree, one of them is a bug.

## 1. Promises

1. hostnap never forces a guest or the host off, never cuts power, never changes quorum votes.
2. It never switches anything off until the owner has run a drill and armed it.
3. It always says why the host is awake, in one sentence per reason.
4. Only use and real danger keep the host awake without limit. Anything broken is reported and
   stops counting after a bounded time.
5. A crash or power cut at any instruction, of the controller or the host or both, needs no
   person afterwards. The host ends asleep, or awake with its guests running. Where nothing can
   measure its power, hostnap says "unknown" of a host that a power cut left off;
   whoever asks for it still wakes it.
6. A backup is recorded as done only on evidence, is never started twice, and is never cut off
   by a shutdown hostnap started. One exception follows from promise 4: a job whose machine has not
   answered for an hour no longer keeps the host on. The owner gets an alert.
7. Nothing is installed on the host. There is no telemetry and no call to the internet.

## 2. Shape

One process, `hostnapd`, Python 3.11 or newer, standard library only, unprivileged user.

```
            CLI (unix socket)   HTTP API (optional, token)   wake fronts (TCP, HTTP, WoL)
                     \                 |                       /
                      \   write demands, leases, claims       /   read the last Snapshot
                       v               v                     v
                     +-------------------------------------------+
                     |                 Store (SQLite)            |
                     +-------------------------------------------+
                                       ^  journal, ledger, events
                                       |
                              Engine.tick(), one thread
                    observe -> find blockers -> advance ONE step -> save
                        |            |                 |
                    PveClient   probes, claims,    power driver, PveClient,
                    PowerPanel  backup window      BackupRunner
```

Rules that keep it simple:

- One authority. Only the engine thread changes the host or its guests. Everything else
  writes a row and calls `engine.nudge()`.
- No waiting inside a tick. A tick observes, takes at most one step, saves and returns the
  seconds until the next one (5 while something is in progress, 60 otherwise). Waiting is a
  state in the store with a deadline, not a `sleep`.
- Intent, effect, evidence. Before an effect its intent is committed; after it, only an
  observation moves the state on. Every effect may be repeated or is looked up before it is
  repeated. So there is no recovery code: after a crash the engine simply continues.
- Every check runs on every tick and reports all its findings. Nothing short-circuits, so
  several faults are waited out together and `why` shows everything. The one exception: while the host
  drains, somebody who wants it is served before any check is asked.
- The whole tick is guarded. An exception anywhere becomes a fault with a key, is counted
  and alerts. It never ends the process and never hides the reason of an earlier failure.
- Side effects only through ports (`ports.py`): clock, transport, processes, network,
  store. The simulator replaces the ports and nothing else. `tests/test_architecture.py` forbids
  everything else to reach outside the process: `time`, `socket`, `subprocess`, `os`, files, the
  wall clock of `datetime`. The adapters that may do so are listed there, each with what it needs:
  `system.py`, `store.py`, `config.py`, the edges of the program (`fronts/`, `api.py`, `client.py`,
  `claim_run.py`, `daemon.py`, `cli.py`, `setup.py`, `doctor.py`, `web/page.py`) and the simulator.

### The process

`hostnapd` has one thread for the engine, one for each power source, one for the alerts, and those of
the fronts and the API. The main thread watches them. If one ends, or a tick takes longer than all its
time limits together, the daemon ends and systemd starts it anew: nothing is lost, because everything is
in the journal. A stop waits up to 45 s for the present step and changes nothing on the host.

| Exit code of `hostnapd` | Meaning | What systemd does |
| --- | --- | --- |
| 0 | it was asked to stop | nothing |
| 1 | a failure | starts it again after 10 s |
| 2 | refused: the configuration, a file it names, another hostnapd | tries again about once a minute (`hostnapd-retry.timer`) |

There is no limit on the number of starts, because while the host sleeps nothing else would wake it. A
lock file beside the database makes sure that only one hostnapd uses it. After every tick the daemon
writes `hostnap.prom` into its runtime directory (`/run/hostnap`), for a monitor outside: when a look at
the host last succeeded, whether the host is off on purpose, open alerts and the next wake. A tick that
fails does not count as a look.

## 3. Modules

| Module | Owns |
| --- | --- |
| `model.py` | shared plain data |
| `ports.py` | protocols for everything outside the process |
| `config.py` | TOML to frozen dataclasses; every error names the setting; unknown keys refused |
| `schedule.py` | daily/weekly times and windows in a time zone, correct over clock changes |
| `store.py` | SQLite, schema and migrations, journal, ledger, events, crash safety |
| `pve.py` | Proxmox API client: token, fingerprint or CA pin, typed answers |
| `system.py` | real ports: clock, processes, ping, TCP, HTTPS with pinning |
| `power/` | IPMI, Redfish, Wake-on-LAN, command; watt meter; `panel.py` combines them |
| `parts.py` | what the engine and its parts (probes, claims, backup window, fronts, answering) say to each other |
| `probes.py` | blockers from guests, traffic, tasks, cluster, custom commands |
| `holds.py` | demands, leases, the operator's pause |
| `claims.py`, `claim_run.py` | GPU claims, and the command that holds one while a program runs |
| `backup.py` | the backup window; `remote.py` runs commands over SSH as transient units |
| `idle_stop.py` | on-demand guests that have fallen idle are asked to shut down |
| `cluster.py` | the cluster watch: a sleeping host wakes when its vote would bring the quorum back, and the owner is told when it would not |
| `hooks.py` | the owner's own programs at four fixed moments; the engine and its parts share one runner: one program runs in a tick, its exit is its verdict |
| `engine.py` | the state machine, idle clock, drill, observe mode |
| `alerts.py` | which events tell a person, and the notification command or webhook |
| `fronts/` | TCP, HTTP and Wake-on-LAN listeners |
| `answer/` | answering for the addresses of sleeping machines: a claim per address with a finite lease, given back before the owner comes on |
| `api.py`, `client.py`, `web/` | HTTP API and its client, metrics, read-only status page |
| `wiring.py` | builds everything from a `Config` and a set of ports; shared with the simulator |
| `daemon.py` | threads, signals, systemd notify and watchdog |
| `cli.py`, `render.py`, `setup.py`, `doctor.py` | the `hostnap` command, its output, guided setup, preflight checks |
| `sim/` | simulated host, cluster, BMC, plug, SSH target; crash and fault injection; demo |

## 4. The state machine

Phases are in `model.Phase`. The journal is one row (`operation`) holding: id, phase, step,
cause, started, deadline, the guests that ran before the drain, the host's boot baseline
(`boot_time`, and `boot_id` if SSH is configured), times of intents and of requests sent,
attempt count, last error, and `drill`.

| Phase | Each tick | Leaves to |
| --- | --- | --- |
| `unknown` | observe | `awake` when the API answers; `asleep` on proven Off; nothing is switched meanwhile, but a demand may still wake (a power-on is harmless) |
| `awake` | find blockers, run the idle clock, serve claims and the backup window | `draining`; `restoring` if a guest that ran before the last drain is still missing; `asleep` if somebody else switched it off |
| `draining` | re-check demand, holds, use and jobs; stop the next guest or check the one being stopped | `restoring` on any blocker or a guest that did not stop; `powering_off` when every guest says itself it is stopped |
| `powering_off` | send the request once if not known sent; read power | `asleep` on Off; `restoring` if a later boot is proven or the request is proven lost |
| `asleep` | look for demand and schedule; notice an outside power-on | `waking`; `awake` (cause `external`) |
| `waking` | power on if Off, wait for ready, start missing guests | `awake`; stays with backoff while a demand lives, else `asleep`/`unknown` with the failure latched |
| `restoring` | start the guests that ran before the drain, confirm each | `awake` |

From every phase in which the host should be on, one that for 3 minutes neither answers nor shows
whether it has power goes to `unknown`. Hosts without a power sensor end there after a power cut.

Details that must hold:

1. Demand cancels a drain until the power-off request is committed. After that it waits for
   Off and then wakes. A request committed but not known sent is re-examined: if the same boot
   still runs normally 10 minutes after the request that arrived, or after the first one if none is
   known to have arrived, it was lost. A later request that fails says nothing about an earlier one. If
   hostnap ended before it knew how its request went, that is no failure of the host.
2. Off after `powering_off` is a finished sleep, however late it comes and even if the
   controller was restarted meanwhile. It is never turned into a wake.
3. A failed read while waiting is no news. It is not Off, not an error, and not the end of
   the wait.
4. Boot baseline. Before the drain the host's boot time is read from the node's own uptime.
   If it cannot be read there is no drain. A boot that began after the request settles it. Two
   boot times within 30 s are the same boot; `boot_id` decides when present on both sides.
5. Guests are stopped one at a time, in ascending `stop_order` (on-demand guests are not
   running at this point, otherwise they block), with `forceStop=0`. "Stopped" is what the
   guest's own `status/current` says. The cluster-wide list is never evidence.
6. A failed drain backs off: 5, 15, 60, then 240 minutes, counted until a sleep completes
   or the guest set changes. Every sleep that came to nothing counts, unless somebody wanted the
   host. A clear failure is an alert at once and names the guest; a job, a danger, a guest that somebody
   started again or a reboot is one from the third time in a row.
7. Restoring starts only guests from the journal's list that have role `service` or
   `ignore` and are not running.
8. After a wake Proxmox's own autostart gets `autostart_grace_s`; then guests that ran
   before the drain and are still stopped are started.
9. Ready is one definition everywhere: the node API answers with an uptime, the boot is
   newer than the wake, and in a cluster the node is quorate. If the time for a wake, for a guest to stop
   or for guests to start again ran out while hostnap itself was away, some is given once more before it
   counts as failed. A power source that has not been read since the start of hostnap is no news either:
   a drain that hostnap finds then goes on as soon as the first answers are there, and is given up at its
   deadline if they never come.
10. On but not joined (API answers, no quorum) is shown as such and alerts after 10 min. The host
    stays on meanwhile: its guests run, and none of them could be started again.
11. A full idle interval follows every wake, boot, controller start, pause end and failure
    of the clock. The idle clock is monotonic and lives in memory on purpose.
12. Arming: `observe` mode runs everything up to the first effect and records "would have
    slept", then a virtual sleep until the next use, for the report. `arm` is refused without a
    passed drill for the present power configuration and one completed countdown. A drill waits at
    most 20 minutes for a free host. Its own demand ends when the host is back, also if it failed.
    From the moment in which a drill decides to switch the host off, only its own result counts; one
    that ends before that leaves the proof of an earlier drill as it was.
    `Engine.refusal('drill' | 'arm')` answers beforehand what the engine would refuse, and why.
13. At most 6 sleeps in 24 h; then stay awake and alert once.
14. No sleep if the next scheduled wake is nearer than 20 minutes.
15. `disarm` during a drain cancels it like a demand, and stops a drill until the host has been
    asked to shut down. After that the drill goes on, because its second half wakes the host.
16. Not from the host itself. The API refuses drill and arm if hostnap runs on the host it would
    switch off, or in one of its guests. If that is only in doubt, the owner can overrule it with
    `--confirm-other-machine`. A host that is measured to be off while hostnap runs is another machine;
    one that is only presumed off proves nothing.

### Blockers

`Kind` decides: `in_use` and `unsafe` reset the idle clock and are never overruled; `job`
delays without resetting; `fault` resets until it has been seen for `fault_tolerance_s` (1 h),
then is reported and passed over. A failure that no more than two looks in a row have found (less than
3 minutes) only delays: no sleep begins in a tick that finds it, but the idle clock goes on. A fault's
clock restarts after 10 minutes without a sighting, and a tolerated fault stays tolerated over a sleep
until no check has found it for 10 minutes. A finding marked `settling` is a measurement that has only
begun: it holds the host, and cancels nothing.

| Finding | Kind |
| --- | --- |
| live demand, lease, pause, claim, open wake-front connection | in_use |
| running guest with role `on_demand`, or not in the configuration | in_use |
| `service` guest above its traffic limit; first or stale sample | in_use (`settling` for a sample not yet usable) |
| Proxmox tag `keep-awake` on a running guest | in_use |
| backup attempt that is running or not known to have ended | job |
| running Proxmox task on the host (backup, migration, clone...); console and shell tasks | job; in_use |
| custom check says busy | as configured: in_use, job or unsafe |
| the guests or the running tasks cannot be seen in this look; power state unknown; no proven wake; the way to wake it cannot be read; cluster would lose quorum; HA resources on the host; a guest frozen for more than 60 s | unsafe |
| a custom check of the kind `unsafe` that fails or gives no answer | unsafe |
| any read or probe that failed; guest lock without a task (a job for its first 60 s); configuration drift; a guest that restarts too often to be measured; the host is not in a quorate cluster itself | fault |

The owner's custom checks do not run while guests are started again, and while they are stopped a check
that fails counts for nothing, because it may ask a guest that has just been stopped. "No proven wake"
blocks in armed mode only; in observe mode it would keep the first "would have slept" from ever being
recorded.

Every blocker has a stable key and one sentence. An alert goes out when the host has been awake
4 hours for anything but use, and once for a lease or claim that has kept it on alone for 12 h (the
guest that a claim is for counts as part of the claim).

## 5. Store

SQLite in `/var/lib/hostnap/hostnap.sqlite3`, WAL, `synchronous=FULL`, foreign keys on. One
writer at a time through `with store.tx() as tx:` (`BEGIN IMMEDIATE`); state and its event are
committed together. Unreadable or corrupt: the file is set aside with a time stamp, a new one
starts in phase `unknown`, mode falls back to `observe`, one alert is sent, waking still works.
Damaged details of a single event or fault are read as empty, and that is said once.

```
meta(key PRIMARY KEY, value JSON)                       -- mode, operation, drill, schedule marks
demands(id, source, reason, created, expires, state, note)
leases(id, owner, reason, created, expires, kind)       -- kind: lease | pause
claims(id, op_id UNIQUE, gpus JSON, owner, reason, priority, guest, created, expires, ttl,
       state, note)
faults(key PRIMARY KEY, reason, first_seen, last_seen, tolerated_at, detail JSON)
windows(id, name, local_date, opened, lease_until, hard_stop, state, result, UNIQUE(name, local_date))
attempts(id, window_id, job, state, handle JSON, intent_at, started_at, ended_at, seen_at,
         seen, outcome, proof, note)
events(seq INTEGER PRIMARY KEY, at, cause, text, detail JSON)
samples(at, state, reason_key)                          -- one row per change, for the report
runs(began, last)                                       -- one row per stretch hostnapd ran; the time
                                                           between two runs is unlogged
```

Times are wall clock. Every load rejects non-finite numbers, and clamps an end that lies
further ahead than its maximum length. If the wall clock jumps more than 5 s against the
monotonic clock within one controller boot, saved deadlines move with it. Times from before that boot
were right and stay, except those of a fault that was found again since: it must not become older by a
time in which nobody looked. Schedules pause until the clock is synchronised; demands work at once.

Events are read by many: in the status, the journal of systemd, alerts and what a webhook gets. So no
event, neither in its text nor in its details, contains the id of a demand, lease or claim, which would
entitle every reader to end it. A claim is named by its owner.

## 6. Power

`PowerPanel.read()` combines sources into one `Power` with a reason:

1. authenticated node API answer: `on`;
2. two witnesses contradict each other: `unknown`, reason `disagree`;
3. BMC on, watts above the upper threshold, ping or API port open: `on`;
4. a **proven** BMC or meter says off, and every network probe ran and was silent, twice at
   least 10 s apart: `off`;
5. otherwise `unknown`.

Proven means a drill saw that source report both states truthfully. Hosts with Wake-on-LAN only
may use `presumed_off`: hostnap's own shutdown was accepted and 180 s of silence followed. It
counts as Off for the state machine and is labelled in the status.

Drivers can only read, turn on, and ask for a soft off. Hard off, reset, cycle and switching a
plug do not exist in the code. The default shutdown path is the Proxmox API; `soft_off = "bmc"`
uses the BMC. Secrets come from files with mode 0600, reach child processes through the
environment, and never appear in arguments, logs, events or errors.

## 7. Demands, leases, claims

- A **demand** wakes the host and lasts until ready plus `linger_s` (15 min) or its expiry. It counts
  as met only by a host that is on and stays on, never by one that is just going off. One
  function, `holds.demand()`, serves CLI, API, schedule, backup and fronts, with one set of
  guards: joining, cooldown, an optional quiet time after an idle sleep, and a budget of automatic
  wakes (12 a day). Explicit ones are exempt from all but joining.
  *Explicit* are the CLI, the API, schedules, backup windows and claims; packets and connections
  are not. Only a request that a person makes at this moment skips the pause after a failed wake.
  A machine that joins a wake which has already failed shares its failure and ends with it.
- A **lease** keeps an awake host on, 1 minute to 24 hours. Many may live side by side. Expiry
  is decided on every read, not by a cleaner. Renew and release need the lease id. Renew only
  extends. A **pause** is the operator's; leases never touch it. A pause has a default end of
  2 h, or none with `--until-resumed`, which reminds daily.
- A lease taken while the host drains cancels the drain, or is told "too late, going off".
- A **claim** is one row: cards, owner, end, optional guest, optional wake. States:
  `queued -> preparing -> granted -> released | expired | failed`. `preparing` wakes the host,
  checks that no other claim or running guest has the card, optionally shuts down guests tagged
  as reclaimable (never forced), optionally starts the claim's guest. The end counts from
  `granted`. The caller gets an id at once and polls, or waits. `op_id` makes a retry safe.
  A lost caller costs at most the TTL. Priority orders the queue; it never evicts a holder. A
  waiting claim reserves all its cards against those behind it, or one that needs two could wait for
  ever. Until it is granted it ends after `wait_s` (1 h). The answer to a release says what became
  of each piece the claim held, and `hostnap claim release` exits non-zero when one is unconfirmed.
- Several live claims may be for one guest, each with some of its cards. The first starts it, with
  the hooks and the memory check of one start, and the others are granted once it runs. A guest
  takes all its cards when it starts, so a claim is also prepared for those it does not name: it
  waits while a claim ahead for a different guest, or for none, has one of them, and it asks their
  holders to stop. The other way round, a claim waits for a card that the guest of a claim ahead is
  about to take. "Ahead" is one order for all claims: granted, then those that have asked their
  guest to start, then the queue. So no two claims wait for each other.
- A wake front whose guest needs a card that another guest holds can claim it, when its `claim` sets
  a time. One claim per demand, in the name of the front. The claim stops the holder and starts the
  guest, and the front asks for nothing while the claim works. A claim that has not got its cards
  when the demand ends is released.
- An on-demand guest that a claim started is asked to shut down once the claim has ended and the
  guest has been quiet for 5 minutes, unless another claim is for it. With several claims this is
  after the last one, whichever of them started it. A claim for the guest that itself waits for a
  claim on another of its cards does not count, because that one waits for the guest to stop. If
  somebody else has started it anew meanwhile, it is left alone. Guests that gave up a card are
  started again when no live claim wants it and the guest of none uses it. Both are tried again for a
  day and then left to the owner, who gets an alert at the first failure and one at the end. No guest
  is ever forced, and none is shut down in observe mode. A card held by a guest that is not tagged as reclaimable fails the claim at once and names the guest.
- If the host goes off while a claim waits, it is woken again, as an automatic wake: cooldown and
  budget apply. Before the wake, a claim is refused when another owner's granted claim runs past
  this claim's `wait_s`: the queue cannot serve it inside its wait, so no power is spent on it.
  A granted claim is not prepared again after a reboot of the host; it keeps its end.
- Ids of demands, leases and claims entitle to end them. Whoever has only the `read` right
  sees owner, reason and end, never the id of a lease or claim.
- hostnap cannot police processes inside a guest. `hostnap claim run` wraps a command, renews
  while it runs, and stops it before the claim ends if renewing fails.

## 8. Backup window

A window has a schedule and jobs. Opening it stores window and jobs in one transaction (unique
per name and local date), then demands a wake. It holds the host by a lease that ends one hour
after the last movement and never later than its hard stop. It never shuts anything down.

**Movement** is that an attempt starts, is seen running, or ends. Waiting behind work that goes on
counts as movement as well, until the start deadline and the hard stop. Waiting for anything else, such
as a target that is silent or a service that somebody else has started, does not.

Attempt states: `waiting -> starting -> running -> stopping -> ok | failed | skipped | lost`.
`lost` means the window stopped waiting; the handle stays watched and keeps the host on while
the target says it runs (or 1 h if the target cannot be asked). Lost after one lease: a run whose
target has not answered for an hour is given up, so that the next job gets its slot. What becomes known
of it later is recorded, but does not change the result of the window. If the host goes off, or out of
sight, while jobs still wait, it is woken for them once more. The occurrence of a window that had
begun before hostnap knew the window is not opened but reported: its jobs may be running. If the owner
then moves the window to a later time of that day, it opens. A window that did open is the only one of its
day, whatever becomes of its time.

| Kind | Start | Look up after a lost reply | Outcome |
| --- | --- | --- | --- |
| `vzdump` | API, one task per guest | task list: this guest, this token, since the intent | task `OK`, and a new volume in the storage |
| `command` | SSH: transient systemd unit named after the attempt, kept after exit | does the unit exist | its kept exit status; optional `verify` |
| `unit` | the same, wrapping a named unit | same | same |

Jobs run one after another by default (`slot`). A broken job never stops the others. A job that ended
badly for a reason that may pass can run again (`retries`): a new attempt with a name of its own, the
first failure kept on record, each wait twice the last, and none past the start deadline. A guest that
is not running is not dumped while Proxmox may still start it after a boot (`autostart_grace_s`, or
its `startall` task): it cannot start a guest that is being saved, and the guest would stay down.

## 9. Wake fronts

Permanent listeners on the controller; clients are pointed at them for good. Each names a
target, an optional guest to start, a readiness check, an allow-list and a wake rule. Unknown
requests are passive: they are answered "asleep" and never wake. Health checks, HEAD, prefetch,
assets, polls and requests from other sites' pages are passive, awake or asleep. While the host is
awake, any other request of the service's own site counts as use once it has been open for longer
than a poll (90 s). TCP fronts
hold the connection, wake, connect when ready, replay the bytes read and copy. HTTP fronts show
a 503 starting page that polls a passive status address, or hold the request and forward it
once. A held request that asked for an event stream is answered at once with a 200 and kept alive
by comments while the host wakes, then carries the service's stream; a failure is said in the
stream, never as a second status line. An `[[answer.address]]` names the address of a sleeping
machine that a front targets. While its owner is proven off, the controller claims the address on
its claim interface, after the probes of RFC 5227 and under a lease of finite length that it
renews, and gives it back before the owner comes on. Answering never keeps the host on: a broken
answerer is an event, not a reason to stay awake.

## 10. API and CLI

Unix socket `/run/hostnap/api.sock` (group `hostnap`, all rights), and optionally TCP with bearer
tokens stored as SHA-256, each with rights out of `read`, `wake`, `lease`, `claim`, `operate`.
JSON in and out, under `/v1`. Requests with an `Origin` header are refused unless they only read.
`GET /metrics` and `GET /` (read-only page) need `read`. Only as long as no token is configured, a
client on loopback may read these two without one, unless a header shows that it is a proxy. A browser
cannot send a bearer token, so `GET /` also takes the token as the password of a Basic login.
`GET /healthz` needs nothing and says only whether the engine still ticks.

| Request | Right | Body, all in seconds and names of the configuration |
| --- | --- | --- |
| `GET /v1/status` | read | phase, mode, step, reasons, idle countdown, next wake, power with its sources, guests, fronts, claims, open alerts, versions |
| `GET /v1/events?after=&limit=&cause=` | read | oldest first, `next` for the following page |
| `GET /v1/report?days=` | read | hours by phase, sleeps, reasons that kept it awake, one row per local day with its off, on and unlogged hours, suggested traffic limits |
| `GET /v1/config` | read | every setting with its value and origin, secrets hidden |
| `POST /v1/wake` | wake | `reason`, `for_s?`, `person?` |
| `GET /v1/demands/<id>` | wake | how the wake went |
| `POST /v1/sleep`, `/v1/resume`, `/v1/disarm`, `/v1/notify/test` | operate | - |
| `POST /v1/pause` | operate | `reason`, `for_s?` or `until_resumed` |
| `POST /v1/drill`, `/v1/arm` | operate | `confirm`: the host's name, `other_machine?` |
| `GET /v1/leases`, `POST /v1/leases` | read, lease | `owner`, `reason`, `for_s` |
| `POST /v1/leases/<id>/renew`, `DELETE /v1/leases/<id>` | lease | `for_s` |
| `GET /v1/claims`, `POST /v1/claims` | read, claim | `gpus`, `owner`, `reason`, `ttl_s`, `wait_s?`, `priority?`, `guest?`, `wake?`, `op_id` |
| `GET /v1/claims/<id>?wait_s=` | claim | answers when the state changes, at the latest after 50 s |
| `POST /v1/claims/<id>/renew`, `DELETE /v1/claims/<id>` | claim | `ttl_s` |
| `GET /v1/backup/windows?limit=`, `POST /v1/backup/run` | read, operate | `window`, `jobs?` |

An error is `{"error": {"code", "message", "hint"}}`: 400 wrong use, 401 no or unknown token, 403
right missing, 404, 405, 409 refused, 413, 503 hostnap itself cannot at the moment. With the code `busy`
too many ask at once: nothing was done, and `Retry-After` says when to ask again. `client.py` is the
one client; the command line and `claim run` use it and nothing else.

```
hostnap setup | check | power check          hostnap wake | sleep | pause | resume
hostnap status | why | events | report       hostnap lease acquire|renew|release|list
hostnap drill | arm | disarm                 hostnap claim acquire|renew|release|list|run
hostnap backup status|run|history            hostnap config check|show
hostnap notify test                          hostnap simulate | support-bundle
```

Every command that asks the daemon takes `--server` (a socket or an address) and `--token-file`, or
`HOSTNAP_SERVER` and `HOSTNAP_TOKEN_FILE`: `claim run` is made for the guest that has the
card. `hostnap drill` and `hostnap arm` ask for the name of the host, or take `--confirm`, and know
`--confirm-other-machine` (section 4, detail 16). `hostnap setup --answers FILE` asks nothing.

Exit codes: 0 done, 1 failed or not confirmed, 2 refused or wrong use, 3 daemon not reachable, 130 ended
with Ctrl-C. `claim run` ends with the code of the command it ran. `--json` prints exactly one JSON
document.

## 11. Simulator and tests

`hostnap.sim` models a truth (machine, guests, tasks, cluster, storage, SSH targets with a
systemd model) and gives each interface its own view of it, which can be wrong. The real client
code talks to it, in process with a fake clock or over real sockets.

After every simulated tick these must hold: no guest or host is forced; no power-off while a
run on a reachable target is active or a person uses the host; no demand counts as met while the host
goes off at hostnap's request; nothing `ok` that the model does not know as finished; no attempt or
start twice; every wait has a deadline; status tells the truth; no event names the id of a hold. After
every fault is removed: asleep, or awake with its guests, inside the stated bound, and the next day is
ordinary. After a power cut that bound is 15 minutes from the return of the power: the longest wait is
that for a shutdown request that never arrived. Where no instrument has been proven, `unknown` is all
that can be said of a host that the power cut left off.

`sim/lab.py` puts one whole hostnap, wired as in the daemon, into such a world and checks this after
every tick. As in the daemon, the first tick of a process comes before any power source has been read.

Every change of the world and every commit of the store is a numbered side effect
(`sim/crash.py`), and a cut can end the process, take the host, or both.
`test_crashes_counting.py` shows with a witness inside the world that none escapes the numbering. Only
what the store does to its files between two commits has no number (creating them, setting a damaged
one aside, copying the memory back); `test_store.py` cuts there.

Layers: unit tests per module; whole days in the simulator (`test_days.py`); a crash before, after
and in the middle of every side effect (`test_crashes*.py` for each thing that hostnap does, one by one;
`test_days_crash.py` for a day of the whole program; and one file each for engine and backup window);
seeded random mornings with one to three faults that nobody repairs by hand (`test_random.py`) and wilder
days with an owner (`test_days_random.py`); contract tests
against real systemd; and an
acceptance test that installs the built package in clean Debian 12 and 13 containers with
systemd and runs sleep, wake, backup and claims against a simulated cluster over the network.
