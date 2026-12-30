# Security

hostnap holds keys that can switch a server off. Reports about holes in it are welcome, however small
they seem.

## How to report

Please report it in private, through GitHub:
[Report a vulnerability](https://github.com/seamuss1/hostnap/security/advisories/new). Only the people who
look after hostnap can read it there. Do not open a public issue for it.

What helps:

- what somebody could do, and what he needs for it (an account on the controller, a place in the
  network, a token),
- the version (`hostnap --version`) and how you installed it,
- the steps, or a configuration that shows it. Leave out real passwords and tokens.

You will be asked before your name is mentioned anywhere. The hole is published together with the
repaired version, or earlier if it is already being used.

## What counts

Besides the usual holes, please also report it like this if hostnap breaks one of its
[promises](docs/safety.md#the-promises), for example if it

- forces a guest or the host off,
- switches the host off without a passed drill, or without being armed,
- shuts down although `hostnap why` shows a use, or a backup that it can see still runs (a backup on a
  machine that has [not answered for an hour](docs/backups.md#if-a-target-falls-silent) is known to be
  at risk),
- shows a password or token in a log, an error or a support bundle.

What is known and written down in [What hostnap does not
cover](docs/safety.md#what-hostnap-does-not-cover) is no hole. If it surprises you all the same, open
an ordinary issue: then the manual is not clear enough.

## Versions

Only the latest version gets repairs. Upgrades keep your configuration.

## Checking a download

Each release has `SHA256SUMS` and a proof of where it was built. The
[installation guide](docs/install.md#the-package) shows how to check both.
