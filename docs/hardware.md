# Proven hardware

Whether a machine can be woken reliably depends on its board, its firmware and its network card. No data
sheet says it. So this table lists machines on which somebody has run `hostnap drill` and it passed.

| Machine or board | Way to wake | Proof of off | Network card | hostnap | Off after | Ready after | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- |

## Add a row

1. Run `hostnap drill`. The last lines say how long both ways took.
2. Look at the version with `hostnap --version`, and at the driver of the network card with
   `ethtool -i eno1` on the host (with the name of your card).
3. Open an issue with the form
   [Proven hardware](https://github.com/seamuss1/hostnap/issues/new?template=hardware.yml), or add the
   row in a pull request.

What belongs in the columns:

| Column | Example |
| --- | --- |
| Machine or board | maker, model and firmware version |
| Way to wake | IPMI, Redfish, Wake-on-LAN or a command |
| Proof of off | BMC, watt meter, or silence |
| Network card | only for Wake-on-LAN: its driver |
| Off after, Ready after | the two times from the drill |
| Notes | firmware settings that were needed |

Report a drill that failed with the same form. If there is a setting that repairs it, it goes into
[Power and waking](power.md).

Leave out serial numbers, addresses and names of your network.
