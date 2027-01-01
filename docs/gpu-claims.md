# Sharing graphics cards

A graphics card that is given to a guest (passthrough) can belong to only one guest at a time. If
several people or programs want it, somebody has to keep order. hostnap does that with **claims**: you
ask for a card, for a time and with a reason. You get it when it is free, and it goes back by itself
when the time is over.

A claim also wakes the host. So a nightly calculation needs no other arrangement than a claim.

## Set it up

```toml
[[host.guest]]
vmid = 4201
name = "inference"
reclaimable = true

[[host.guest]]
vmid = 4202
name = "training"
role = "on_demand"

[[host.gpu]]
name = "card0"
pci = "0000:03:00.0"
guests = [4201, 4202]
```

- `pci` is the address that `lspci -D` shows on the host. If you use resource mappings in Proxmox,
  write `mapping = "render-card"` instead.
- `guests` are the guests that use this card when they run. hostnap also looks at the settings of all other
  guests, but Proxmox does not say which card is behind a mapping that is not named here, or behind a device
  file such as `/dev/dri/renderD128`. Such a guest counts as if it had the card that you want, until you list
  it under the card that it really has.
- `reclaimable = true` allows a claim to shut this guest down to get its card. It is only asked, never
  forced, and only after it had no traffic for a minute. It is started again when nobody wants the card
  any more.

## Run something with a card

The easiest way. It waits for the card, runs your command, keeps the claim alive meanwhile, and gives
the card back afterwards:

```console
$ hostnap claim run --gpu card0 --ttl 1h --reason render -- sh -c 'echo rendering; sleep 2'
hostnap: Other guests are still starting.
hostnap: card0 granted.
rendering
```

The lines that begin with `hostnap:` go to the standard error, so they do not mix with the output of
your command. The exit code is that of your command.

If hostnap cannot be reached for so long that the claim would end, the command is stopped before that.
Otherwise two programs could use the card at once. If the `hostnap` command itself is killed with
`kill -9`, it can protect nothing any more; the claim then ends after its time.

If your command asks for something at the terminal, such as a password, run it without `<` or `|` in front
of it. A command that wants the terminal and cannot have it is ended, with an explanation, and the card goes
back. Ctrl-Z stops the command, but not the clock: the claim ends after its time.

In a systemd service, add `KillMode=mixed` to the `[Service]` part. Then only `hostnap` is asked to stop. It
passes that on to your command and gives the card back afterwards.

`--ttl` is the time you need, from the moment you get the card. `claim run` makes it longer while the
command runs, so it is no limit there. An hour is a good value.

## Claim a card and use it yourself

```console
$ hostnap claim acquire --gpu card0 --ttl 2h --reason 'render a film' --wait
Other guests are still starting.
You have card0 for 2 hours.
The id of this claim is c-979332330e54a0a0e0d83b34
Give it back with: hostnap claim release c-979332330e54a0a0e0d83b34
```

Right after the host has started, a claim waits up to three minutes (`autostart_grace` in
`[host.wake]`). Until then hostnap cannot know whether Proxmox itself will start a guest that takes the
card.

Somebody else who wants it now has to wait:

```console
$ hostnap claim acquire --gpu card0 --ttl 1h --reason tests --owner ben
You are waiting for card0. ann has card0: render a film.
The id of this claim is c-89b36ed82374641bbbb0441f
Give it back with: hostnap claim release c-89b36ed82374641bbbb0441f
```

```console
$ hostnap claim list
ID                          CARDS  OWNER  STATE    UNTIL
  REASON
c-979332330e54a0a0e0d83b34  card0  ann    granted  10:52
  render a film
c-89b36ed82374641bbbb0441f  card0  ben    queued   09:53
  tests. ann has card0: render a film
```

Whoever has the id can make the claim longer or give it back:

```console
$ hostnap claim renew c-979332330e54a0a0e0d83b34 3h
The claim lasts for 3 hours.
$ hostnap claim release c-979332330e54a0a0e0d83b34
card0 has been given back.
The demand for the host was withdrawn.
Guest 4201 starts again when its card is free.
```

Each line is about one piece the claim held: the demand for the host, a guest that gave up a card,
and the guest that the claim started. For a guest it says what hostnap does next, which the
controller carries out on its following looks. A piece that hostnap cannot confirm says so, and the
command then exits with a non-zero code: what is not confirmed is not given back. If hostnap gives
no answer for 30 seconds, the command says so and exits with a non-zero code as well.

## Two jobs in one guest

A guest that has several cards can serve several claims at the same time. Each claim names the cards
that it uses:

```sh
hostnap claim acquire --gpu card0 --guest 4202 --ttl 2h --reason training
hostnap claim acquire --gpu card1 --guest 4202 --ttl 1h --reason tests
```

- The first claim starts the guest. The second one joins it, without another start.
- The guest stays up until the last of its claims has ended. Only then is it asked to shut down, and
  only then can a claim for another guest have one of its cards.
- A guest takes all its cards when it starts, also those that no claim names. So a claim waits while
  another card of its guest is claimed for a different guest, or without a guest. A `reclaimable`
  guest that has such a card is asked to shut down for it.

## More options

| Option | Meaning |
| --- | --- |
| `--gpu NAME` | A card. Repeat the option to get several cards at the same moment. |
| `--guest VMID` | Start this guest once the card is free. An `on_demand` guest that a claim has started is asked to shut down after the claim, when it was quiet for five minutes. While the claim is live, an `idle_stop` setting of the guest leaves it to the claim. |
| `--give-up-after TIME` | How long to wait for the card. 1 hour if left out. |
| `--priority N` | Up to 100. Higher ones are served first. Nobody who has a card is ever sent away. |
| `--no-wake` | Only if the host is on anyway. |

## Rules

- A claim lasts from 1 minute to 24 hours. If a program dies and never gives its card back, that costs
  the rest of the time and no more.
- When the host is off, hostnap looks before it wakes. If another owner holds one of the cards until
  past this claim's wait, the claim is refused at once: the queue cannot serve it inside its wait, so
  no power is spent on the wake. Give a longer `--give-up-after`, or ask again when `claim list` shows
  the cards free.
- If a guest has the card that is neither `reclaimable` nor started by a claim, the claim fails at once
  and names this guest. This also counts for the other cards of the claim's own guest before it starts.
- A claim with `--guest` names at least one card that this guest uses.
- A guest with the tag `keep-awake`, with a console open, or with a connection through a
  [wake front](wake-fronts.md) is not asked to shut down.
- While hostnap only watches, claims work, but no guest is shut down for them.
- After a claim, hostnap starts the guests again that gave up the card, and asks the guest that it had
  started to shut down. No guest is ever forced. If one does not come back or does not go down, hostnap
  tells you, tries again for a day, and tells you once more when it gives up.
- A claim is an agreement. hostnap cannot see or stop what runs inside a guest. Somebody who uses the
  card without asking is not noticed, unless his guest is listed in `guests`.
- If the host restarts during a claim, the claim goes on but nothing is prepared a second time. Start
  your guest again yourself.

## From another machine, or from a program

The command also works from inside a guest or on your desktop, with a token that has the rights `read`
and `claim`: [How to make one](api.md#tokens).

```sh
export HOSTNAP_SERVER=http://192.0.2.5:8420
export HOSTNAP_TOKEN_FILE=/etc/hostnap-token
hostnap claim run --gpu card0 --ttl 1h --reason render -- ./render.sh
```

Programs can use the [HTTP interface](api.md#claims).
