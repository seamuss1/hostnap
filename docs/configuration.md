# Every setting

<!-- Written by docs/generate_configuration.py. Change the texts there or in src/hostnap/config.py. -->

The configuration is one file, `/etc/hostnap/hostnap.toml`. `hostnap setup` writes it, and you can
change it by hand. It is in [TOML](https://toml.io), a simple format: a table begins with a name in
brackets, and below it stands one setting per line.

After a change:

```sh
sudo -u hostnap hostnap config check
sudo systemctl restart hostnapd
```

The first command finds every mistake and names the setting. The restart is safe at any moment, also
while the host is going to sleep or waking up. `hostnap config show` prints every setting with its
value and where that value comes from. Add `--running` to see what the service uses now.

A setting that hostnap does not know is an error and not ignored, because a misspelt safety setting
must not go unnoticed.

[examples/](../examples) has three complete files: one machine with Wake-on-LAN, a cluster with IPMI
and backups, and a machine whose graphics cards are shared.

## How values are written

| Kind | Write it like this |
| --- | --- |
| Duration | `"45s"`, `"30m"`, `"2h"`, `"1d"`, or a number of seconds without quotes |
| Amount of data | `"64 KiB"` or `"2 MiB"`; per second `"64 KiB/s"`; or a number of bytes without quotes |
| Time of day | `"07:00"`, in the zone `controller.time_zone` |
| Days | `["mon", "wed", "sat"]` |
| Command | A list: the program with its full path, then each argument. There is no shell. |
| Network | `"192.0.2.0/24"`, or `"192.0.2.10"` for one machine |
| Several values | In square brackets, also if there is only one |

## Secrets

No password and no token stands in this file. Settings that end in `_file` name a file with one line
in it. Such a file must belong to the user `hostnap`, and nobody else may read it:

```sh
sudo install -m 0600 -o hostnap -g hostnap /dev/null /etc/hostnap/proxmox-token
sudo nano /etc/hostnap/proxmox-token
```

hostnap refuses a secret file that others can read, and says so.

## Another place for the records

hostnap keeps what it knows and has done in `/var/lib/hostnap`. systemd makes this folder, and there is
nothing to do. If you name another one as `state_dir`, it must

- be on a disk of the controller, and not on the host that sleeps,
- belong to the user `hostnap`, and nobody else may write to it,
- not be in a home folder: the service cannot write there.

This makes one:

```sh
sudo install -d -o hostnap -g hostnap -m 0700 /srv/hostnap
```

Move what is in the old folder there while hostnapd is stopped, or hostnap begins with empty records and has
to be armed again. If hostnap cannot write to the folder, it still wakes the host, but it never switches it
off. `hostnap config check` finds that out beforehand.

## How to recognise a server

hostnap sends a password or a token only to a server that it recognises by its certificate. For
Proxmox and for Redfish give exactly one of these:

- `fingerprints`: the SHA-256 fingerprint of each certificate. More than one is allowed, so that you
  can add the new certificate before the old one ends.
- `ca_file`: a copy of the certificate authority that signed it. For a Proxmox cluster that is
  `/etc/pve/pve-root-ca.pem`. It goes on fitting when a certificate is renewed.
- `system_trust = true`: the authorities that the controller trusts anyway, for certificates from a
  public authority.

## `[controller]`

The small machine hostnap runs on.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `state_dir` | where the database lives | `/var/lib/hostnap` |  |
| `history_budget` | warn when the database uses 80% of this space; no size limit is enforced | not set | 1 MiB to 1024 GiB |
| `time_zone` | the zone all times of day are in; needed as soon as there is one | not set |  |
| `check_every` | time between two looks while nothing is in progress | `1m` | 5s to 5m |
| `step_every` | time between two looks while something is in progress | `5s` | 1s to 1m |
| `log_level` | how much goes to the log | `info` | `debug`, `info`, `warning`, `error` |

## `[host]`

The machine that sleeps.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `name` | its name in messages and in Proxmox; a drill asks you to type it | **needed** |  |
| `address` | its own network address, for ping and the port check | **needed** |  |
| `api_port` | the port to try on that address | `8006` | 1 to 65535 |

## `[host.proxmox]`

How to reach the Proxmox VE API.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `node` | the host's node name in Proxmox | as `host.name` |  |
| `endpoints` | API servers to ask, first choice first; in a cluster name an always-on member too | **needed** |  |
| `token_file` | file with the API token, as USER@REALM!TOKENID=UUID on one line | **needed** |  |
| `fingerprints` | SHA-256 fingerprints of the certificates to accept | not set |  |
| `ca_file` | certificate authority to trust instead | not set |  |
| `system_trust` | trust the controller's own list of authorities instead | `false` | `true`, `false` |
| `timeout` | longest wait for one answer | `10s` | 2s to 1m |

## `[host.power]`

How the host is switched on, and how hostnap sees that it is off. Guide: [Power](power.md).

`driver` decides which other settings there are. It is one of `ipmi`, `redfish`, `wol`, `command`.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `soft_off` | who asks the host to shut down once its guests have stopped | `proxmox` | `proxmox`, `bmc` |
| `presumed_off` | count the host as off after our own shutdown and lasting silence; only where nothing can read its power | `false` | `true`, `false` |
| `presumed_off_after` | how long that silence must last | `3m` | 1m to 30m |
| `off_confirm` | least time between the two readings that prove Off | `10s` | 10s to 5m |

### `[host.power]` with `driver = "ipmi"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `address` | the management controller's address | **needed** |  |
| `user` | its user; operator rights are enough | **needed** |  |
| `password_file` | file with its password, at most 20 bytes | **needed** |  |
| `privilege` | rights to ask for | `OPERATOR` | `OPERATOR`, `ADMINISTRATOR` |
| `cipher_suite` | 17, or 3 for old devices that know nothing better | `17` | `3`, `17` |
| `program` | the ipmitool program | `/usr/bin/ipmitool` |  |
| `timeout` | longest run of one command | `20s` | 5s to 1m |

### `[host.power]` with `driver = "redfish"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `url` | the management controller's address | **needed** |  |
| `user` | its user | **needed** |  |
| `password_file` | file with its password | **needed** |  |
| `fingerprints` | SHA-256 fingerprints of the certificates to accept | not set |  |
| `ca_file` | certificate authority to trust instead | not set |  |
| `system_trust` | trust the controller's own list of authorities instead | `false` | `true`, `false` |
| `system` | which system, if the device manages several | not set |  |
| `timeout` | longest wait for one answer, or for switching on as a whole | `10s` | 2s to 1m |

### `[host.power]` with `driver = "wol"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `mac` | address of the host's physical network card | **needed** |  |
| `broadcast` | broadcast address of the host's network | `255.255.255.255` |  |
| `ports` | UDP ports to send to | `9` | 1 to 65535 |
| `interface` | the controller's interface to send from; empty lets the system choose | not set |  |

### `[host.power]` with `driver = "command"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `turn_on` | program that turns the host on; may be repeated | **needed** |  |
| `read` | program that prints "on" or "off" | not set |  |
| `timeout` | longest run of one command | `20s` | 1s to 2m |

## `[host.power.meter]`

A Shelly plug (generation 2 or later) that measures the host. hostnap only reads it and has no way to switch it.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `url` | the plug's address | **needed** |  |
| `mac` | the plug's own network address, so that no other appliance is read | **needed** |  |
| `channel` | which output of the device | `0` | 0 to 15 |
| `password_file` | file with the plug's password | not set |  |
| `off_below_watts` | below this the host is off | `15` | 0.1 to 5000 |
| `on_above_watts` | above this the host is on | `30` | 0.1 to 5000 |
| `timeout` | longest wait for one answer | `5s` | 1s to 30s |

## `[host.sleep]`

When the host may go to sleep, and how long each part of it may take.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `idle` | how long the host must be unused | `30m` | 1m to 1d |
| `traffic_limit` | a guest's traffic above this counts as use | `64 KiB/s` | 1 B/s to 1 GiB/s |
| `sample_max_age` | older traffic counters are not compared | `3m` | 15s to 30m |
| `fault_tolerance` | how long something broken may keep the host awake | `1h` | 0s to 1d |
| `skip_before_wake` | stay awake if the next scheduled wake is nearer than this | `20m` | 0s to 6h |
| `max_per_day` | after this many sleeps in 24 hours stay awake | `6` | 1 to 48 |
| `guest_stop_timeout` | how long a guest may take to shut down | `3m` | 10s to 1h |
| `drain_retry` | waits after a sleep that came to nothing, the last one repeating | `5m, 15m, 1h, 4h` | 1m to 1d |
| `off_timeout` | a shutdown that takes longer is reported | `4m` | 1m to 1h |
| `lost_after` | a shutdown request without effect for this long was lost | `10m` | 5m to 2h |
| `awake_alert` | alert when awake this long for anything but use | `4h` | 10m to 7d |
| `lease_alert` | alert when a lease or claim alone kept the host on this long | `12h` | 10m to 7d |

## `[host.wake]`

How wakes behave, and the wakes that come by themselves.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `ready_timeout` | a wake that takes longer has failed | `10m` | 1m to 1h |
| `repeat` | time between two requests to turn on while the host is not up | `30s` | 5s to 10m |
| `linger` | how long a wake keeps the host on once it is ready | `15m` | 1m to 1d |
| `autostart_grace` | time for Proxmox's own autostart before missing guests are started | `3m` | 0s to 1h |
| `cooldown` | least time between two automatic wakes | `5m` | 0s to 1h |
| `quiet` | after the host went to sleep unused, automatic wakes are held back this long | `0s` | 0s to 1h |
| `automatic_per_day` | automatic wakes in 24 hours; people are never limited | `12` | 1 to 200 |
| `catch_up` | how late a scheduled wake may still happen | `2h` | 0s to 1d |

## `[[host.wake.schedule]]`

Wake at a time, and with `until` stay on to the end.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `name` | a name for status and events | **needed** |  |
| `at` | when to wake | **needed** |  |
| `until` | keep the host on until then | not set |  |
| `days` | on which days | every day |  |
| `time_zone` | if not the usual one | as `controller.time_zone` |  |
| `catch_up` | how late the wake may still happen | as `host.wake.catch_up` | 0s to 1d |

## `[host.cluster]`

What hostnap does about the cluster while the host sleeps.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `watch` | watch the cluster while the host sleeps, and wake the host when the cluster has lost its quorum and the host's vote would bring it back | `false` | `true`, `false` |
| `confirmations` | looks in a row that must confirm the short quorum before a wake is demanded | `3` | 1 to 10 |

## `[host.ssh]`

Optional, to tell one boot of the host from the next beyond doubt.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `port` | port of the SSH server | `22` | 1 to 65535 |
| `user` | who to log in as; backups need root, or sudo without a password for systemd-run and systemctl | **needed** |  |
| `key_file` | private key, without a passphrase | **needed** |  |
| `known_hosts_file` | the machine's host key, in known_hosts form | **needed** |  |
| `timeout` | longest wait for one answer | `20s` | 5s to 2m |
| `address` | where to log in | as `host.address` |  |

## `[[host.guest]]`

A VM or container on the host. A guest that runs without being listed here counts as use.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `vmid` | its number in Proxmox | **needed** | number of a guest |
| `name` | a name for messages; empty takes it from Proxmox | not set |  |
| `role` | service: sleeps and wakes with the host; on_demand: in use while it runs; ignore: goes down with the host, its traffic does not count | `service` | `service`, `on_demand`, `ignore` |
| `stop_order` | lower numbers are stopped first | `100` | 0 to 10000 |
| `stop_timeout` | how long it may take to shut down | as `host.sleep.guest_stop_timeout` | 10s to 1h |
| `traffic_limit` | traffic above this counts as use | as `host.sleep.traffic_limit` | 1 B/s to 1 GiB/s |
| `expected_onboot` | report when the Proxmox autostart setting differs from this value | not set | `true`, `false` |
| `reclaimable` | a GPU claim may shut it down, never by force | `false` | `true`, `false` |
| `idle_stop` | after this long without traffic above its limit, a console, or a wish, hostnap asks this guest to shut down; only valid with role = "on_demand" | not set | 1m to 1d |

## `[[host.gpu]]`

A card that can be claimed. Guide: [Sharing graphics cards](gpu-claims.md).

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `name` | the name used in claims | **needed** |  |
| `pci` | the card's PCI address | not set |  |
| `mapping` | or the name of Proxmox's resource mapping for it | not set |  |
| `guests` | guests that use the card when they run | not set | number of a guest |

## `[[host.check]]`

Your own program that says whether the host is busy. Guide: [Your own checks](faq.md#can-hostnap-ask-a-program-of-mine-whether-the-host-is-busy).

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `name` | a name for status and events | **needed** |  |
| `command` | the program; it must only look, never change anything | **needed** |  |
| `kind` | in_use restarts the idle time, job only delays sleep, unsafe keeps the host on for as long as the check says so or gives no answer | `in_use` | `in_use`, `job`, `unsafe` |
| `timeout` | no answer by then is a fault | `20s` | 1s to 1m |
| `guest` | a guest that the program asks; it runs only while this guest does | not set | number of a guest |
| `stuck_after` | a job that is busy for this long without a break counts as stuck: it is reported and no longer keeps the host on; only valid with kind = "job" | not set | 1h to 7d |

## `[[host.hook]]`

Your own program that runs at a fixed moment of the sleep and the wake.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `moment` | when the program runs | **needed** | `before-drain`, `before-stop`, `before-start`, `after-wake` |
| `name` | a name for status and events | **needed** |  |
| `command` | the program; exit code 0 means "done", anything else, a timeout or a start failure is the failure of the moment | **needed** |  |
| `timeout` | longer than this the program is stopped and the failure of the moment applies | `20s` | 1s to 5m |
| `guest` | run only before this guest is stopped or started | not set | number of a guest |

## `[backup]`

Nothing happens without a window. Guide: [Backups](backups.md).

## `[[backup.target]]`

A machine with systemd that backup commands run on.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `port` | port of the SSH server | `22` | 1 to 65535 |
| `user` | who to log in as; backups need root, or sudo without a password for systemd-run and systemctl | **needed** |  |
| `key_file` | private key, without a passphrase | **needed** |  |
| `known_hosts_file` | the machine's host key, in known_hosts form | **needed** |  |
| `timeout` | longest wait for one answer | `20s` | 5s to 2m |
| `name` | the name used in jobs | **needed** |  |
| `guest` | its number in Proxmox, if it is a guest of the host | not set | number of a guest |
| `address` | where to log in | **needed** |  |

## `[[backup.window]]`

Wake the host at a time, run the jobs, let it sleep again.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `name` | a name for status and history | **needed** |  |
| `at` | when it opens | **needed** |  |
| `days` | on which days | every day |  |
| `time_zone` | if not the usual one | as `controller.time_zone` |  |
| `catch_up` | how late it may still open; less than 5 minutes counts as 5 | `2h` | 0s to 1d |
| `start_deadline` | jobs not started this long after opening are given up | `150m` | 5m to 1d |
| `lease` | the window ends when nothing has moved for this long | `1h` | 15m to 6h |
| `hard_stop` | the window never holds the host longer than this | worked out | 15m to 4d |

## `[[backup.window.job]]`

One thing to save in this window.

`kind` decides which other settings there are. It is one of `vzdump`, `command`, `unit`.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `name` | a name for status and history | **needed** |  |
| `max_runtime` | after this it is asked to stop | **needed** | 1m to 2d |
| `stop_timeout` | how long stopping may take | `5m` | 10s to 1h |
| `retries` | how often a job runs again after a busy or a non-zero exit, and never after a stop, a timeout, a failed proof, a reboot or a cut-off | `0` | 0 to 3 |
| `retry_backoff` | the wait before the first retry; every retry waits twice as long | `1m` | 1m to 1h |
| `needs` | jobs of this window that must succeed first | not set |  |
| `slot` | jobs with the same slot run one after another | `main` |  |
| `enabled` | false leaves it out of the next window | `true` | `true`, `false` |

### `[[backup.window.job]]` with `kind = "vzdump"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `guests` | guests to back up, one Proxmox task each | **needed** | number of a guest |
| `storage` | the Proxmox storage that takes them | **needed** |  |
| `mode` | Proxmox's backup mode; stop shuts the guest down for a moment | `snapshot` | `snapshot`, `suspend`, `stop` |
| `compress` | compression, "0" for none | `zstd` | `zstd`, `gzip`, `lzo`, `0` |

### `[[backup.window.job]]` with `kind = "command"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `target` | the backup.target it runs on | **needed** |  |
| `command` | the program and its arguments | **needed** |  |
| `verify` | a second program that succeeds only if the backup is good | not set |  |

### `[[backup.window.job]]` with `kind = "unit"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `target` | the backup.target it runs on | **needed** |  |
| `unit` | the service to start and wait for | **needed** |  |
| `verify` | a program that succeeds only if the backup is good | not set |  |

## `[[front]]`

An address of the controller that wakes the host when somebody uses it. Guide: [Wake fronts](wake-fronts.md).

`kind` decides which other settings there are. It is one of `tcp`, `http`, `wol`.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `name` | a name for status and events | **needed** |  |
| `allow` | who may use it; nobody else is answered | **needed** |  |
| `guest` | a guest to start as well | not set | number of a guest |
| `claim` | how long a claim lasts when the guest needs a card that is busy; left out, a busy card keeps the guest waiting | not set | 1m to 1d |
| `deliberate` | what its clients ask counts as asked by a person: the cooldown, the quiet time and the daily limit of [host.wake] do not hold it back | `false` | `true`, `false` |

### `[[front]]` with `kind = "tcp"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `listen` | an address of the controller; point your clients at it | **needed** |  |
| `target` | where the real service is | **needed** |  |
| `wait` | how long a client is kept waiting for the service | `15m` | 30s to 1h |
| `wake_on` | what a client must send before the host is woken; connect wakes for any connection and is meant for SSH | `first_bytes` | `first_bytes`, `rdp`, `tls`, `connect` |
| `max_connections` | connections at a time | `16` | 1 to 256 |

### `[[front]]` with `kind = "http"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `listen` | an address of the controller; point your clients at it | **needed** |  |
| `target` | where the real service is | **needed** |  |
| `wait` | how long a client is kept waiting for the service | `15m` | 30s to 1h |
| `mode` | page shows a "starting" page, hold keeps the request and answers it when the service is up | `page` | `page`, `hold` |
| `wake_paths` | requests that wake besides opening a page, as "POST /api/run" | not set |  |
| `ready_path` | the service is ready when this answers below 500 | `/` |  |
| `max_body` | largest request that is held | `8 MiB` | 0 B to 64 MiB |
| `max_connections` | connections at a time | `128` | 1 to 1024 |
| `strip_headers` | headers that your service takes for a login, besides the usual ones like Remote-User; they are removed unless a trusted proxy sent them | not set |  |
| `trusted_proxies` | your own proxies in front of this one; they may pass on logins and say who the client is | not set |  |

### `[[front]]` with `kind = "wol"`

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `macs` | addresses whose magic packets wake the host | **needed** |  |
| `ports` | UDP ports to listen on | `9` | 1 to 65535 |

## `[answer]`

Answering for the addresses of sleeping machines, so that clients keep reaching them through the controller while the owner is off. The timings of the answering are constants, not settings. Guide: [Answering for a sleeping machine](wake-fronts.md#answering-for-a-sleeping-machine).

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `interface` | the controller interface that carries claimed addresses; the kernel must never answer ARP on it | not set |  |
| `management` | the controller's own LAN interface; replies for claimed addresses must never leave from it | not set |  |
| `lan_cidr` | the LAN the claimed addresses live on; the only route in the claim table | not set |  |
| `table` | the policy-routing table for claimed-address replies | `2070` | 1000 to 252000 |

## `[[answer.address]]`

An address of a sleeping machine that the controller answers for.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `address` | the sleeping machine's own address | **needed** |  |
| `mac` | the owner's network card; any frame from it ends the claim at once | not set |  |
| `guest` | the guest whose address this is; left out, it is the host's own address | not set | number of a guest |

## `[api]`

The local socket, and the optional HTTP address. Guide: [HTTP interface](api.md).

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `socket` | socket of the hostnap command | `/run/hostnap/api.sock` |  |
| `listen` | address and port for HTTP; left out there is none. At a loopback address, and as long as there is no token, the status page and the metrics are for everybody on the controller | not set |  |

## `[[api.token]]`

A program or person that may use the HTTP API.

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `name` | who it belongs to | **needed** |  |
| `sha256` | SHA-256 of the token; the token itself is not kept | **needed** |  |
| `rights` | what it may do | **needed** | `read`, `wake`, `lease`, `claim`, `operate` |

## `[notify]`

How alerts reach you. Both ways may be used together. Guide: [Alerts](monitoring.md#alerts).

| Setting | Meaning | If left out | Possible |
| --- | --- | --- | --- |
| `command` | program that gets the alert as JSON on its input | not set |  |
| `webhook_url_file` | file with an address that gets the alert by POST; such addresses are secrets | not set |  |
| `timeout` | longest wait for either | `20s` | 1s to 2m |

## Limits that are no settings

A few numbers are fixed, because a wrong value could only do harm: a lease or a claim lasts from
1 minute to 24 hours, a pause with an end lasts at most 7 days, a request to wake is given up after
an hour, and a drill leaves the host off for one minute.
