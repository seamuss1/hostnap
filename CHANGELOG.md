# Changelog

All changes that somebody who uses hostnap can notice. The numbers follow
[Semantic Versioning](https://semver.org/): before 1.0.0, the second number changes when a
configuration or a script needs a change, and the entry says what to do.

## 0.1.0 - 2026-12-30

The first version.

- Lets one Proxmox VE host sleep when nobody uses it, and wakes it on demand, on a schedule or for
  a backup window. It only watches until you have run a drill and armed it.
- Says why the host is on or off: `hostnap why`.
- Wakes over IPMI, Redfish, Wake-on-LAN or a command of your own.
- Wake fronts for TCP, HTTP and Wake-on-LAN, which wake the host when somebody uses a service.
- Backup windows with proof that each backup has worked.
- Claims for graphics cards that end by themselves.
- A simulator, to try all of it without a Proxmox host: `hostnap simulate`.
- Packages for Debian 12 and 13, Ubuntu 24.04 and Raspberry Pi OS.
