// Run after a build: node --test tests/markdown.test.mjs
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { test } from 'node:test';
import { markdown } from '../scripts/markdown.mjs';

const md = (html) => markdown(`<main>${html}</main>`, { site: 'https://sniffdog.dev' }).trim();

test('headings, links, code and lists', () => {
  assert.equal(md('<h2><a href="#x" class="anchor">Set up</a></h2><p>Run <code>a &lt;b&gt;</code>, then <a href="/docs">read</a>.</p><ol><li>One</li><li>Two</li></ol>'),
    '## Set up\n\nRun `a <b>`, then [read](https://sniffdog.dev/docs).\n\n1. One\n2. Two');
});
test('a list that goes on after a command keeps its numbers', () => {
  assert.equal(md('<ol start="3"><li>Three</li><li>Four</li></ol>'), '3. Three\n4. Four');
});
test('a link that is relative to its page gets the whole address', () => {
  assert.equal(markdown('<main><p><a href="?code=X#team">Use it</a></p></main>', { site: 'https://sniffdog.dev', path: '/pricing' }).trim(), '[Use it](https://sniffdog.dev/pricing?code=X#team)');
});
test('a link to a part of the same page keeps its address', () => {
  assert.equal(markdown('<main><p>See <a href="#cost">the cost</a>.</p></main>', { site: 'https://sniffdog.dev', path: '/docs/install' }).trim(), 'See [the cost](https://sniffdog.dev/docs/install#cost).');
});
test('code keeps its lines, and buttons are left out', () => {
  assert.equal(md('<figure><figcaption>Terminal<button>Copy</button></figcaption><pre><code>a\n  b</code></pre></figure>'), 'Terminal\n\n```\na\n  b\n```');
});
test('a table cell that spans rows is said in every row', () => {
  assert.equal(md('<table><tr><th>A</th><th>B</th></tr><tr><th rowspan="2">x</th><td>1</td></tr><tr><td>2|3</td></tr></table>'),
    '| A | B |\n| --- | --- |\n| x | 1 |\n| x | 2\\|3 |');
});

const at = (path) => `dist${path === '/' ? '' : path}/index.html`;
const pages = existsSync('dist/sitemap.xml') ? [...readFileSync('dist/sitemap.xml', 'utf8').matchAll(/<loc>https:\/\/sniffdog\.dev([^<]*)/g)].map((m) => m[1]) : [];
const words = (s) => s.match(/[A-Za-z][\w’'-]+/g) ?? [];
const unescaped = (s) => s.replace(/&quot;/g, '"').replace(/&#x27;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');

test('every page has Markdown that says what the page says', { skip: !pages.length }, () => {
  for (const path of pages) {
    const page = readFileSync(at(path), 'utf8'), main = /<main[\s\S]*<\/main>/.exec(page)[0];
    const seen = main.replace(/<nav class="(?!next)[^"]*"[\s\S]*?<\/nav>/g, ' ').replace(/<nav (?!class)[\s\S]*?<\/nav>/g, ' ').replace(/<(script|style|svg|button|form)\b[\s\S]*?<\/\1>/g, ' ').replace(/<div[^>]*aria-hidden="true"[\s\S]*?<\/div>/g, ' ');
    const left = new Map();
    for (const w of words(readFileSync(`dist${path === '/' ? '/index' : path}.md`, 'utf8'))) left.set(w, (left.get(w) ?? 0) + 1);
    const lost = words(unescaped(seen.replace(/<[^>]+>/g, ' '))).filter((w) => { const n = left.get(w) ?? 0; left.set(w, n - 1); return n <= 0; });
    assert.ok(lost.length <= 12, `${path}: the Markdown lacks ${lost.length} words: ${lost.slice(0, 25).join(' ')}`);
    assert.match(page, /<link rel="alternate" type="text\/markdown"/, path);
  }
});
test('llms.txt is short, lists every page, and every link in it exists', { skip: !pages.length }, () => {
  const index = readFileSync('dist/llms.txt', 'utf8');
  assert.ok(index.length < 50_000);
  assert.doesNotMatch(readFileSync('dist/llms-full.txt', 'utf8'), /\]\((?!https?:|mailto:|#)[^)\s]+\)/, 'a link without its whole address');
  const links = [...index.matchAll(/https:\/\/sniffdog\.dev(\/[\w./-]+\.(?:md|txt))/g)].map((m) => m[1]);
  for (const l of links) assert.ok(existsSync(`dist${l}`), l);
  for (const p of pages) assert.ok(links.includes(p === '/' ? '/index.md' : `${p}.md`), p);
});
test('the skill index gives the digest of the file that is served', { skip: !pages.length }, () => {
  const { skills } = JSON.parse(readFileSync('dist/.well-known/agent-skills/index.json', 'utf8'));
  for (const s of skills) assert.equal(s.digest, `sha256:${createHash('sha256').update(readFileSync(`dist${s.url}`)).digest('hex')}`);
});
