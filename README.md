# hostnap

hostnap lets a big Proxmox VE machine sleep while nobody uses it, and wakes it when somebody needs
it, at set times or for backups. It runs on a small machine that is always on, such as a Raspberry
Pi, and always says why the big one is awake:

```console
$ hostnap why
titan is on because it is in use.

Why it is on
  in use    media (4001) is in use: it transfers 215 KiB/s, and its limit is 64 KiB/s.
            For 24 minutes. It counts for as long as it lasts.
  in use    ann keeps the host on: long download.
            For 2 minutes, until 10:09, in 1 hour 58 minutes. See "hostnap lease list".
  broken    The watt meter cannot be reached. Check its network connection and address.
            For 33 minutes. It counts until 08:38, in 27 minutes, and is reported then.

Time without use    not yet; 30 minutes are needed
Next planned wake   02:30 tomorrow, for the backup window "nightly"
When all of this is over, the whole time without use has to pass.
```

"Sleep" means a full, orderly shutdown: guests first, one after another, then the machine. Waking up
is a normal start.

## What it never does

- It never forces a guest or the machine off, and never cuts the power.
- It switches nothing off before you have run a drill and armed it. Until then it only watches.
- It never changes the votes of your cluster.
- It installs nothing on the Proxmox machine, and never asks for the password of root.
- It contacts nobody on the internet by itself. There is no telemetry. Only a webhook that you set
  up yourself leads outside.

## Try it in five minutes, without a Proxmox machine

The simulator lets the real hostnap look after an invented machine for a few days. It needs Linux and
Python 3.11 or newer, installs nothing, and takes half a minute:

```sh
git clone https://github.com/seamuss1/hostnap
cd hostnap
PYTHONPATH=src python3 -m hostnap simulate --days 4
```

It writes a diary. This is one day of it:

```text
Tuesday 3 March 2026
  02:30   The backup window "nightly" wakes titan
  03:08   The backup window "nightly" of 2026-03-03 has ended. All 4 backups were made.
  03:17   titan has been unused for 31 minutes and goes to sleep.
  10:31   A claim on a graphics card wakes titan: render a film
  10:32   cleo has card0: render a film
  12:00   cleo gave card0 back: render a film
  12:30   titan has been unused for 30 minutes and goes to sleep.
  19:30   A client of the wake front "media" wakes titan: somebody opens media
  19:33   Somebody uses media for 1.75 hours.
  21:50   titan has been unused for 30 minutes and goes to sleep.
```

Add `--fault refusing-guest`, `--fault no-wake` or `--fault power-cut` to see what happens when things
go wrong, and `--config FILE` to try your own configuration.

To type commands yourself, run the demo container. It has the real service, simulated machines and
the status page at <http://localhost:8080>:

```sh
docker build -f packaging/demo/Dockerfile -t hostnap-demo .
docker run --rm --name hostnap-demo -p 127.0.0.1:8080:8080 hostnap-demo
docker exec -it hostnap-demo hostnap why
docker exec -it hostnap-demo hostnap drill
```

Run the last two in a second terminal. Time in the demo is real; the machines only start and stop
faster than real ones.

## Install it

You need a small machine that stays on, with Debian, Ubuntu or Raspberry Pi OS. We call it the
**controller**. It must not run on the machine that is to sleep.

1. Download the package `hostnap_..._all.deb` from the
   [releases](https://github.com/seamuss1/hostnap/releases) and install it:

   ```sh
   sudo apt install ./hostnap_*_all.deb
   ```

2. Answer a few questions. The setup shows the commands that make a restricted user in Proxmox,
   lists your guests and proposes what each of them means for sleep:

   ```sh
   sudo hostnap setup
   ```

3. Look whether everything is ready, and what goes dark while the machine sleeps:

   ```sh
   sudo -u hostnap hostnap check
   ```

4. Start it:

   ```sh
   sudo systemctl restart hostnapd
   sudo hostnap why
   ```

From now on hostnap only watches. It says when it would have switched the machine off, and why it
would not. After a day or two, run a drill at a moment when the machine may go down for some minutes,
and then arm it: [The first week](docs/first-week.md).

## How it works

```mermaid
flowchart LR
    you["You<br>hostnap command"] --> controller
    apps["Browser, remote desktop,<br>magic packet"] -->|wake front| controller
    programs["Your programs"] -->|HTTP with a token| controller
    subgraph always["always on"]
        controller["controller<br>hostnapd"]
    end
    controller -->|Proxmox API:<br>look, shut down, start guests| host["host<br>Proxmox VE, sleeps"]
    controller -->|IPMI, Redfish,<br>Wake-on-LAN| host
    controller -->|SSH, only for backups| targets["backup machines"]
    controller -->|"alerts, if you want"| phone["your phone"]
```

hostnap takes one decision at a time and writes every step down before it takes it. So a crash or a
power cut at any moment needs no person afterwards. [What can go wrong](docs/safety.md) says what
hostnap does then.

## What it runs with

| | Versions |
| --- | --- |
| Controller | made for Debian 12 and 13, Ubuntu 24.04 and Raspberry Pi OS; elsewhere Linux with systemd and Python 3.11 or newer |
| Host | written for Proxmox VE 8 and 9, alone or in a cluster |
| Waking | IPMI, Redfish, Wake-on-LAN, or a command of your own; optionally a Shelly plug as a watt meter |

The tests install hostnap on clean Debian systems with a real systemd and real SSH, where it looks
after a simulated Proxmox cluster. [Proven hardware](docs/hardware.md) lists the machines on which a
drill has passed.

hostnap looks after one host. It cannot suspend to memory, and it never switches off a host that
has guests under high availability. The [questions and answers](docs/faq.md) say why.

## Other projects

| Project | Good for | Differs from hostnap |
| --- | --- | --- |
| [autosuspend](https://autosuspend.readthedocs.io/) | A Linux machine that puts itself to sleep | Runs on the machine that sleeps and knows nothing of guests |
| [Desomnia](https://desomnia.readthedocs.io/) | Sleep and waking of machines in a home network | No Proxmox: the only hypervisor it names is Hyper-V |
| [Wakezilla](https://docs.rs/crate/wakezilla/latest) | Waking a machine through a port proxy | Knows nothing of guests, and needs a program on the machine to switch it off |
| A script with cron | One machine without guests that start by themselves | You write the checks, the order and the error handling |

[More about these](docs/comparison.md)

## Documentation

| | |
| --- | --- |
| Begin | [Install](docs/install.md), [The first week](docs/first-week.md), [Power and waking](docs/power.md) |
| Understand | [What can go wrong, and security](docs/safety.md), [Troubleshooting](docs/troubleshooting.md), [Questions and answers](docs/faq.md) |
| Do more | [Backups](docs/backups.md), [Wake fronts](docs/wake-fronts.md), [Game streaming](docs/game-streaming.md), [Sharing graphics cards](docs/gpu-claims.md), [Monitoring and alerts](docs/monitoring.md) |
| Look up | [Every setting](docs/configuration.md), [HTTP interface](docs/api.md), `hostnap --help`, `man hostnap` |
| Take part | [Contributing](CONTRIBUTING.md), [Proven hardware](docs/hardware.md), [How it is built](docs/DESIGN.md), [Security](SECURITY.md) |
| Leave | [Uninstall](docs/uninstall.md) |

## Licence

[Apache-2.0](LICENSE), by the hostnap authors. Proxmox is a registered trademark of Proxmox Server
Solutions GmbH.
