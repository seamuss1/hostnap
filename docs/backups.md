# Backups

A host that sleeps at night misses the backups that are planned for the night. A **backup window**
solves that: at a set time hostnap wakes the host, starts your jobs, waits until they have really
ended, writes down the result, and lets the host sleep again.

hostnap makes no backups itself. It starts what you have: the backup of Proxmox, a program, or a
systemd service. It never deletes old ones either; that stays with your backup program.

Backups run whether hostnap is armed or only watches.

## A first window

```toml
[controller]
time_zone = "Europe/Berlin"

[[backup.window]]
name = "nightly"
at = "02:30"

[[backup.window.job]]
name = "guests"
kind = "vzdump"
guests = [4001, 4101]
storage = "backup1"
max_runtime = "1h"
```

Then:

1. Give hostnap the right to make backups, [see below](#backups-by-proxmox-vzdump).
2. Switch the old schedule off (in Proxmox under Datacenter, Backup). Otherwise the backup runs twice,
   or the old one fails because the host sleeps. `hostnap check` names such jobs.
3. Try it now, without waiting for the night:

```sh
hostnap backup run nightly --wait
```

With the name of a job behind it, only that job runs:

```console
$ hostnap backup run nightly photos --wait
Waiting for the host.
photos: runs.
2026-03-02+1  nightly: all backups made, 1 of 1. Opened at 08:06.
```

The `+1` marks a window that was opened by hand.

## What you see

While a window is open:

```console
$ hostnap backup status
2026-03-03    nightly: open, 1 of 4. Opened at 02:30.
    photos: runs.
    database: waits. It waits until the backup job "photos" on nas has ended.
    guests (guest 4001): made.
    guests (guest 4101): waits. It waits until the backup job "photos" on nas has ended.

Last good backup
  nightly  photos    none known
  nightly  database  none known
  nightly  guests    none known

The next window opens at 02:30 tomorrow.
```

And afterwards. Here a storage was broken: Proxmox said that all went well, but no file had arrived.
hostnap looks into the storage and does not take Proxmox's word for it:

```console
$ hostnap backup history
2026-03-04    nightly: some backups missing, 3 of 4. Opened at 02:30.
    guests (guest 4001): failed. Proxmox says OK, but there is no new backup in the
    storage backup1.
2026-03-03    nightly: all backups made, 4 of 4. Opened at 02:30 yesterday.
```

You also get an alert, if [alerts are set up](monitoring.md#alerts).

## Three kinds of jobs

| Kind | What runs | A backup counts as made when |
| --- | --- | --- |
| `vzdump` | the backup of Proxmox, one task for each guest | the task ended with OK, and a new file is in the storage |
| `command` | a program on a machine that hostnap reaches over SSH | it ended with 0, and `verify` too, if you give one |
| `unit` | a systemd service on such a machine | the same |

### Backups by Proxmox (vzdump)

The API token needs the right to make backups of these guests and to store them. In a root shell of a
Proxmox machine, for the guests 4001 and 4101 and a storage named backup1:

```text
pveum role add HostnapBackup --privs "VM.Audit VM.PowerMgmt VM.Backup"
pveum role add HostnapStore --privs "Datastore.Audit Datastore.AllocateSpace"
pveum acl modify /vms/4001 --roles HostnapBackup --users hostnap@pve --tokens 'hostnap@pve!controller'
pveum acl modify /vms/4101 --roles HostnapBackup --users hostnap@pve --tokens 'hostnap@pve!controller'
pveum acl modify /storage/backup1 --roles HostnapStore --users hostnap@pve --tokens 'hostnap@pve!controller'
```

If you add a guest to a job later, it needs its own line. `hostnap check` names a guest that lacks it, with
the command.

`max_runtime` holds for each guest, not for all together.

Know what these rights open. In Proxmox, whoever may make backups of a guest and store them in
backup1 may also read and delete the backups of this guest there. hostnap never does that, but a thief
with its token could. That is why the right is given guest by guest, and not for all of them. The mark
"protected" does not help: the same rights take it away. So keep a second copy that this token cannot
reach. If backup1 is a Proxmox Backup Server, let Proxmox log in there with
the role `DatastoreBackup`: it can add backups and not delete them.
[If somebody steals a secret](safety.md#if-somebody-steals-a-secret) has the whole list.

### Commands and services over SSH

First describe the machine that the job runs on, the **target**. It can be a guest of the host or any
other machine with systemd. Nothing from hostnap is installed there.

```toml
[controller]
time_zone = "Europe/Berlin"

[[backup.target]]
name = "nas"
guest = 4101
address = "192.0.2.51"
user = "jobs"
key_file = "/etc/hostnap/ssh-key"
known_hosts_file = "/etc/hostnap/known_hosts"

[[backup.window]]
name = "nightly"
at = "02:30"

[[backup.window.job]]
name = "photos"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-photos"]
verify = ["/usr/local/bin/check-photos", "--newest"]
max_runtime = "1h"

[[backup.window.job]]
name = "database"
kind = "unit"
target = "nas"
unit = "save-database.service"
needs = ["photos"]
max_runtime = "1h"
```

On the controller, make a key for hostnap and fetch the identity of the target:

```sh
sudo ssh-keygen -t ed25519 -N "" -C hostnap -f /etc/hostnap/ssh-key
sudo chown hostnap /etc/hostnap/ssh-key
ssh-keyscan 192.0.2.51 | sudo tee -a /etc/hostnap/known_hosts
sudo cat /etc/hostnap/ssh-key.pub
```

Compare the identity with the target itself: `ssh-keygen -l -f /etc/ssh/ssh_host_ed25519_key.pub`
there and `ssh-keygen -l -f /etc/hostnap/known_hosts` here must show the same. hostnap refuses a
machine that shows another one.

On the target, make a user for the jobs and give it the public key, the last line of the output above:

```sh
sudo useradd --create-home --shell /bin/sh jobs
sudo install -d -m 0700 -o jobs -g jobs /home/jobs/.ssh
echo 'ssh-ed25519 AAAA... hostnap' | sudo tee /home/jobs/.ssh/authorized_keys
```

hostnap runs each job as a systemd service of its own, so that it goes on if the connection breaks.
For that the user needs two programs through `sudo` without a password. In `/etc/sudoers.d/hostnap` on
the target:

```text
jobs ALL=(root) NOPASSWD: /usr/bin/systemd-run, /usr/bin/systemctl
```

A `command` runs as this user, a `unit` as its own unit file says. You can also use `user = "root"` and
leave the user and `sudo` out.

Know what this means: whoever has this key can do everything on the target. Guard the controller
accordingly.

Then look whether all of it works. The check also finds programs that are missing and timers that would
start the same service a second time:

```sh
sudo -u hostnap hostnap check
```

A service that hostnap starts (`kind = "unit"`) needs an end that systemd can see:

- `Type=oneshot` is right. A unit with `Type=forking` can end without a main process. Then nothing
  proves its success, and the backup never counts as made.
- `Restart=always` and `RemainAfterExit=yes` must not be there: hostnap waits until the service ends.
- With `Restart=on-failure`, hostnap waits for the further tries as well. But the backup counts as failed
  if the first try failed, also if a later one succeeds.
- Switch its own timer off: `systemctl disable --now NAME.timer`.

Only what hostnap has started itself keeps the host on. If you start such a service by hand on a guest, the
host may go to sleep under it. Run `hostnap backup run nightly database` instead, or `hostnap pause`.

Give a `verify` command if you can. It runs after the backup and ends with 0 only if the backup is
good, for example because the newest archive can be read. Without it, "made" means only that the
program ended without an error, and hostnap adds "but only its exit code says so" to it.
If a database backup must leave its worker connections closed, make `verify` query the database
independently and fail if any of those connections are still active.

## Order and time

- Jobs run one after another. Give jobs different names in `slot` to let them run side by side.
- `needs` names jobs that must have succeeded before. If one of them fails, this one is skipped.
- A broken job never holds up the others.
- A job can run again after a try that ended badly, if you allow it with `retries` (0 to 3). It runs
  again only after a non-zero exit, or when something else had started its service at the same moment.
  It does not run again after a stop, a timeout, a failed proof, a reboot or a cut-off. The first
  retry waits for `retry_backoff`, each further one twice as long as the one before, and none starts
  after the start deadline. The first failure stays on record, and the window counts the last try.
  A job that needs this one waits for the retry.

| Setting of the window | Meaning | Usual value |
| --- | --- | --- |
| `catch_up` | how late the window may still open, for example after a power failure | 2 h |
| `start_deadline` | what has not started by then is given up | 2.5 h |
| `lease` | the window ends if nothing at all has moved for this long | 1 h |
| `hard_stop` | the window never keeps the host on for longer | worked out from your jobs, at least 6 h |

When the clocks change, a window opens once that night, not twice and not never.

A window opens once a day. If you move it to a later time on a day on which it has not opened yet, it
still opens on that day. If it has opened already, the new time counts from the next day. To get another
backup at once, run `hostnap backup run nightly`.

## What can go wrong

| What happens | What hostnap does |
| --- | --- |
| The host does not wake | It tries again, tells you, and the window ends as failed. |
| The connection breaks while a job runs | The job goes on. hostnap asks for it again and finds its result. |
| hostnap or the controller restarts | It looks up what runs. Nothing is started twice. |
| A job takes longer than `max_runtime` | It is asked to stop. The next job gets its turn. |
| A job ends badly for a reason that may pass | It runs again, if the job allows it with `retries`. The first failure stays on record. |
| A target does not answer when its job is due | hostnap asks again every 30 seconds. After ten minutes without an answer the job fails as not started, and the window goes on. A job that still waits for another one is not failed for this. |
| A job that the window gave up still runs | It is asked to stop once a minute for as long as hostnap sees it running. |
| A target does not answer for an hour | You get the alert "lost sight of a backup", and the other jobs go on. The host then goes to sleep when it is idle, also while the job still runs, [see below](#if-a-target-falls-silent). |
| Somebody else's backup runs | hostnap waits for it. |
| The host is switched off in the middle | hostnap wakes it once more for this window. |

As long as hostnap can see that a backup runs, it does not switch the host off, even after the window
has closed.

### If a target falls silent

hostnap asks the target whether the job still runs. A target that does not answer keeps the host on for
one hour. After that it counts as broken, like everything else that cannot be read. Then the usual idle
time passes, and the host goes to sleep. If the job still runs on a guest of the host, or writes to it,
it is cut off. Jobs that need longer than an hour are at risk.

So when the alert "lost sight of a backup" comes, keep the host on and look at the target yourself:

```sh
hostnap pause 6h --reason "the backup on nas may still run"
```

When the backup has ended, `hostnap resume` ends the pause. If the target answers again before the host
sleeps, hostnap sees the job again and waits for it.
