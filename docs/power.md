# Power and waking

hostnap needs to do two things from outside: switch the host on, and see that it is off. Both
have to work before it may switch anything off by itself.

Switching off is the easy part. Once all guests have stopped, hostnap asks Proxmox to shut the host
down, as you would in the web page. It has no way to cut the power: the code for that does not exist.

## Which way

| Way | Switches on | Shows whether it is off | Good for |
| --- | --- | --- | --- |
| [IPMI](#ipmi) | yes | yes | server boards with a BMC, iDRAC or iLO |
| [Redfish](#redfish) | yes | yes | newer management controllers |
| [Wake-on-LAN](#wake-on-lan) | yes | no | ordinary computers and mini PCs |
| [Your own command](#your-own-command) | yes | if you want | everything else |
| [Watt meter](#a-watt-meter-as-witness) | never | yes | together with any of the others |

A **BMC** (management controller, called iDRAC or iLO by some makers) is a tiny computer on a server
board. It stays on while the server is off and has a network address of its own. If you have one, use
it: it is the surest way. Try Redfish if the board is a few years old, and IPMI if that gives trouble.

To see what each source says right now:

```console
$ sudo -u hostnap hostnap power check
Power
  pass  The BMC says the host is on.
  pass  The network probe got a reply to a ping.
  warn  The management controller can show whether titan is off, but no drill has proven that yet.
        What to do: Run "hostnap drill" when titan may be off for a few minutes.

2 passed, 1 warning, no problems.
```

It switches nothing.

## How hostnap knows that the host is off

A host that does not answer is off, or it has lost its network cable while its guests write
to their disks. So silence alone never counts as off. hostnap believes it only if

1. a BMC or a watt meter says off, twice, at least 10 seconds apart,
2. the host is silent on the network during that time, and
3. a drill has seen this same source say "on" while the host was on, and "off" while it was off.

The third point is there because management controllers can be wrong. One that says "off" while the
host is running is reported and no longer believed until the next drill.

If the sources contradict each other, the state is "not known". hostnap then switches nothing off.

## IPMI

On the management controller:

1. Allow "IPMI over LAN". Some boards have it switched off.
2. Make a user for hostnap with the role Operator. That is enough to read the state and to switch
   on. The password may have at most 20 characters: IPMI does not know longer ones.
3. Give it a fixed address, in a network that strangers cannot reach. IPMI is old and not very safe.

```toml
[host.power]
driver = "ipmi"
address = "192.0.2.30"
user = "hostnap"
password_file = "/etc/hostnap/ipmi-password"
```

`ipmitool` must be installed on the controller. To try the same by hand:

```sh
sudo apt install ipmitool
ipmitool -I lanplus -H 192.0.2.30 -U hostnap -L OPERATOR -a chassis power status
```

The option `-a` asks for the password, so it does not end up in the history of your shell.

An old BMC that refuses the encryption can use `cipher_suite = 3`. That is weaker; update its firmware
first.

## Redfish

Redfish is the newer way: HTTPS instead of a protocol of its own. Make a user with the role Operator,
then:

```toml
[host.power]
driver = "redfish"
url = "https://192.0.2.30"
user = "hostnap"
password_file = "/etc/hostnap/redfish-password"
fingerprints = ["ffeeddccbbaa99887766554433221100ffeeddccbbaa99887766554433221100"]
```

`fingerprints` names the certificate that the BMC shows. The password goes only to a server with this
certificate. `hostnap setup` reads it and asks you to compare it. To read it yourself:

```sh
openssl s_client -connect 192.0.2.30:443 < /dev/null 2> /dev/null | openssl x509 -noout -fingerprint -sha256
```

If the BMC looks after several machines, name yours with `system`. hostnap says so when it needs that.

## Wake-on-LAN

A sleeping network card can wake its computer when it sees a special packet, the **magic packet**. It
is cheap and works with most computers, but it has two weak points: nobody confirms that the packet
arrived, and nothing shows whether the host is off.

```toml
[host.power]
driver = "wol"
mac = "00:00:5E:00:53:20"
broadcast = "192.0.2.255"
presumed_off = true
```

- `mac` is the hardware address of the real network card. `ip link` on the host shows it. Do not take
  that of the bridge (`vmbr0`) if it is different.
- `broadcast` is the address that reaches everybody in the network of the host. For
  192.0.2.20/24 that is 192.0.2.255.
- `presumed_off = true` accepts three minutes of silence, after a shutdown that hostnap itself asked
  for, as proof that the host is off. It is a compromise. A [watt meter](#a-watt-meter-as-witness) is
  better, and then you leave this line out.

### Prepare the host

All of this is needed:

1. In the firmware (BIOS), switch Wake-on-LAN on. Other names for it are "Wake on PCIe" and "Power on by
   PCI-E". Switch "ErP", "EuP" and "Deep Sleep" off: they take the power from the network card.
2. On the host, look what the card can do and what it is set to. Replace `eno1` by the name of your
   card:

   ```sh
   ethtool eno1 | grep Wake
   ```

   The line `Supports Wake-on` must contain the letter `g`. The line `Wake-on` shows the present
   setting: `g` is right, `d` means that waking is switched off.
3. Switch it on for good, because many drivers forget it at every start. In
   `/etc/network/interfaces` on the host, add a line to the block of the bridge that uses the card:

   ```text
   iface vmbr0 inet static
           ...
           post-up /usr/sbin/ethtool -s eno1 wol g
   ```

4. Restart the host and look again. `Wake-on: g` must still be there.
5. Use only `g`. With other letters, such as `pg`, any traffic can wake the host, and it starts
   again right after it has shut down.

### If it does not wake

| What you see | What to try |
| --- | --- |
| It never wakes | Steps 1 to 4 above. Is the light at the network port on while the host is off? If not, the card has no power: look for ErP and deep sleep in the firmware. |
| It wakes once, and not the second time | `Wake-on` was not set for good, step 3. The drill runs two rounds to find exactly this. |
| It wakes by itself | Step 5. Also look for "resume by alarm" in the firmware, and for other programs that send magic packets. |
| It works from one computer, but not from the controller | The controller is in another network or WLAN, or `broadcast` is wrong. If the controller has several network ports, name the right one with `interface`. |
| It does not wake after a power failure | Some cards lose the setting when the power is gone, until the machine has run once more. Set the firmware to start after a power failure. |

To test the packet alone, shut the host down by hand and run `hostnap wake --wait`.

## Your own command

For everything else: a remote power button, a KVM switch, a home automation system.

```toml
[host.power]
driver = "command"
turn_on = ["/usr/local/lib/hostnap/power-button", "press"]
read = ["/usr/local/lib/hostnap/power-button", "state"]
```

- `turn_on` ends with 0 if the request was accepted. hostnap calls it again if the host does not
  come up, so it must do no harm to a host that is on. A simple "press the button" would start a
  shutdown then: let your program look first.
- `read` prints the one word `on` or `off` and ends with 0. Anything else counts as not known.
- There is no command for switching off, on purpose. hostnap could not know whether it is a gentle one.
- Never put a password into the command. Every user of the machine can see it there. Let the program
  read a file.

The commands run as the user `hostnap`, without a shell.

## A watt meter as witness

A plug that measures power shows for certain whether a machine is off. hostnap can read Shelly plugs of
the second generation or later. It only reads: it cannot switch the plug, and contains no code for it.

```toml
[host.power]
driver = "wol"
mac = "00:00:5E:00:53:20"
broadcast = "192.0.2.255"

[host.power.meter]
url = "http://192.0.2.21"
mac = "00:00:5E:00:53:21"
password_file = "/etc/hostnap/plug-password"
off_below_watts = 15
on_above_watts = 30
```

Find the two limits: read the watts while the host is off, and while it is on and has nothing to do.
`off_below_watts` belongs above the first number, `on_above_watts` below the second. Between the two
the state counts as not known.

Set the plug itself to stay on after a power failure. If it comes back switched off, nothing can
wake the host any more. hostnap tells you when that has happened. Give the plug a password, and do not
connect the controller or your network switch to the same plug.

## Prove it

```sh
hostnap drill
```

A drill shuts the host down, waits for the proof that it is off, leaves it off for a minute, wakes it
and looks whether the same guests run again. With Wake-on-LAN it does all that twice. Only then can
hostnap be armed. If you change anything in `[host.power]`, or replace the plug or the BMC, run it
again. [What it looks like](first-week.md#the-drill)

## Waking takes how long?

As long as your machine needs to start, plus its guests. hostnap repeats the request every 30 seconds
until the host is up and gives up an attempt after 10 minutes. A server that checks a lot of memory
can need longer: raise `ready_timeout` in `[host.wake]`. While somebody still waits, hostnap tries again
after 1, 5, 15 and then every 30 minutes, and tells you.
