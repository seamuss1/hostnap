"""The part of the POSIX shell that commands sent over SSH need.

A script runs as a generator: it yields the seconds it has to wait and returns its exit status.
The same code therefore serves an ssh client that waits for the answer and a systemd unit that
runs in the background. Anything outside the supported part raises ``Unsupported``: a simulator
that guesses would hide mistakes.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field

Steps = Generator[float, None, int]

_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_RESERVED = frozenset({'if', 'then', 'elif', 'else', 'fi', '{', '}', '!'})
_REFUSED = frozenset({'for', 'while', 'until', 'case', 'function', 'select', '[['})


class Unsupported(Exception):
    """The script uses something this shell does not know. Not a fault of the simulated machine."""


@dataclass
class Output:
    out: list[str] = field(default_factory=list)
    err: list[str] = field(default_factory=list)

    def say(self, text: str) -> None:
        self.out.append(text + '\n')

    def complain(self, text: str) -> None:
        self.err.append(text + '\n')


# Runs one program: (argv, stdin, output) -> steps. An unknown program ends with status 127.
Launcher = Callable[[list[str], str, Output], Steps]


@dataclass(frozen=True)
class _Part:
    kind: str               # 'text', 'variable' or 'command'
    value: str
    quoted: bool
    default: str = ''


_Word = tuple[_Part, ...]


@dataclass(frozen=True)
class _Token:
    kind: str               # 'word', 'operator' or 'redirect'
    text: str = ''
    word: _Word = ()


# --- reading a script

class _Lexer:
    def __init__(self, script: str) -> None:
        self.text = script
        self.at = 0

    def tokens(self) -> list[_Token]:
        found: list[_Token] = []
        while self.at < len(self.text):
            char = self.text[self.at]
            if char in ' \t':
                self.at += 1
            elif self.text.startswith('\\\n', self.at):
                self.at += 2
            elif char == '#':
                end = self.text.find('\n', self.at)
                self.at = len(self.text) if end < 0 else end
            elif char == '\n':
                self.at += 1
                found.append(_Token('operator', ';'))
            elif redirect := re.compile(r'([012]?)(>>|>|<)(&[012]|\s*[^\s;&|<>()]+)').match(
                    self.text, self.at):
                self.at = redirect.end()
                found.append(_Token('redirect', f'{redirect[1]}{redirect[2]}{redirect[3].strip()}'))
            elif self.text[self.at:self.at + 2] in ('&&', '||'):
                found.append(_Token('operator', self.text[self.at:self.at + 2]))
                self.at += 2
            elif char in ';()':
                self.at += 1
                found.append(_Token('operator', char))
            elif char in '&|<>`':
                raise Unsupported(f'shell syntax {char!r} in {self.text!r}')
            else:
                found.append(_Token('word', word=self._word()))
        return found

    def _word(self) -> _Word:
        parts: list[_Part] = []
        while self.at < len(self.text) and self.text[self.at] not in ' \t\n;&|()<>':
            char = self.text[self.at]
            if char == "'":
                end = self._find("'", self.at + 1)
                parts.append(_Part('text', self.text[self.at + 1:end], True))
                self.at = end + 1
            elif char == '"':
                self.at += 1
                parts.append(_Part('text', '', True))   # "" is a word, unlike nothing at all
                while self._peek() != '"':
                    parts.append(self._piece('"$\\', quoted=True))
                self.at += 1
            else:
                parts.append(self._piece('\'"$\\ \t\n;&|()<>', quoted=False))
        return tuple(parts)

    def _piece(self, stops: str, *, quoted: bool) -> _Part:
        char = self._peek()
        if char == '\\':
            following = self.text[self.at + 1:self.at + 2]
            self.at += 2
            if quoted and following not in ('"', '$', '\\', '`'):
                return _Part('text', '\\' + following, True)
            return _Part('text', following, True)
        if char == '`':
            raise Unsupported('backquotes')
        if char == '$':
            return self._expansion(quoted)
        start = self.at
        while self.at < len(self.text) and self.text[self.at] not in stops:
            self.at += 1
        return _Part('text', self.text[start:self.at], quoted)

    def _expansion(self, quoted: bool) -> _Part:
        self.at += 1
        if self._peek() == '(':
            start = self.at + 1
            self.at = self._closing(start)
            return _Part('command', self.text[start:self.at - 1], quoted)
        if self._peek() == '{':
            end = self._find('}', self.at)
            inner = re.fullmatch(r'([A-Za-z_][A-Za-z0-9_]*|[?])(?::-(.*))?', self.text[self.at + 1:end])
            if inner is None:
                raise Unsupported(f'expansion {self.text[self.at - 1:end + 1]!r}')
            self.at = end + 1
            return _Part('variable', inner[1], quoted, inner[2] or '')
        if self._peek() == '?':
            self.at += 1
            return _Part('variable', '?', quoted)
        name = _NAME.match(self.text, self.at)
        if name is None:
            return _Part('text', '$', quoted)
        self.at = name.end()
        return _Part('variable', name[0], quoted)

    def _closing(self, start: int) -> int:
        """The position after the parenthesis that closes the one before ``start``."""
        depth, quote, at = 1, '', start
        while at < len(self.text):
            char = self.text[at]
            if quote:
                if char == quote:
                    quote = ''
            elif char in '\'"':
                quote = char
            elif char == '(':
                depth += 1
            elif char == ')':
                depth -= 1
                if depth == 0:
                    return at + 1
            at += 1
        raise Unsupported(f'unfinished $( in {self.text!r}')

    def _peek(self) -> str:
        if self.at >= len(self.text):
            raise Unsupported(f'unfinished quote in {self.text!r}')
        return self.text[self.at]

    def _find(self, wanted: str, start: int) -> int:
        end = self.text.find(wanted, start)
        if end < 0:
            raise Unsupported(f'missing {wanted!r} in {self.text!r}')
        return end


@dataclass(frozen=True)
class _Simple:
    assignments: tuple[tuple[str, _Word], ...]
    words: tuple[_Word, ...]
    redirects: tuple[str, ...]


@dataclass(frozen=True)
class _List:
    items: tuple[tuple[str, _Node], ...]     # ('', first), ('&&', next), (';', next) ...


@dataclass(frozen=True)
class _If:
    branches: tuple[tuple[_List, _List], ...]
    otherwise: _List | None


@dataclass(frozen=True)
class _Not:
    node: _Node


_Node = _Simple | _List | _If | _Not


def _plain(token: _Token) -> str:
    """The text of an unquoted word without expansions, which may be a reserved word."""
    if len(token.word) == 1 and token.word[0].kind == 'text' and not token.word[0].quoted:
        return token.word[0].value
    return ''


class _Parser:
    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.at = 0

    def script(self) -> _List:
        parsed = self._list(frozenset())
        if self.at < len(self.tokens):
            raise Unsupported(f'unexpected {self._describe()}')
        return parsed

    def _describe(self) -> str:
        token = self.tokens[self.at]
        return repr(token.text or _plain(token))

    def _next_is(self, *texts: str) -> bool:
        if self.at >= len(self.tokens):
            return False
        token = self.tokens[self.at]
        return (token.text if token.kind == 'operator' else _plain(token)) in texts

    def _expect(self, text: str) -> None:
        if not self._next_is(text):
            raise Unsupported(f'expected {text!r} in a script')
        self.at += 1

    def _list(self, closers: frozenset[str]) -> _List:
        items: list[tuple[str, _Node]] = []
        link = ''
        while True:
            while self._next_is(';'):
                self.at += 1
                link = link if link in ('&&', '||') else ';'
            if self.at >= len(self.tokens) or self._next_is(*closers, ')'):
                break
            items.append((link, self._command()))
            link = ''
            if self._next_is('&&', '||'):
                link = self.tokens[self.at].text
                self.at += 1
        if link in ('&&', '||'):
            raise Unsupported(f'nothing follows {link}')
        return _List(tuple(items))

    def _command(self) -> _Node:
        if self._next_is('!'):
            self.at += 1
            return _Not(self._command())
        for opening, closing in (('{', '}'), ('(', ')')):
            if self._next_is(opening):
                self.at += 1
                inner = self._list(frozenset({closing}))
                self._expect(closing)
                return inner
        if self._next_is('if'):
            return self._if()
        return self._simple()

    def _if(self) -> _If:
        branches = []
        self.at += 1
        while True:
            condition = self._list(frozenset({'then'}))
            self._expect('then')
            branches.append((condition, self._list(frozenset({'elif', 'else', 'fi'}))))
            if not self._next_is('elif'):
                break
            self.at += 1
        otherwise = None
        if self._next_is('else'):
            self.at += 1
            otherwise = self._list(frozenset({'fi'}))
        self._expect('fi')
        return _If(tuple(branches), otherwise)

    def _simple(self) -> _Simple:
        assignments: list[tuple[str, _Word]] = []
        words: list[_Word] = []
        redirects: list[str] = []
        while self.at < len(self.tokens) and self.tokens[self.at].kind != 'operator':
            token = self.tokens[self.at]
            self.at += 1
            if token.kind == 'redirect':
                redirects.append(token.text)
                continue
            first = token.word[0]
            assignment = re.match(r'([A-Za-z_][A-Za-z0-9_]*)=', first.value)
            if not words and first.kind == 'text' and not first.quoted and assignment:
                rest = _Part('text', first.value[assignment.end():], False)
                assignments.append((assignment[1], (rest, *token.word[1:])))
                continue
            if not words and _plain(token) in _REFUSED | _RESERVED:
                raise Unsupported(f'shell keyword {_plain(token)!r}')
            words.append(token.word)
        if not (words or assignments):
            raise Unsupported('an empty command')
        return _Simple(tuple(assignments), tuple(words), tuple(redirects))


# --- running it

class _Exit(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class Shell:
    """One shell process: its variables, its input and where its output goes."""

    def __init__(self, launch: Launcher, output: Output, *, stdin: str = '',
                 variables: Mapping[str, str] | None = None) -> None:
        self._launch = launch
        self._output = output
        self._stdin = stdin
        self._variables = dict(variables or {})
        self._status = 0

    def run(self, script: str) -> Steps:
        try:
            yield from self._node(_Parser(_Lexer(script).tokens()).script(), self._output)
        except _Exit as leaving:
            return leaving.status
        return self._status

    def _node(self, node: _Node, output: Output) -> Generator[float]:
        match node:
            case _Simple():
                yield from self._simple(node, output)
            case _Not():
                yield from self._node(node.node, output)
                self._status = int(self._status == 0)
            case _If():
                yield from self._if(node, output)
            case _List():
                for link, item in node.items:
                    skipped = {'&&': self._status != 0, '||': self._status == 0}.get(link, False)
                    if not skipped:
                        yield from self._node(item, output)

    def _if(self, node: _If, output: Output) -> Generator[float]:
        for condition, body in node.branches:
            yield from self._node(condition, output)
            if self._status == 0:
                yield from self._node(body, output)
                return
        self._status = 0
        if node.otherwise is not None:
            yield from self._node(node.otherwise, output)

    def _simple(self, node: _Simple, output: Output) -> Generator[float]:
        target = _redirected(node.redirects, output)
        argv: list[str] = []
        for word in node.words:
            argv += yield from self._expand(word, target)
        values: dict[str, str] = {}
        for name, word in node.assignments:
            values[name] = ''.join((yield from self._expand(word, target, split=False)))
        if not argv:            # the status is that of a command inside $( ), if there was one
            self._variables.update(values)
            asked = any(part.kind == 'command' for _, word in node.assignments for part in word)
            self._status = self._status if asked else 0
        elif argv[0] == 'exit':
            raise _Exit(int(argv[1]) if len(argv) > 1 else self._status)
        elif argv[0] == 'set':
            raise Unsupported('the shell command "set"')
        else:
            if argv[0] == 'exec':
                argv = argv[1:]
            self._status = yield from self._launch(argv, self._stdin, target)

    def _expand(self, word: _Word, output: Output, *,
                split: bool = True) -> Generator[float, None, list[str]]:
        fields: list[str] = ['']
        present = False
        for part in word:
            if part.kind == 'text':
                text = part.value
            elif part.kind == 'variable':
                text = str(self._status) if part.value == '?' else self._variables.get(part.value, '')
                text = text or part.default
            else:
                text = yield from self._substitute(part.value, output)
            if part.quoted or part.kind == 'text' or not split:
                fields[-1] += text
                present = present or part.quoted or bool(text)
                continue
            pieces = text.split()
            if pieces:
                present = True
                if text[0].isspace() and fields[-1]:
                    fields.append('')
                fields[-1] += pieces[0]
                fields += pieces[1:]
                if text[-1].isspace():
                    fields.append('')
        if split and not present:
            return []
        return fields if fields[-1] or len(fields) == 1 else fields[:-1]

    def _substitute(self, script: str, output: Output) -> Generator[float, None, str]:
        captured = Output(err=output.err)
        inner = Shell(self._launch, captured, stdin=self._stdin, variables=self._variables)
        self._status = yield from inner.run(script)
        return ''.join(captured.out).rstrip('\n')


def _redirected(redirects: tuple[str, ...], output: Output) -> Output:
    out, err = output.out, output.err
    for redirect in redirects:
        if redirect in ('>/dev/null', '1>/dev/null', '>>/dev/null'):
            out = []
        elif redirect in ('2>/dev/null', '2>>/dev/null'):
            err = []
        elif redirect == '2>&1':
            err = out
        elif redirect in ('>&2', '1>&2'):
            out = err
        elif redirect != '</dev/null':
            raise Unsupported(f'redirection {redirect!r}')
    return Output(out, err)
