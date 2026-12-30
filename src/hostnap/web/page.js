'use strict';
// Fetches the page itself again, so that there is one way to write it and one right to read it.
const EVERY_MS = 10000;
const content = document.getElementById('content');
const lost = document.getElementById('lost');
let timer = 0;

async function look() {
  clearTimeout(timer);
  if (!document.hidden) {
    try {
      const answer = await fetch('/', {cache: 'no-store', signal: AbortSignal.timeout(EVERY_MS)});
      if (!answer.ok) throw new Error('no page');
      show(await answer.text());
      lost.hidden = true;
    } catch {
      lost.hidden = false;
    }
  }
  timer = setTimeout(look, EVERY_MS);
}

function show(page) {
  // Only the content: the policy of this page would complain about the style of the other one.
  const start = page.indexOf('<main id="content">');
  const end = page.indexOf('</main>', start);
  if (start < 0 || end < 0) throw new Error('another page');
  const next = new DOMParser().parseFromString(page.slice(start, end), 'text/html').querySelector('main');
  const before = document.querySelector('h1').textContent;
  content.replaceChildren(...next.childNodes);
  const now = document.querySelector('h1').textContent;
  document.title = now;
  // Read out only what is news, not the whole page every ten seconds.
  if (now !== before) document.getElementById('news').textContent = now;
}

document.addEventListener('visibilitychange', () => { if (!document.hidden) look(); });
timer = setTimeout(look, EVERY_MS);
