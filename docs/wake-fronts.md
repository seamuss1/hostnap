# Wake fronts

A wake front is an address on the controller that stands in for a service on the host. You point your
browser, your remote desktop or your app at it, for good. While the host is on, the front passes
everything on. While the host sleeps, the front wakes it, and the service of a guest with it.

```mermaid
sequenceDiagram
    participant B as Browser
    participant F as Front on the controller
    participant H as Host and guest
    B->>F: open the page
    F-->>B: "It is starting"
    F->>H: wake up, start the guest
    H-->>F: the service answers
    B->>F: is it ready?
    F-->>B: yes, load again
    B->>F: open the page
    F->>H: passed on
    H-->>B: the real page
```

There are three kinds:

| Kind | For | What the user sees |
| --- | --- | --- |
| `http` | web pages without encryption | a page that says "It is starting" and then opens the service |
| `tcp` | remote desktop, SSH, HTTPS and most others | the program waits longer to connect |
| `wol` | apps that send a magic packet | nothing |

## A web page

```toml
[[front]]
kind = "http"
name = "media"
listen = "192.0.2.5:8096"
target = "192.0.2.41:8096"
guest = 4001
allow = ["192.0.2.0/24"]
```

- `listen` is an address of the controller, `target` the real service. Use numbers for both: a name can
  only be looked up while its DNS server is on.
- `guest` is started too if it does not run.
- `allow` says who may use the front. Nobody else gets an answer.

Now open `http://192.0.2.5:8096`. Your browser gets a small page that says how far the start is, and
goes on to the service when it answers.

### What wakes the host, and what does not

Only a person who opens a page wakes the host. Many other things ask for a page all day long: monitors,
apps in the background, a browser that loads pages ahead. If they could wake the host, it would never
sleep.

| Request | Wakes? |
| --- | --- |
| a page opened in a browser | yes |
| a link to it on another page, when a person clicks it | yes |
| the button "Wake it up" on the page of the front | yes, always |
| a request that you list in `wake_paths` | yes |
| `/health`, `/ping`, `/status`, `/metrics` and the like | no |
| anything below `/api/`, `/static/` and `/assets/`, pictures, scripts | no |
| `curl` and other programs | no |
| the page of another site, in the background | no, with one limit |

The limit: a browser tells hostnap who sent a visitor only when the front is reached over HTTPS or on
`localhost`. Over plain `http://` in your network it says nothing, so a page on another site that the
visitor has open can open the front in a frame, and that counts as a person. Such a page can wake the
host, and nothing more. The [limit on automatic wakes](safety.md) holds here too, and `allow` decides
whose browser reaches the front at all.

Whoever does not wake gets an honest answer, with the status 503 and the reason:

```console
$ curl http://192.0.2.5:8096/health
titan is asleep.
```

To let a program wake the host, name its request:

```toml
[[front]]
kind = "http"
name = "jobs"
listen = "192.0.2.5:8080"
target = "192.0.2.41:8080"
guest = 4001
allow = ["192.0.2.0/24"]
mode = "hold"
wake_paths = ["POST /api/run"]
ready_path = "/health"
```

`mode = "hold"` keeps the request until the service is up, for up to `wait` (15 minutes), and sends it
on exactly once. Use it for programs. The usual `mode = "page"` is for people. Your program must be
patient enough itself.

A held program that asks for an event stream, with `Accept: text/event-stream` or a JSON body that
says `"stream": true`, gets its answer head at once: a 200 of type `text/event-stream`. While the
host wakes, the front writes a comment into the stream every 15 seconds, so an idle connection is
not cut and one stream goes on. When the service is up, the request is sent on once and the
service's own stream is copied into it. A wake that fails, or a service that dies mid-stream, ends
it with one error event, `data: {"error": {"message": ..., "type": "upstream_error"}}`, then
`data: [DONE]`, and never with a second status line. An event stream that the front only passes on ends
in the same way when the service dies, in both modes. Every other answer that breaks off is cut, so that
nobody takes it for a whole one.

`ready_path` is what hostnap asks to see whether the service is up. Choose something that costs the
service little.

The front also answers two addresses of its own. `GET /.hostnap/status` says in JSON how the
service is doing, and never wakes anything: `state` and `text` tell what is going on, `elapsed_s`
how long the wait has gone on, and `over` is `true` when waiting will not help any more.
`POST /.hostnap/wake` asks for a wake and answers 202 with the same JSON plus `joined`: `false`
when this call started the wake, `true` when one was already under way. Only the page of the front
itself, or a program that sends the header `X-Hostnap: wake`, may ask for a wake.

### With a reverse proxy

If you have a proxy such as nginx, Caddy or Traefik, put it in front of the wake front:

```text
browser -> your proxy (HTTPS, login) -> wake front -> service
```

Some services believe a header like `Remote-User`, which a proxy sets after a login. The front removes
such headers, so that nobody can write his own. Name your proxy, and what it sends gets through:

```toml
[[front]]
kind = "http"
name = "media"
listen = "192.0.2.5:8096"
target = "192.0.2.41:8096"
guest = 4001
allow = ["192.0.2.5", "192.0.2.6"]
trusted_proxies = ["192.0.2.6"]
strip_headers = ["X-Team-*"]
```

`strip_headers` names further headers that your service takes for a login. The usual ones are removed
anyway. Name only your proxy in `trusted_proxies`: whoever is in there can be anybody.

A trusted proxy has to send each login header once and with a value. A request that names a login
twice, or leaves it blank, is refused with a 400 and wakes nothing.

## Remote desktop, SSH and others

```toml
[[front]]
kind = "tcp"
name = "desktop"
listen = "192.0.2.5:3389"
target = "192.0.2.42:3389"
guest = 4002
wake_on = "rdp"
allow = ["192.0.2.0/24"]
```

The front accepts the connection, wakes the host, and passes everything on once the service is there.
Your program notices only that it takes longer. Some give up too soon: then connect again after a
minute.

`wake_on` says what a client must send before the host is woken. A port scanner must not do it:

| Value | Wakes when | For |
| --- | --- | --- |
| `rdp` | a real remote desktop client begins to talk | Windows remote desktop |
| `tls` | a client begins an encrypted connection | HTTPS and everything with TLS |
| `first_bytes` | the client has sent anything | most other protocols |
| `connect` | somebody connects | SSH, where the server speaks first |

With `connect`, any connection wakes the host. So `allow` may contain at most a /24 there. Better name
single machines.

HTTPS goes through such a front unopened: the certificate stays that of your service.

## Magic packets

Some programs send a magic packet to wake a machine before they connect. A guest that is off cannot
hear it, but the controller can:

```toml
[[front]]
kind = "wol"
name = "desktop-magic-packet"
macs = ["00:00:5E:00:53:43"]
guest = 4002
allow = ["192.0.2.0/24"]
```

`macs` are the hardware addresses that the program sends to, such as that of the network card of the
guest. Nobody can prove who sent a magic packet, so it counts as automatic, see
[Not too often](#not-too-often). When only people send them, as with the wake button of a game
client, say so with `deliberate = true`. [Game streaming](game-streaming.md) shows the whole setup.

The front listens on UDP port 9. A program that sends to other ports needs them in `ports`. Moonlight
sends to 9, 47009, 47998, 47999, 48000, 48002 and 48010:

```toml
[[front]]
kind = "wol"
name = "desktop-magic-packet"
macs = ["00:00:5E:00:53:43"]
ports = [9, 47009, 47998, 47999, 48000, 48002, 48010]
guest = 4002
allow = ["192.0.2.0/24"]
```

A packet that woke nothing is counted with its reason, and `hostnap status` shows the last one with
its sender and the address it was for. A packet for the wrong address is found that way.

## When the guest needs a card

A guest with a passed-through graphics card needs the card for itself. While another guest holds
it, the front's guest waits. With `claim` the front makes a [claim](gpu-claims.md) for the cards of
its guest, in its own name:

```toml
[[host.gpu]]
name = "card0"
pci = "0000:03:00"
guests = [4002, 4003]

[[front]]
kind = "tcp"
name = "desktop"
listen = "192.0.2.5:3389"
target = "192.0.2.42:3389"
guest = 4002
claim = "4h"
wake_on = "rdp"
allow = ["192.0.2.0/24"]
```

The claim asks the guest that holds the card to shut down, waits until that guest itself says that
it has stopped, and starts the front's guest. The front starts nothing while its claim works, and
shows what the claim waits for. The rules of claims hold:

- A holder that is not `reclaimable` is never asked. The claim fails and names it.
- A holder that is paused is not asked either, because a shutdown request does not reach it. Resume
  it in Proxmox.
- A holder that is in use is waited for.
- While hostnap only watches, no guest is shut down for a claim.
- A guest with a passed-through device is not started when the memory the node has available is
  less than the guest's memory and 2.5 GiB. A node that does not report the figure is not checked.

`claim` is the time for which the card stays with the guest once it runs. It is not the length of a
session. When it is over, an `on_demand` guest is asked to shut down once it has been quiet for five
minutes, and the card goes back to the guest that gave it up.

A claim that has not got its cards when nobody asks for the guest any more is given back. The holder
keeps running, or is started again if it had already stopped.

`claim` needs `guest`, and a `[[host.gpu]]` table that names the guest. Without `claim`, a busy card
keeps the guest waiting.

## Answering for a sleeping machine

The address of a service belongs to the machine that runs it. While that machine is proven off, the
controller can answer for its address instead: clients keep using the address they always used, the
front behind the address wakes the machine, and the address goes back before the machine comes on.

Every address is an `[[answer.address]]`, and a front must target it: an address with no front would
answer nothing but refusals, and the configuration is refused. The address is the host's own when
`guest` is left out, and a guest's when `guest` names it.

```toml
[answer]
interface = "answer0"
management = "vmbr0"
lan_cidr = "192.0.2.0/24"

[[answer.address]]
address = "192.0.2.41"
guest = 4001

[[front]]
kind = "http"
name = "media"
listen = "192.0.2.5:8096"
target = "192.0.2.41:8096"
guest = 4001
allow = ["192.0.2.0/24"]
```

With this, the front answers in two places: on `192.0.2.5:8096` always, and on `192.0.2.41:8096`
while hostnap answers for that address. On the claimed address the front listens at the port of its
target, where the service was. Two fronts cannot share one port of a claimed address. Every other
port of the address refuses connections at once.

### When hostnap answers

- While the host is proven off, that is asleep by hostnap's own account with its power off, hostnap
  answers for the host's address and for the address of every guest on it.
- While the host is on, hostnap answers for the address of a guest that two looks in a row found
  stopped, with no lock and no task of its own. With `mac` set, the guest's network card must also have
  been silent for 30 seconds.
- In every other case it answers for nothing: a host on its way down or up, a power state nobody can
  read, a look that is too old, observe mode.

### How a claim works

The answerer checks that the address is free, after the probes of RFC 5227: three probes one second
apart, then two seconds of listening. It takes the address under a lease of a few seconds that it
renews while the owner stays off. The lease is finite on purpose: the kernel drops the address by
itself when hostnap stops renewing it, so a controller that hangs or loses power leaves the address
free again within half a minute.

The claim ends at once when the owner shows itself: a frame from the owner's network card, when
`mac` names it, or traffic from the claimed address that another machine sends. A machine that
answers for a claimed address keeps away from it for a minute, as RFC 5227 asks.

The address goes back before the owner comes on. hostnap sends no power-on to the host and starts
no guest while the address of that machine is still on the claim interface. A stop of hostnapd
gives every address back at once.

A client that is connected to the claimed address is cut off when the address goes back: from then
on the address is the machine's own again. A browser on an `http` front shows the waiting page and
loads again by itself; a `tcp` client connects again and reaches the machine once it is up.

Answering never keeps the host on: a broken answerer is an alert, and the hostnapd that systemd
starts again takes the addresses once more.

### The claim interface

The claimed addresses sit on the claim interface, and the kernel must never answer ARP for them
there, because the answerer does. The claim interface needs a network card address of its own. On a
controller with one network port it is a macvlan child of the bridge: it is on the same wire, and
it gets a card address of its own. Give it a name without a dot, such as `answer0`: a kernel
setting cannot name an interface with a dot in it. In `/etc/network/interfaces`, add to the block
of the bridge:

```text
iface vmbr0 inet static
        ...
        post-up /usr/sbin/ip link add link vmbr0 name answer0 type macvlan mode bridge || true
        post-up /usr/sbin/ip link set answer0 up
        post-down /usr/sbin/ip link del answer0 || true
```

Then the kernel settings. The package brings an example in
`/usr/share/doc/hostnap/examples/60-hostnap-answer.conf`; replace the interface names in it and
load it:

```sh
sudo install -D -m 0644 /usr/share/doc/hostnap/examples/60-hostnap-answer.conf \
     /etc/sysctl.d/60-hostnap-answer.conf
sudo sysctl --system
```

| Setting | Claim interface | Management interface |
| --- | --- | --- |
| `arp_ignore` | 8 | 1 or 2 |
| `arp_announce` | 2 | 2 |
| `rp_filter` | 0 or 2 | any |

For each setting the kernel uses the larger of the value under `all` and the interface's own.
hostnap reads these settings before it claims anything, and claims nothing while one of them is
wrong. `hostnap check` names what is missing.

### Looking at the answers

`hostnap answer status` shows every address and what the answerer does with it: checking, answered
for, keeping away. `sudo hostnap answer release` gives every claimed address back at once; it also
works while hostnapd is stopped. A running hostnapd takes the addresses again while their owners are
off.

After a guest was started through hostnap, its address stays the guest's own until the guest has
been seen running. A start that never shows itself keeps the address free for forty minutes.

## Not too often

Programs on a network knock again and again. So wakes by fronts have two limits: at least
5 minutes between two of them (`cooldown`), and at most 12 in 24 hours (`automatic_per_day`, both in
`[host.wake]`). When the last one is used up, you get an alert. People are not limited: `hostnap wake`,
the button on the page, schedules and backups always work.

After the host went to sleep because nobody used it, a program that still polls a front can wake it
again at once. `quiet` in `[host.wake]`, such as `quiet = "10m"`, holds back all automatic wakes for that
long after such a sleep. It is off unless you set it. People are not held back.

A front whose clients are people, and never a program that polls, can be taken out of all three
limits:

```toml
[[front]]
kind = "wol"
name = "desktop-magic-packet"
macs = ["00:00:5E:00:53:43"]
guest = 4002
deliberate = true
allow = ["192.0.2.0/24"]
```

With `deliberate = true` the cooldown, the quiet time and the daily limit do not hold the front's
clients back, and their wakes are not counted as automatic. `allow` still decides who is heard at
all, so keep it narrow. A failure of the host still has to be looked at before a front wakes it
again: only `hostnap wake` tries a host that did not come up.

To see who wakes your host: `hostnap events --cause wake-started --limit 50`.

## What keeps the host on

While the host is on, a front also tells hostnap that somebody uses it: every page that is opened,
every remote desktop or SSH connection, every open WebSocket of the service, and every upload or stream
that takes longer than a minute and a half. A tab with a WebSocket that somebody forgot therefore keeps
the host on. `hostnap why` names the front and the address of the client.

While a client of a front still waits for a guest, or a connection of one is open through it, the
guest counts as used too: hostnap does not ask it to shut down because it fell idle.

## Good to know

- By itself a front does not take over the address of the service. Clients have to use the address of
  the controller, unless [answer](#answering-for-a-sleeping-machine) lets the controller answer for
  the address of a sleeping machine.
- Write an IP address as `target`, not a name. A name is only good while its name server answers, and a
  name server in a guest sleeps with the host.
- Ports below 1024 work, the service has the right for it. A port that another program of the
  controller uses does not. `hostnap check` finds that out.
- HTTP/2 is not passed on, and logins that belong to one connection (NTLM) do not work through an
  `http` front. Use a `tcp` front for them.
- The controller has to pass everything on. A Raspberry Pi can become the slowest part for big files.
- A front has no login of its own. Everybody in `allow` can reach the service and wake the host.
