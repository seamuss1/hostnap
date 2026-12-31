# Install

Three words that this manual uses all the time:

- The **host** is the big Proxmox VE machine that is to sleep. In the examples it is called titan.
- The **controller** is the small machine that hostnap runs on. It stays on.
- A **guest** is a virtual machine or a container on the host.

## What you need

- A controller with Debian 12 or 13, Ubuntu 24.04 or Raspberry Pi OS (based on Debian 12 or
  newer). A Raspberry Pi, a mini PC or a container on another machine that stays on will do. It must
  not run on the host: it would switch itself off, and then nobody could wake the host.
- A cable between the two, best in the same network. Wake-on-LAN does not cross a router.
- A way to wake the host: a management controller (BMC, iDRAC, iLO) with IPMI or Redfish, or
  Wake-on-LAN. [Power and waking](power.md) helps you to choose.
- Fixed addresses for the host, its management controller and the controller. Reserve them in your
  router. If your DNS or DHCP server runs on the host, move it first: it sleeps as well.

## The package

Download two files from the [releases](https://github.com/seamuss1/hostnap/releases): the package
`hostnap_..._all.deb`, and `SHA256SUMS`. Check the package and install it:

```sh
sha256sum --check --ignore-missing SHA256SUMS
sudo apt install ./hostnap_*_all.deb
```

If you have the GitHub command line, it can also show that the package was built from this
repository:

```sh
gh attestation verify hostnap_*_all.deb --repo seamuss1/hostnap
```

The service is installed now, but it does nothing without a configuration.

`apt` installs two helpers with it: `ipmitool` for IPMI and `openssh-client` for backups over
SSH. If you have told apt to leave out recommended packages, install the ones you need yourself.

## The setup

```sh
sudo hostnap setup
```

Every question says why it is asked, and Enter takes the value in brackets. Nothing is written before
the last question, and Ctrl-C leaves no trace.

### The user in Proxmox

The setup prints the commands that make a user for hostnap. You paste them into a root shell of a
Proxmox machine. For a host named titan they are:

```text
pveum role add HostnapRead --privs "Sys.Audit VM.Audit Datastore.Audit"
pveum role add HostnapNode --privs "Sys.Audit Sys.PowerMgmt"
pveum role add HostnapGuest --privs "VM.Audit VM.PowerMgmt"
pveum user add hostnap@pve --comment "hostnap controller"
pveum user token add hostnap@pve controller --privsep 1
pveum acl modify / --roles HostnapRead --users hostnap@pve --tokens 'hostnap@pve!controller'
pveum acl modify /nodes/titan --roles HostnapNode --users hostnap@pve --tokens 'hostnap@pve!controller'
pveum acl modify /vms --roles HostnapGuest --users hostnap@pve --tokens 'hostnap@pve!controller'
```

| Role | Where | What for |
| --- | --- | --- |
| HostnapRead | everywhere | see the cluster, the guests and the storages |
| HostnapNode | only titan | shut titan down |
| HostnapGuest | all guests | shut guests down and start them |

The fifth command prints the value of an API token, once. That is what the setup asks for. A token is
like a password for a program, and it can be taken back at any time. hostnap needs no other login. It
runs nothing inside your guests, and never needs the password of root.

Each right is given to the user *and* to the token, because Proxmox lets a token do only what both of
them may do. If you want hostnap to start backups in Proxmox, it needs some more, only for the guests
that are backed up: [Backups](backups.md#backups-by-proxmox-vzdump).

Do not hide a guest or a pool from the token with a role such as `NoAccess`. hostnap cannot tell whether
a hidden guest runs, so it leaves the host on and `hostnap why` names the place.

### Your guests

The setup lists your guests and proposes a role for each:

```text
The guests of titan, and what each means for its sleep:
  4001   media               service: it starts with the host, so it can sleep and wake with it
  4002   desktop             on_demand: it is off and does not start with the host, so it runs only when it is needed
  4101   nas                 service: it starts with the host, so it can sleep and wake with it
```

- `service`: goes down with the host and comes back with it. Its network traffic shows whether
  somebody uses it.
- `on_demand`: somebody starts it to use it. While it runs, the host stays on.
- `ignore`: goes down with the host, and its traffic does not count. For guests that always talk,
  such as monitoring.

A guest that runs and is not in the configuration counts as use, so nothing is switched off by
surprise.

## Look before you start

```console
$ sudo -u hostnap hostnap check
Configuration
  pass  The configuration is valid.
  warn  No way to send alerts is set up. Problems then only show in "hostnap status" and in the log.
        What to do: Set command or webhook_url_file in the table [notify].
  pass  All files that the configuration names can be used and are safe from others.

Controller
  pass  The clock of this machine is synchronised.
  pass  This machine does not run on titan.
  pass  hostnap needs no name server to reach anything.

Proxmox
  pass  Proxmox VE 9.1 answers at 192.0.2.10:8006 with the confirmed certificate, and takes the token.
  pass  Proxmox VE 9.1 answers at 192.0.2.20:8006 with the confirmed certificate, and takes the token.
  pass  The API token has every right it needs.
  pass  The certificate of atlas is valid until 2027-03-02.
  pass  The certificate of titan is valid until 2027-03-02.

Power
  pass  The BMC says the host is on.
  pass  The network probe got a reply to a ping.
  warn  The management controller can show whether titan is off, but no drill has proven that yet.
        What to do: Run "hostnap drill" when titan may be off for a few minutes.

Cluster
  pass  The other members keep the quorum while titan sleeps.
  pass  High availability manages no guest on titan.

Guests
  pass  The configuration knows every guest of titan that matters.
  pass  Every guest can be asked to shut down.

Backups
  pass  No backup job of Proxmox's own schedule needs titan.
  pass  Nothing is replicated to titan.

Access
  pass  hostnap offers no HTTP address; commands use a local socket.

Answering
  pass  hostnap answers for no address.

Storages
  pass  The storages were looked at; those that go dark are listed below.

What goes dark while titan sleeps
  guest   media (4001): shuts down with titan
  guest   nas (4101): shuts down with titan

21 passed, 2 warnings, no problems.
```

The check changes nothing. Read the last part with care: whatever is in it does not work while the
host sleeps. It runs as the user `hostnap`, because it also looks whether the service may read its
files. A `FAIL` has to be repaired; a `warn` is for you to decide.

## Start

```sh
sudo systemctl restart hostnapd
sudo hostnap why
```

hostnap only watches now. [The first week](first-week.md) goes on from here.

To use the command without `sudo`, join the group `hostnap` and log in again. Everybody in this group
may do everything with hostnap, also arm it:

```sh
sudo usermod -aG hostnap "$USER"
```

## In a container on Proxmox

A container (LXC) on another Proxmox machine that stays on is a good controller. Allow nesting for it,
because systemd needs that to shield the service. On the machine that has the container, look first
which features it has already:

```sh
pct config 4500
```

The next command replaces the whole line `features`. So name the old ones as well, for example
`nesting=1,keyctl=1`. A container that runs gets the change only when it starts again:

```sh
pct set 4500 --features nesting=1
pct reboot 4500
```

If the service ends with `status=226/NAMESPACE`, nesting is missing, or the container has not been
restarted since. If you do not want to allow it,
`/usr/share/doc/hostnap/examples/hostnapd-lxc.conf` says how to do without.

## Without the package

On other distributions with systemd and Python 3.11 or newer, unpack `hostnap-....tar.gz` from the
releases, look at the script, and run it:

```sh
packaging/install.sh --dry-run
sudo packaging/install.sh
```

The first command only shows what the second one would do. The script installs no other programs.
hostnap uses `ping`, `ip` and `ss`. On Debian and Ubuntu they are in the packages iputils-ping and
iproute2.

To build the package yourself, you need Docker and nothing else:

```sh
packaging/build-deb.sh
```

## Without questions

For automation, put the answers into a file. It has the same tables as the configuration, with gaps,
and a table `[setup]` that says where the secrets are:

```toml answers
[host]
name = "titan"
address = "192.0.2.20"

[host.proxmox]
endpoints = ["https://192.0.2.10:8006", "https://192.0.2.20:8006"]
ca_file = "/etc/hostnap/pve-root-ca.pem"

[host.power]
driver = "ipmi"
address = "192.0.2.21"
user = "hostnap"

[setup]
token_from = "/root/hostnap-token"
power_password_from = "/root/hostnap-ipmi-password"
```

```sh
sudo hostnap setup --answers answers.toml
```

hostnap finds out the rest, such as the guests and their roles. The same answers again change
nothing. To replace a configuration that is different, add `overwrite = true` below `[setup]`.

## Where things are

| Place | What | Who may read it |
| --- | --- | --- |
| `/etc/hostnap/hostnap.toml` | the configuration | root and the service |
| `/etc/hostnap/proxmox-token` and others | one secret in each file | only the service |
| `/var/lib/hostnap` | what hostnap knows and has done | only the service |
| `/run/hostnap/api.sock` | how the command talks to the service | root and the group `hostnap` |
| `/run/hostnap/hostnap.prom` | the state for a monitor, see [Monitoring](monitoring.md) | everybody |

Messages are in the journal: `journalctl -u hostnapd`.

## Upgrades

Install the new package over the old one, at any moment. If hostnap is in the middle of something, the
new version goes on where the old one was. It keeps your configuration and never arms itself. If the
new version does not accept the configuration, the old one keeps running, and the installation says
what to change. [CHANGELOG.md](../CHANGELOG.md) names every change that needs you.

### Back to an older version

An older version cannot read the records of a newer one. It then refuses to install and leaves everything
as it is. Stay with the newer version if you can. To start afresh with the older one, wake the host first,
because nothing else would do it meanwhile. Then put the records aside and install again:

```sh
sudo hostnap wake --wait
sudo systemctl stop hostnapd
sudo mv /var/lib/hostnap /var/lib/hostnap.old
sudo apt install --allow-downgrades ./hostnap_*_all.deb
sudo systemctl start hostnapd
```

Your configuration stays. The proof of the drill, open claims and the history of backups are in the
records, so hostnap only watches again until you have run a drill and armed it.

### From install.sh to the package

The two do not go together: the files of the script would hide those of the package. So the package
refuses to install as long as they are there. Remove them first, in the folder that you installed from:

```sh
sudo packaging/install.sh --uninstall
sudo apt install ./hostnap_*_all.deb
```

The configuration, the secrets and the records stay, and hostnap goes on with them. Do it while the host
is on.
