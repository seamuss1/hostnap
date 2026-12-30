# Acceptance test

The proof that a clean installation of hostnap works. It installs the package with `apt` on a clean
Debian with systemd, follows the steps of the manual, and then lets nights, visitors, backups and power
cuts happen.

```sh
packaging/build-deb.sh
bash tests/acceptance/run.sh dist/hostnap_*_all.deb          # Debian 12 and 13, 20 minutes
bash tests/acceptance/run.sh dist/hostnap_*_all.deb 13       # only Debian 13
```

It needs Docker, bash and Python 3.11 or newer on your computer. Git Bash on Windows with Docker Desktop
works too. All labs of both versions together take 3 GB of memory. Every promise gets a line with
`pass`. The first one that is not kept ends its lab with `FAILED` and the logs; the exit code is 1 then.

## The machines

Each lab is a network of its own with three containers. The addresses are those of the manual.

| Container | Address | What it is |
| --- | --- | --- |
| controller | 192.0.2.5 | a clean Debian with systemd. hostnap comes from the package alone, with the real `ping` and `ssh`. |
| cluster | 192.0.2.10 and others | the simulated Proxmox machines atlas and titan, the BMC, the watt meter and the guests, with real TLS. When a machine is off, its address leaves the network, so a real ping and a real connection fail. |
| desk | 192.0.2.30 | another computer: a real SSH server with systemd that takes backups, and the place where a person uses `curl` |

The labs have no way out to the internet. What `apt` needs is loaded when the images are built.

What is not real: Proxmox, the BMC and the meter are hostnap's own simulator, and they start ten times
as fast as a big server. The simulator does not speak the network protocol of IPMI, so the BMC is used
through Redfish. The containers share one kernel, and so one clock and one boot id. `docker kill` ends all
processes of the controller at once, but unlike a real power cut it loses nothing that was already
written to the disk. The times in the configuration are the shortest that hostnap allows. With them titan
stays on for two minutes after somebody has woken it, so everything that has to keep it on lasts longer than
that here. `[host.ssh]` is left out, because it would read the one boot id.

## The labs

They run at the same time. `bash tests/acceptance/run.sh --list` shows them.

| Lab | What it proves |
| --- | --- |
| all of them | (1) setup from an answers file, `hostnap check` without a problem. (2) Observing records "would have slept", and the cluster has seen only requests that read. (3) The drill switches titan off and on; then hostnap is armed. |
| `first-night` | (4) titan sleeps once nobody has used it for the whole idle time: guests one after the other, then the host, Off proven; status and metrics say so. (9) The controller loses power in the middle of the wake after it, and still knows which guests have to come back. |
| `fronts` | (5) a browser gets the starting page and then the service; a TCP connection is held and loses nothing, and keeps titan on while it is open; plain `curl` wakes nobody |
| `backups` | (6) a backup window wakes titan and keeps it on for as long as a backup takes. One job of Proxmox and two over real SSH are made. A command that fails, and one whose `verify` says no, do not count as made, and the owner is told. |
| `claims` | (7) `hostnap claim run` wakes titan, gets the card from a guest, keeps titan on, renews the claim, passes on the exit code and gives everything back |
| `holds` | (8) a pause and a check of the owner each keep titan on, and `hostnap why` names them |
| `controller-cuts` | (9) the controller loses power while guests go down, and just after titan was told to shut down. Both times the same sleep goes on, and titan can be woken afterwards with all its guests. |
| `backup-cuts` | (9) the same shortly before a backup window, which opens nevertheless, and twice during it: nothing is started twice or lost |
| `mains-cuts` | (10) the cluster loses power while titan sleeps, and the whole house while somebody uses it |
| `wrong-token` | (11) Proxmox refuses the token: a sentence in the status, and one alert |
| `no-bmc` | (11) the same when the BMC does not answer any more |
| `other-certificate` | (11) the same when Proxmox shows a certificate that is not known |
| `packets` | a single host with Wake-on-LAN and a watt meter: setup, drill with two rounds, sleep, wake by a magic packet |

Afterwards, in every lab: no guest and no host was ever forced, the journal has no traceback, and none of
the secrets is in the journal, the events, the status, the metrics, the alerts, a support bundle or anything
that a command has printed. The password of the BMC is also looked for as it is sent to log in.

In the labs with power cuts Proxmox does not start the guests by itself, except after a cut of the mains.
So they come back only if hostnap still knows them. The events show whether it went on with what it was
doing or had to begin anew.

## One lab alone

```sh
bash tests/acceptance/run.sh --only fronts dist/hostnap_*_all.deb 13
```

`--only` may be repeated. While it runs, you can look into it:

```sh
docker ps --filter label=hostnap-acceptance
docker exec -it NAME-OF-THE-CONTROLLER hostnap why
```

Containers, networks and images are removed at the end, also after a failure or Ctrl-C. If the test itself was
killed, this removes what is left of all runs:

```sh
bash tests/acceptance/run.sh --clean
```

Several runs at the same time do not disturb each other, also with different packages. Docker keeps what it
has built in its cache, so the next run begins faster.

A few parts of the test itself are tested in `tests/test_acceptance.py`.

## The files

| File | What is in it |
| --- | --- |
| `scenarios.py` | the labs, and what is checked at the end of each |
| `setting_up.py` | from the installation to `hostnap arm` |
| `labs.py` | starting, asking and removing the containers |
| `runner.py`, `run.sh` | the command line, the images, the summary |
| `cluster.py` | runs in the container cluster and gives the simulated machines their addresses |
| `Dockerfile`, `desk/`, `lab-network.service` | the three images |
