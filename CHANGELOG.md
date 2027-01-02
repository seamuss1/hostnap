# Changelog

All changes that somebody who uses hostnap can notice. The numbers follow
[Semantic Versioning](https://semver.org/): before 1.0.0, the second number changes when a
configuration or a script needs a change, and the entry says what to do.

## Unreleased

- Several claims can share one guest, each with some of its cards. Before, a claim for a guest had to
  name all of its cards. The guest starts once and is asked to shut down after the last claim.
- `quiet` in `[host.wake]` holds back automatic wakes for a time after the host went to sleep unused.
  The default is 0, which changes nothing.
- A wake front says that its guest has to wait for a graphics card before anybody asks for it. Before, it
  said "asleep" although another guest held the card. A front with `claim` still offers the wake.
- An event stream that the service breaks off ends with an error event and `data: [DONE]`, also when the
  front only passes it on. The error event has `"type": "upstream_error"`.
- The controller does not answer for a stopped guest whose network card it heard in the last 30 seconds.
- The status has `refused_connections` and the metrics have `hostnap_api_refused_connections`: connections
  to the API that were turned away because too many were open.
- The text of an event or fault that is cut at 500 characters ends in "...".
- `deliberate = true` for a wake front says that only people use it. The cooldown, the quiet time and the
  daily limit of `[host.wake]` then do not hold its clients back. The default is `false`.
- A page on [game streaming](docs/game-streaming.md) with Moonlight and Sunshine, and the client script
  `examples/wake-and-wait.py`, which sends a magic packet until the service answers.

## 0.1.0 - 2026-12-30

The first version.

- Lets one Proxmox VE host sleep when nobody uses it, and wakes it on demand, on a schedule or for
  a backup window. It only watches until you have run a drill and armed it.
- Says why the host is on or off: `hostnap why`.
- Wakes over IPMI, Redfish, Wake-on-LAN or a command of your own.
- Wake fronts for TCP, HTTP and Wake-on-LAN, which wake the host when somebody uses a service.
- A wake front can claim a graphics card for its guest, so that the guest does not wait for ever when
  another guest holds the card (`claim` on `[[front]]`). A claim refuses a holder that is paused, and
  a start that would not fit in the node's memory.
- A held wake-front request that asked for an event stream is answered at once and kept alive with
  comments while the host wakes; the service's stream is copied into it, and a failure ends it with
  one error event. The front's status and wake answers gained `over` and `joined`.
- The controller can answer for the addresses of sleeping machines (`[answer]`): while the owner of
  an address is proven off, the controller claims the address on its claim interface after the
  probes of RFC 5227, under a lease of finite length, and gives it back before the owner comes on.
  `hostnap answer status` shows every address, and `hostnap answer release` gives them back at once.
- A trusted proxy that sends a login header twice, or without a value, is refused with a 400 before
  anything wakes.
- Backup windows with proof that each backup has worked.
- A backup job can run again after a busy or a non-zero exit, and never after a stop, a timeout, a
  failed proof, a reboot or a cut-off (`retries` on `[[backup.window.job]]`).
- A backup job whose target gives no answer for ten minutes when it is due fails as not started, so
  that it does not hold the window to its lease.
- A backup run that its window gave up is asked to stop again for as long as it is seen running.
- Claims for graphics cards that end by themselves.
- A claim that the queue cannot serve inside its wait is refused before the wake, so that no power is
  spent on it. `hostnap claim release` says what became of each piece it gave back, and exits with a
  non-zero code when one is unconfirmed.
- Checks of your own: a program tells hostnap that the host is in use, that a job runs, or that
  sleeping now would lose something. A check can belong to one guest. A `job` check that never stops
  saying busy can be passed over after a while that you set (`stuck_after`).
- Your own programs at fixed moments: a hook runs before the drain, before a guest is stopped or
  started, and after the wake, also before every such request that claims, fronts and idle stops
  send. Its exit status is its verdict, and a failure tells you.
- On-demand guests that have fallen idle are asked to shut down, after a while you set for each.
- While the host sleeps, hostnap watches the cluster when you ask it to (`watch` under
  `[host.cluster]`): it wakes the host when the cluster has lost its quorum and the host's vote would
  bring it back, and it tells you (`cluster-short`) when the host's vote would not help. hostnap never
  changes the votes.
- `hostnap report` says what each local day held: its hours off, on and unlogged, and the reasons the
  host was on. Unlogged is the time in which hostnap did not run, or did not know whether the host was
  on; it counts as neither on nor off.
- A simulator, to try all of it without a Proxmox host: `hostnap simulate`.
- Packages for Debian 12 and 13, Ubuntu 24.04 and Raspberry Pi OS.
