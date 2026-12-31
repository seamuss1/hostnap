"""Writes docs/configuration.md from the declarations in src/hostnap/config.py, so that the manual
cannot say anything else than the program does.

    PYTHONPATH=src python3 docs/generate_configuration.py            writes the file
    PYTHONPATH=src python3 docs/generate_configuration.py --check    only says whether it is up to date
"""
from __future__ import annotations

import sys
from collections.abc import Iterator
from dataclasses import MISSING, fields
from pathlib import Path
from typing import Any

from hostnap import config
from hostnap.model import BadConfig

PAGE = Path(__file__).with_name('configuration.md')

INTRODUCTION = """\
# Every setting

<!-- Written by docs/generate_configuration.py. Change the texts there or in src/hostnap/config.py. -->

The configuration is one file, `/etc/hostnap/hostnap.toml`. `hostnap setup` writes it, and you can
change it by hand. It is in [TOML](https://toml.io), a simple format: a table begins with a name in
brackets, and below it stands one setting per line.

After a change:

```sh
sudo -u hostnap hostnap config check
sudo systemctl restart hostnapd
```

The first command finds every mistake and names the setting. The restart is safe at any moment, also
while the host is going to sleep or waking up. `hostnap config show` prints every setting with its
value and where that value comes from. Add `--running` to see what the service uses now.

A setting that hostnap does not know is an error and not ignored, because a misspelt safety setting
must not go unnoticed.

[examples/](../examples) has three complete files: one machine with Wake-on-LAN, a cluster with IPMI
and backups, and a machine whose graphics cards are shared.

## How values are written

| Kind | Write it like this |
| --- | --- |
| Duration | `"45s"`, `"30m"`, `"2h"`, `"1d"`, or a number of seconds without quotes |
| Amount of data | `"64 KiB"` or `"2 MiB"`; per second `"64 KiB/s"`; or a number of bytes without quotes |
| Time of day | `"07:00"`, in the zone `controller.time_zone` |
| Days | `["mon", "wed", "sat"]` |
| Command | A list: the program with its full path, then each argument. There is no shell. |
| Network | `"192.0.2.0/24"`, or `"192.0.2.10"` for one machine |
| Several values | In square brackets, also if there is only one |

## Secrets

No password and no token stands in this file. Settings that end in `_file` name a file with one line
in it. Such a file must belong to the user `hostnap`, and nobody else may read it:

```sh
sudo install -m 0600 -o hostnap -g hostnap /dev/null /etc/hostnap/proxmox-token
sudo nano /etc/hostnap/proxmox-token
```

hostnap refuses a secret file that others can read, and says so.

## Another place for the records

hostnap keeps what it knows and has done in `/var/lib/hostnap`. systemd makes this folder, and there is
nothing to do. If you name another one as `state_dir`, it must

- be on a disk of the controller, and not on the host that sleeps,
- belong to the user `hostnap`, and nobody else may write to it,
- not be in a home folder: the service cannot write there.

This makes one:

```sh
sudo install -d -o hostnap -g hostnap -m 0700 /srv/hostnap
```

Move what is in the old folder there while hostnapd is stopped, or hostnap begins with empty records and has
to be armed again. If hostnap cannot write to the folder, it still wakes the host, but it never switches it
off. `hostnap config check` finds that out beforehand.

## How to recognise a server

hostnap sends a password or a token only to a server that it recognises by its certificate. For
Proxmox and for Redfish give exactly one of these:

- `fingerprints`: the SHA-256 fingerprint of each certificate. More than one is allowed, so that you
  can add the new certificate before the old one ends.
- `ca_file`: a copy of the certificate authority that signed it. For a Proxmox cluster that is
  `/etc/pve/pve-root-ca.pem`. It goes on fitting when a certificate is renewed.
- `system_trust = true`: the authorities that the controller trusts anyway, for certificates from a
  public authority.
"""

ENDING = """
## Limits that are no settings

A few numbers are fixed, because a wrong value could only do harm: a lease or a claim lasts from
1 minute to 24 hours, a pause with an end lasts at most 7 days, a request to wake is given up after
an hour, and a drill leaves the host off for one minute.
"""

# What the tables with several kinds are for. The others are described where they are declared.
ABOUT = {
    '[host.power]': 'How the host is switched on, and how hostnap sees that it is off.',
    '[[backup.window.job]]': 'One thing to save in this window.',
    '[[front]]': 'An address of the controller that wakes the host when somebody uses it.'}

GUIDES = {
    'host.power': ('Power', 'power.md'), 'host.gpu': ('Sharing graphics cards', 'gpu-claims.md'),
    'host.check': ('Your own checks', 'faq.md#can-hostnap-ask-a-program-of-mine-whether-the-host-is-busy'),
    'backup': ('Backups', 'backups.md'), 'front': ('Wake fronts', 'wake-fronts.md'),
    'answer': ('Answering for a sleeping machine', 'wake-fronts.md#answering-for-a-sleeping-machine'),
    'api': ('HTTP interface', 'api.md'), 'notify': ('Alerts', 'monitoring.md#alerts')}

POSSIBLE = {'cipher_suite': '`3`, `17`'}


def _allowed(read: Any) -> str:
    """The range or the choices, as the reader itself names them when it is given nonsense."""
    for nonsense in (10**15, -1, '?', [10**15], ['?']):
        try:
            read(nonsense)
        except BadConfig as problem:
            if problem.hint.endswith('999999999.'):
                return 'number of a guest'
            if problem.hint.startswith('It must be from '):
                return problem.hint.removeprefix('It must be from ').rstrip('.')
            if problem.hint.startswith('Use one of: '):
                return ', '.join(f'`{one}`' for one in
                                 problem.hint.removeprefix('Use one of: ').rstrip('.').split(', '))
    if read is config._yes_no:
        return '`true`, `false`'
    return ''


def _default(kind: type[Any], attribute: str, spec: Any) -> str:
    if spec.inherit:
        return f'as `{spec.inherit}`'
    if spec.derive:
        return 'worked out'
    default = next(one.default for one in fields(kind) if one.name == attribute)
    if default is MISSING:
        return '**needed**'
    written = config._written(default, spec.unit)
    return written.strip('()') if written in ('(not set)', 'every day') else f'`{written}`'


def _rows(kind: type[Any], names: frozenset[str]) -> Iterator[str]:
    for attribute, key, spec in config._specs(kind):
        if isinstance(spec, config._Setting) and key in names:
            cells = (f'`{key}`', spec.doc, _default(kind, attribute, spec),
                     POSSIBLE.get(key) or _allowed(spec.read))
            yield '| ' + ' | '.join(cell.replace('|', '\\|') for cell in cells) + ' |'


def _names(kind: type[Any]) -> frozenset[str]:
    return frozenset(key for _, key, spec in config._specs(kind) if isinstance(spec, config._Setting))


def _table(kind: type[Any], names: frozenset[str]) -> list[str]:
    return ['| Setting | Meaning | If left out | Possible |', '| --- | --- | --- | --- |',
            *_rows(kind, names)]


def _about(kind: type[Any], title: str) -> str:
    """The description of the class, without the name of the table in front of it."""
    text = ABOUT.get(title) or ' '.join((kind.__doc__ or '').split()).removeprefix(f'{title}: ')
    return f'{text[:1].upper()}{text[1:]}'.replace('``', '`')


def _section(spec: Any, header: str) -> list[str]:
    """One table of the file with everything below it."""
    first = spec.kinds[0]
    shared = frozenset.intersection(*(_names(kind) for kind in spec.kinds))
    title = f'[[{header}]]' if spec.many else f'[{header}]'
    lines = ['', f'## `{title}`', '', _about(first, title), '']
    if header in GUIDES:
        lines[-2] += ' Guide: [{}]({}).'.format(*GUIDES[header])
    if not spec.tag:
        lines = [*lines, *_table(first, shared)] if shared else lines[:-1]
    else:
        choices = ', '.join(f'`{getattr(kind, spec.tag)}`' for kind in spec.kinds)
        lines += [f'`{spec.tag}` decides which other settings there are. It is one of {choices}.', '',
                  *_table(first, shared)]
        for kind in spec.kinds:
            lines += ['', f'### `{title}` with `{spec.tag} = "{getattr(kind, spec.tag)}"`', '',
                      *_table(kind, _names(kind) - shared)]
    below = {key: part for kind in spec.kinds for _, key, part in config._specs(kind)
             if isinstance(part, config._Table)}
    for key, part in below.items():
        lines += _section(part, f'{header}.{key}')
    return lines


def page() -> str:
    lines = [INTRODUCTION.rstrip('\n')]
    for _, key, spec in config._specs(config.Config):
        lines += _section(spec, key)
    return '\n'.join([*lines, ENDING.rstrip('\n')]) + '\n'


def main(argv: list[str]) -> int:
    if argv not in ([], ['--check']):
        print(__doc__)
        return 2
    if not argv:
        PAGE.write_text(page(), encoding='utf-8', newline='\n')
        return 0
    if PAGE.read_text(encoding='utf-8') == page():
        return 0
    print('docs/configuration.md is out of date. Run: PYTHONPATH=src python3 docs/generate_configuration.py')
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
