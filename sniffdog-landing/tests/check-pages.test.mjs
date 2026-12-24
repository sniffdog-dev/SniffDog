// node --test tests/check-pages.test.mjs
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { test } from 'node:test';
import { checkPages } from '../scripts/check-pages.mjs';

function site(files) {
  const dir = mkdtempSync(join(tmpdir(), 'pages-'));
  for (const [name, text] of Object.entries(files)) { mkdirSync(dirname(join(dir, name)), { recursive: true }); writeFileSync(join(dir, name), text); }
  try { return checkPages(dir); } finally { rmSync(dir, { recursive: true, force: true }); }
}

test('links to pages, parts, files and our own address that are there are fine', () => {
  assert.deepEqual(site({
    'index.html': '<main><h1 id="top">A</h1><a href="/docs#cost">x</a><a href="#top">y</a><a href="https://sniffdog.dev/docs">z</a><a href="/a.mp4#t=6">v</a><a href="?code=X#top">w</a><a href="mailto:a@b.c">m</a><img src="/p.png" alt=""></main>',
    'docs/index.html': '<main><h1>B</h1><h2 id="cost">C</h2></main>', 'a.mp4': '', 'p.png': '',
    'sitemap.xml': '<loc>https://sniffdog.dev/docs</loc>',
  }), []);
});

test('a link preview that differs from the page is named', () => {
  const page = (og) => ({ 'index.html': `<title>Team plan $199 a month</title><meta property="og:title" content="${og}" /><main><h1>A</h1></main>` });
  assert.deepEqual(site(page('Team plan $199 a month')), []);
  assert.match(site(page('Team plan <meta property=')).join(), /the link preview says.*a <meta> has HTML in its text/);
});

test('what is not there is named, with the page it is on', () => {
  const wrong = site({
    'index.html': '<main><h1>A</h1><h3>skips</h3><a href="/gone">x</a><a href="/docs#nowhere">y</a><img src="/docs/index.html"></main>',
    'docs/index.html': '<main><h1>B</h1><h1>twice</h1><p id="a"></p><p id="a"></p></main>',
    'llms.txt': 'See https://sniffdog.dev/lost.md.',
  }).join('\n');
  for (const said of ['index.html: /gone does not exist', '/docs#nowhere has no such part', 'picture without a description', 'an h3 follows an h1',
    'docs/index.html: id used twice: a', 'docs/index.html: 2 main headings', 'llms.txt: https://sniffdog.dev/lost.md does not exist']) assert.ok(wrong.includes(said), `${said}\n--\n${wrong}`);
});
