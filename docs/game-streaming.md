# Game streaming

A game machine is a guest with a graphics card that runs Sunshine, and a small client with Moonlight
in front of the television. The host sleeps until somebody wants to play. This page puts the parts of
hostnap together for that: the client presses a button, the host wakes, the card comes from whoever
holds it, the game guest starts, and after the session everything goes back to sleep.

The same setup serves any other program that sends a magic packet before it connects.

## What happens

1. The client sends a magic packet for the network card of the game guest. Moonlight does this
   with its wake button, and the script below does it before Moonlight starts.
2. The controller hears the packet in a [wake front](wake-fronts.md#magic-packets) of kind `wol`. A
   guest that is off cannot hear it.
3. hostnap wakes the host.
4. If another guest holds the graphics card, the front makes a [claim](gpu-claims.md) for it. That
   guest is asked to shut down, and hostnap waits until it has stopped.
5. hostnap starts the game guest. Sunshine answers, and the client connects.
6. While the stream runs, its traffic shows that the guest is in use, and nothing is shut down.
7. After the session the guest falls idle and is asked to shut down. The card goes back to the guest
   that gave it up, and the host sleeps when nothing else uses it.

## The configuration

```toml
[[host.guest]]
vmid = 4002
name = "games"
role = "on_demand"
idle_stop = "30m"

[[host.guest]]
vmid = 4003
name = "assistant"
role = "on_demand"
reclaimable = true

[[host.gpu]]
name = "card0"
pci = "0000:03:00"
guests = [4002, 4003]

[[front]]
kind = "wol"
name = "game-wake"
macs = ["00:00:5E:00:53:43"]
ports = [9, 47009, 47998, 47999, 48000, 48002, 48010]
guest = 4002
claim = "4h"
deliberate = true
allow = ["192.0.2.0/24"]
```

What each part is for:

- `role = "on_demand"` for the game guest: hostnap starts it only when somebody asks, and it keeps
  the host on while it runs.
- `idle_stop` for the game guest: a guest that somebody left running is asked to shut down after
  that long without traffic. Without it, a forgotten game guest keeps the host on until you stop it.
  A running stream is far above the traffic limit, so a session is never cut short.
- `reclaimable = true` for the guest that normally holds the card: only such a guest is asked to
  shut down for a claim, and never by force.
- `macs`: the hardware address of the game guest's network card, as Proxmox shows it.
- `ports`: Moonlight sends its packet to these ports.
- `claim`: how long the card stays with the game guest once it runs. It is not the length of a
  session: when it is over, the guest is asked to shut down only after it has been quiet for five
  minutes.
- `deliberate = true`: a person pressed the button and waits in front of a screen. Without it a
  packet counts as automatic, and a second session shortly after the first can be held back by
  `cooldown`, `quiet` and `automatic_per_day` in `[host.wake]`.
- `allow`: the networks of your clients. A packet from anywhere else is ignored.

## The client

Moonlight's own wake button sends one packet and then tries to connect for a short time. A cold host
takes longer than that. The script [`examples/wake-and-wait.py`](../examples/wake-and-wait.py) sends
the packet again every 20 seconds and waits until the stream port of the guest answers:

```sh
wake-and-wait.py 00:00:5E:00:53:43 192.0.2.42 47989 --to 192.0.2.255 --to 192.0.2.5 && moonlight stream 192.0.2.42 Desktop
```

The arguments are the hardware address, then the address and port that will answer. Each "to" names
a place the packet goes. The broadcast address of the network works at home. The address of the
controller works from another network too, such as through a VPN, because hostnap listens on every
address of the controller. A broadcast does not cross a router.

The script ends with status 0 when the port answers, and with 1 when it did not within seven
minutes. Its "wait" option takes another number of seconds.

## What can go wrong

| What you see | Why | What to do |
| --- | --- | --- |
| Nothing starts, and `hostnap status` shows no packet | The packet did not reach the controller | Send it to the controller's own address as well; check `ports` |
| `hostnap status` shows the packet as ignored, "source" | The client's network is not in `allow` | Add it |
| The packet was ignored, "other address" | The packet names another hardware address | Correct `macs`, or the address in the client |
| The packet was ignored, "refused" | A limit on automatic wakes held it back, or the host failed to wake before | Set `deliberate = true`; for a failed wake read `hostnap why` |
| The host is on, but the game guest does not start | The card is held by a guest that is in use, or that is not `reclaimable` | `hostnap claim list` names the holder and what the claim waits for |
| The game guest starts, but the client does not connect | Sunshine is not up yet, or not started with the guest | Let the client wait longer; start Sunshine with the guest's desktop session |
| The host never sleeps after a session | The game guest still runs | Set `idle_stop`, or shut the guest down when you finish |

`hostnap events --limit 30` shows every step with its time, from the packet to the start of the guest.

## Good to know

- The first start from a sleeping host takes as long as the host needs to boot, plus the guest. Measure
  it once with `hostnap drill`, and set the client's patience above it.
- While a game is running, a front of the guest that gave the card up shows that it is busy. Its
  clients are told so at once.
- A remote desktop into the same guest works the same way with a front of kind `tcp` and
  `wake_on = "rdp"`, see [Remote desktop, SSH and others](wake-fronts.md#remote-desktop-ssh-and-others).
- hostnap wakes the host for a magic packet only when the packet is for an address in `macs`. Other
  machines' packets pass by.
