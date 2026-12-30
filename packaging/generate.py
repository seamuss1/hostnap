"""Writes the files that follow from others: the manual pages and the completion from the command
line itself, and the Debian changelog from CHANGELOG.md.

    PYTHONPATH=src python3 packaging/generate.py man FOLDER
    PYTHONPATH=src python3 packaging/generate.py completion FILE
    PYTHONPATH=src python3 packaging/generate.py debian-changelog FILE

The same source always gives the same files, so nothing in them depends on the present day.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

from hostnap import __version__
from hostnap.cli import build_parser

ROOT = Path(__file__).resolve().parent.parent
RELEASE = re.compile(r'^## (\d+\.\d+\.\d+) - (\d{4}-\d{2}-\d{2})$', re.MULTILINE)
COMMON_USAGE = re.compile(r' \[(-h|--json|--server PLACE|--token-file FILE)\]')
MAINTAINER = re.compile(r'^Maintainer: (.+)$', re.MULTILINE)


# --- what the command line knows about itself ----------------------------------------------------

@dataclass
class Option:
    """``value`` is what stands behind it: '' for nothing. ``choices`` are the possible values."""
    names: tuple[str, ...]
    value: str
    help: str
    choices: tuple[str, ...] = ()


@dataclass
class Command:
    """One command, or a group of them. ``path`` is ('lease', 'acquire') for example."""
    path: tuple[str, ...]
    usage: str
    description: str
    epilog: str
    options: list[Option] = field(default_factory=list)
    arguments: list[Option] = field(default_factory=list)
    commands: list[Command] = field(default_factory=list)

    def everything(self) -> Iterator[Command]:
        yield self
        for command in self.commands:
            yield from command.everything()


def read_command(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> Command:
    usage = ' '.join(parser.format_usage().split()).removeprefix('usage: ')
    command = Command(path, usage, ' '.join((parser.description or '').split()), parser.epilog or '')
    formatter = parser._get_formatter()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            command.commands = [read_command(one, (*path, name)) for name, one in action.choices.items()]
        elif action.help != argparse.SUPPRESS:
            text = formatter._expand_help(action) if action.help else ''
            takes_value = action.nargs != 0
            option = Option(tuple(action.option_strings), str(action.metavar or '') if takes_value else '',
                            text, tuple(str(one) for one in action.choices or ()))
            (command.options if action.option_strings else command.arguments).append(option)
    return command


def hostnap_command() -> Command:
    return read_command(build_parser())


def hostnapd_command() -> Command:
    """The parser of the daemon is made inside its main function, so it is caught there."""
    from hostnap import daemon

    class Caught(Exception):
        pass

    def catch(parser: argparse.ArgumentParser, *_: object) -> None:
        raise Caught(parser)
    with mock.patch.object(argparse.ArgumentParser, 'parse_args', catch):
        try:
            daemon.main([])
        except Caught as caught:
            return read_command(caught.args[0])
    raise AssertionError('hostnapd no longer uses argparse')


# --- the changelog -------------------------------------------------------------------------------

def newest_release(changelog: str) -> tuple[str, date]:
    found = RELEASE.search(changelog)
    if found is None:
        raise SystemExit('CHANGELOG.md has no line like "## 1.2.3 - 2026-01-31".')
    return found[1], date.fromisoformat(found[2])


def debian_changelog(changelog: str, control: str) -> str:
    """Only the newest version: Debian's tools want its number and its date from there."""
    version, day = newest_release(changelog)
    maintainer = MAINTAINER.search(control)
    if version != __version__ or maintainer is None:
        raise SystemExit(f'CHANGELOG.md begins with {version}, but this is hostnap {__version__}.')
    at = format_datetime(datetime.combine(day, time(), UTC))
    return (f'hostnap ({version}) unstable; urgency=medium\n\n  * See CHANGELOG.md for what has changed.\n\n'
            f' -- {maintainer[1]}  {at}\n')


# --- manual pages --------------------------------------------------------------------------------

EXIT_CODES = (
    ('0', 'Done.'),
    ('1', 'It failed, or could not be confirmed.'),
    ('2', 'It was refused, the command was used wrongly, or the configuration has a mistake.'),
    ('3', 'The service cannot be reached.'),
    ('130', 'You ended it with Ctrl-C.'))
DAEMON_EXIT_CODES = (
    ('0', 'It was asked to stop, or the check found nothing.'),
    ('1', 'It failed. Another start may help, and systemd does that.'),
    ('2', 'The configuration has a mistake, or another hostnapd runs. Another start does not help.'))
ENVIRONMENT = (
    ('HOSTNAP_SERVER', 'Socket or address of the service, if there is no --server.'),
    ('HOSTNAP_TOKEN_FILE', 'File with the token for an address, if there is no --token-file.'),
    ('NO_COLOR', 'If it is set, the output has no colours.'))
FILES = (
    ('/etc/hostnap/hostnap.toml', 'The configuration. "hostnap setup" writes it, and "hostnap config show" '
                                  'explains every setting.'),
    ('/var/lib/hostnap', 'What hostnap knows and has done. Only the service may read it.'),
    ('/run/hostnap/api.sock', 'The socket between the command and the service. Members of the group hostnap '
                              'may use it.'),
    ('/run/hostnap/hostnap.prom', 'The state in the format of Prometheus, for your monitoring.'))


def roff(text: str) -> str:
    text = text.replace('\\', '\\e').replace('-', '\\-')
    return '\n'.join(f'\\&{line}' if line[:1] in ('.', "'") else line for line in text.split('\n'))


def _paragraphs(rows: tuple[tuple[str, str], ...]) -> list[str]:
    return [line for term, text in rows for line in ('.TP', f'.B {roff(term)}', roff(text))]


def _example(epilog: str) -> list[str]:
    lines = []
    for part in epilog.split('\n\n'):
        if part.startswith('Example:\n'):
            lines += ['.PP', 'Example:', '.PP', '.nf', *(roff(line) for line in part.split('\n')[1:]), '.fi']
        elif part:
            lines += ['.PP', roff(' '.join(part.split()))]
    return lines


def _options(command: Command, leave_out: frozenset[str]) -> list[str]:
    lines = []
    for one in (*command.arguments, *command.options):
        if leave_out & set(one.names):
            continue
        names = ', '.join(f'\\fB{roff(name)}\\fR' for name in one.names)
        value = f'\\fI{roff(one.value)}\\fR' if one.value else ''
        lines += ['.TP', ' '.join(part for part in (names, value) if part), roff(one.help or one.value)]
    return lines


def _head(name: str, section: int, what: str) -> list[str]:
    _, day = newest_release((ROOT / 'CHANGELOG.md').read_text(encoding='utf-8'))
    return [f'.TH {name.upper()} {section} {day.isoformat()} "hostnap {__version__}" "hostnap"',
            '.nh', '.ad l', '.SH NAME', f'{name} \\- {roff(what)}']


def manual_of_command(top: Command) -> str:
    # The options that every command has are explained once.
    common = frozenset(name for option in top.options for name in option.names)
    lines = [*_head('hostnap', 1, 'let a Proxmox VE host sleep, and wake it on demand'),
             '.SH SYNOPSIS', '.B hostnap', roff('[OPTIONS] COMMAND ...'),
             '.SH DESCRIPTION', roff(top.description), *_example(top.epilog),
             '.SH OPTIONS', 'These may stand before the command or behind it.', *_options(top, frozenset()),
             '.SH COMMANDS']
    for command in top.everything():
        if command.commands:
            continue
        usage = COMMON_USAGE.sub('', command.usage)
        lines += [f'.SS {roff(" ".join(command.path))}', roff(command.description), '.PP',
                  roff(usage), *_options(command, common), *_example(command.epilog)]
    lines += ['.SH EXIT STATUS', *_paragraphs(EXIT_CODES),
              '.PP', roff('"hostnap claim run" ends with the code of the command that it ran.'),
              '.SH ENVIRONMENT', *_paragraphs(ENVIRONMENT), '.SH FILES', *_paragraphs(FILES),
              '.SH SEE ALSO', '.BR hostnapd (8)']
    return '\n'.join(lines) + '\n'


def manual_of_daemon(top: Command) -> str:
    lines = [*_head('hostnapd', 8, 'the service that looks after a Proxmox VE host'),
             '.SH SYNOPSIS', roff(top.usage), '.SH DESCRIPTION', roff(top.description),
             '.PP', 'It can be stopped or killed at any moment. The next start goes on where it was.',
             '.SH OPTIONS', *_options(top, frozenset()),
             '.SH EXIT STATUS', *_paragraphs(DAEMON_EXIT_CODES), '.SH FILES', *_paragraphs(FILES),
             '.SH SEE ALSO', '.BR hostnap (1)']
    return '\n'.join(lines) + '\n'


# --- completion ----------------------------------------------------------------------------------

COMPLETION = '''\
# Completion of the "hostnap" command for bash. Written by packaging/generate.py.
_hostnap() {
    local here=${COMP_WORDS[COMP_CWORD]} before=${COMP_WORDS[COMP_CWORD-1]}
    local command='' words='' options='' word is_value=''
    COMPREPLY=()
    for word in "${COMP_WORDS[@]:1:COMP_CWORD-1}"; do
        if [[ $word == -- ]]; then
            # Behind it stands a command of the owner.
            compopt -o default
            mapfile -t COMPREPLY < <(compgen -c -- "$here")
            return
        elif [[ -n $is_value ]]; then
            is_value=''
        else
            case "$word" in
                @VALUED@) is_value=yes ;;
                -*) ;;
                *) case "$command $word" in
                    @COMMANDS@) command="${command:+$command }$word" ;;
                esac ;;
            esac
        fi
    done
    if [[ -n $is_value ]]; then
        case "$before" in
@VALUES@
        esac
        [[ -z $words ]] || mapfile -t COMPREPLY < <(compgen -W "$words" -- "$here")
        return
    fi
    case "$command" in
@TABLE@
    esac
    [[ $here != -* ]] || words=$options
    mapfile -t COMPREPLY < <(compgen -W "$words" -- "$here")
}
complete -F _hostnap hostnap
'''


def completion(top: Command) -> str:
    commands = list(top.everything())
    valued = {name: option for command in commands for option in command.options if option.value
              for name in option.names}
    values = []
    for name, option in sorted(valued.items()):
        if option.choices:
            values.append(f"            {name}) words='{' '.join(option.choices)}' ;;")
        elif option.value in ('FILE', 'FOLDER', 'PLACE'):
            values.append(f'            {name}) compopt -o default ;;')
    table = []
    for one in commands:
        words = ' '.join(sub.path[-1] for sub in one.commands)
        options = ' '.join(name for option in one.options for name in option.names)
        table.append(f"        '{' '.join(one.path)}')\n            words='{words}'\n"
                     f"            options='{options}' ;;")
    known = '|'.join(f"'{' '.join(one.path[:-1])} {one.path[-1]}'" for one in commands if one.path)
    return (COMPLETION.replace('@VALUED@', '|'.join(sorted(valued))).replace('@VALUES@', '\n'.join(values))
            .replace('@COMMANDS@', known).replace('@TABLE@', '\n'.join(table)))


# --- the command ---------------------------------------------------------------------------------

def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8', newline='\n')


def main(what: str, where: str) -> None:
    os.environ.update(COLUMNS='100', NO_COLOR='1')
    target = Path(where)
    if what == 'man':
        _write(target / 'hostnap.1', manual_of_command(hostnap_command()))
        _write(target / 'hostnapd.8', manual_of_daemon(hostnapd_command()))
    elif what == 'completion':
        _write(target, completion(hostnap_command()))
    elif what == 'debian-changelog':
        _write(target, debian_changelog((ROOT / 'CHANGELOG.md').read_text(encoding='utf-8'),
                                        (ROOT / 'packaging/debian/control').read_text(encoding='utf-8')))
    else:
        raise SystemExit(f'"{what}" is not known. Use man, completion or debian-changelog.')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(sys.argv[1], sys.argv[2])
