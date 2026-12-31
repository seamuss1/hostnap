"""The page a browser gets while the service is not there, and the answers for programs.

The page never reloads by itself while it waits: a reload looks like a visit, so a forgotten tab
would wake the host again and again. It asks a passive address instead, and reloads once when the
service is up. It needs nothing from elsewhere and does not pretend to be the service.
"""
from __future__ import annotations

import html
import json
import secrets
from collections.abc import Sequence

from .message import Header, Reply
from .service import State, View

PREFIX = '/.hostnap/'                  # answered by the front, never passed on
STATUS_PATH = PREFIX + 'status'
WAKE_PATH = PREFIX + 'wake'
MARK = 'x-hostnap'                     # a header no page of another site can send unasked
RETRY_S = 10

_TITLES = {State.READY: 'It is ready', State.ASLEEP: 'It is asleep', State.WAKING: 'It is starting',
           State.BUSY: 'It has to wait', State.FAILED: 'It did not start',
           State.UNAVAILABLE: 'It does not answer', State.UNCHECKED: 'One moment'}


def status(view: View, service: str) -> dict[str, object]:
    return {'service': service, 'state': view.state.value, 'title': _TITLES[view.state], 'text': view.text,
            'elapsed_s': None if view.elapsed_s is None else round(view.elapsed_s), 'over': view.over}


def as_json(view: View, service: str, code: int = 200, **extra: object) -> Reply:
    found = status(view, service)
    found.update(extra)
    return Reply(code, json.dumps(found).encode() + b'\n', 'application/json',
                 _signs(view) if code == 503 else ())


def as_text(view: View, code: int = 503) -> Reply:
    return Reply(code, f'{view.text}\n'.encode(), headers=_signs(view))


def as_page(view: View, service: str) -> Reply:
    """503 and never 200, so that no monitor and no cache takes this for the service."""
    nonce = secrets.token_urlsafe(16)
    found = status(view, service)
    text = _PAGE
    for name, value in {'nonce': nonce, 'service': service, 'title': str(found['title']),
                        'text': view.text, 'status': json.dumps(found)}.items():
        text = text.replace('{{' + name + '}}', html.escape(value))
    policy = (f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
              "connect-src 'self'; base-uri 'none'; form-action 'none'")
    return Reply(503, text.encode(), 'text/html; charset=utf-8',
                 [*_signs(view), ('Content-Security-Policy', policy), ('Referrer-Policy', 'same-origin')])


def _signs(view: View) -> Sequence[Header]:
    return [('Retry-After', str(RETRY_S)), ('X-Hostnap-State', view.state.value)]


_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{{service}} - hostnap</title>
<style nonce="{{nonce}}">
:root { color-scheme: light dark; --back: #f4f5f7; --card: #fff; --text: #1c2330; --soft: #596273;
  --line: #d9dde4; --mark: #2f6fdb; --on-mark: #fff; }
@media (prefers-color-scheme: dark) {
  :root { --back: #14171c; --card: #1d2127; --text: #e8eaee; --soft: #a3abb8; --line: #333a44;
    --mark: #7fb0ff; --on-mark: #10141a; }
}
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 1rem;
  background: var(--back); color: var(--text); font: 1rem/1.5 system-ui, sans-serif; }
main { width: 100%; max-width: 28rem; padding: 2rem; background: var(--card);
  border: 1px solid var(--line); border-radius: .75rem; }
h1 { margin: 0 0 .5rem; font-size: 1.4rem; line-height: 1.3; }
p { margin: 0 0 1rem; overflow-wrap: anywhere; }
.soft { color: var(--soft); font-size: .875rem; }
footer { margin-top: 1.5rem; }
footer p { margin: 0; }
.bar { height: .25rem; margin: 1.25rem 0; border-radius: 1rem; background: var(--line); overflow: hidden; }
.bar::after { content: ""; display: block; width: 30%; height: 100%; border-radius: inherit;
  background: var(--mark); animation: go 1.8s ease-in-out infinite alternate; }
@keyframes go { from { margin-left: 0; } to { margin-left: 70%; } }
@media (prefers-reduced-motion: reduce) { .bar::after { animation: none; width: 100%; opacity: .5; } }
button { padding: .6rem 1.1rem; border: 0; border-radius: .5rem; background: var(--mark);
  color: var(--on-mark); font: inherit; cursor: pointer; }
button:focus-visible { outline: 3px solid var(--text); outline-offset: 2px; }
button:disabled { opacity: .6; cursor: default; }
[hidden] { display: none; }
</style>
</head>
<body>
<main data-status="{{status}}">
<p class="soft">{{service}}</p>
<div role="status">
<h1 id="title">{{title}}</h1>
<p id="text">{{text}}</p>
</div>
<div class="bar" id="bar" hidden></div>
<button type="button" id="button" hidden>Wake it up</button>
<footer class="soft">
<p id="elapsed"></p>
<p>This page comes from hostnap, which looks after the server.</p>
<noscript><p>Without JavaScript this page cannot follow the start. Reload it in a few minutes.</p></noscript>
</footer>
</main>
<script nonce="{{nonce}}">
'use strict';
const at = id => document.getElementById(id);
const KEY = 'hostnap-reloaded';
let since = null, timer = null, button = 'wake';

function show(now) {
  at('title').textContent = now.title;
  at('text').textContent = now.text;
  const moving = now.state === 'waking' || now.state === 'busy' || now.state === 'unchecked';
  at('bar').hidden = !moving;
  since = moving && now.elapsed_s !== null ? Date.now() - now.elapsed_s * 1000 : null;
  button = now.state === 'ready' ? 'open' : 'wake';
  at('button').textContent = button === 'open' ? 'Open it'
    : now.state === 'failed' ? 'Try again' : 'Wake it up';
  at('button').hidden = moving;
}

function tick() {
  const seconds = since === null ? 0 : Math.max(0, Math.round((Date.now() - since) / 1000));
  at('elapsed').textContent = since === null ? '' : 'Waiting for ' + Math.floor(seconds / 60) + ' min '
    + String(seconds % 60).padStart(2, '0') + ' s.';
}

function reloadedLately() {
  try {
    if (Date.now() - Number(sessionStorage.getItem(KEY)) < 120000) return true;
    sessionStorage.setItem(KEY, String(Date.now()));
    return false;
  } catch { return true; }
}

async function ask(path, options) {
  clearTimeout(timer);
  let pause = 5000;
  try {
    const answer = await fetch(path, {cache: 'no-store', ...options});
    if (!answer.ok) pause = 30000;      // time to read why it was refused
    const now = await answer.json();
    if (now.state === 'ready' && !reloadedLately()) { location.reload(); return; }
    show(now);
  } catch {
    at('title').textContent = 'No connection';
    at('text').textContent = 'The machine that looks after the server does not answer. Trying again.';
  }
  at('button').disabled = false;
  timer = setTimeout(ask, pause, '/.hostnap/status');
}

at('button').addEventListener('click', () => {
  if (button === 'open') { location.reload(); return; }
  at('button').disabled = true;
  ask('/.hostnap/wake', {method: 'POST', headers: {'X-Hostnap': 'wake'}});
});
show(JSON.parse(document.querySelector('main').dataset.status));
setInterval(tick, 1000);
timer = setTimeout(ask, 3000, '/.hostnap/status');
</script>
</body>
</html>
"""
