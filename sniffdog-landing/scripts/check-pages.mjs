// Fails the build when a page points to something that is not there: a page, a part of a page, a file or a picture.
// Also: pictures without a description, an id used twice, headings that skip a level, and link previews that say something else
// than the page.
// By itself: node scripts/check-pages.mjs [dist]
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const SITE = 'https://sniffdog.dev';
const decode = (s) => s.replace(/&#x27;/g, "'").replace(/&quot;/g, '"').replace(/&amp;/g, '&');

const pages = (dir) => readdirSync(dir).flatMap((n) => {
  const at = join(dir, n);
  return statSync(at).isDirectory() ? pages(at) : n.endsWith('.html') ? [at] : [];
});

export function checkPages(dist) {
  const root = resolve(dist), wrong = [], ids = new Map();
  const html = new Map(pages(root).map((f) => [f, readFileSync(f, 'utf8')]));
  const idsOf = (file) => {
    if (!ids.has(file)) ids.set(file, [...(html.get(file) ?? '').matchAll(/\sid="([^"]*)"/g)].map((m) => decode(m[1])));
    return ids.get(file);
  };
  const fileOf = (path) => [join(root, path), join(root, path, 'index.html'), join(root, `${path}.html`)]
    .find((f) => existsSync(f) && statSync(f).isFile());
  for (const [file, text] of html) {
    const where = relative(root, file).replace(/\\/g, '/');
    const seen = idsOf(file), twice = seen.filter((id, i) => seen.indexOf(id) !== i);
    if (twice.length) wrong.push(`${where}: id used twice: ${[...new Set(twice)].join(', ')}`);
    for (const m of text.matchAll(/<(?:a|link|img|script|source|video)\b[^>]*?\s(?:href|src|poster)="([^"]*)"/g)) {
      let to = decode(m[1]);
      if (to.startsWith(SITE)) to = to.slice(SITE.length) || '/';
      if (/^[a-z]+:|^\/\//i.test(to)) continue;
      const [address, hash] = to.split('#'), path = address.split('?')[0], target = path === '' ? file : fileOf(path);
      if (!target) wrong.push(`${where}: ${to} does not exist`);
      else if (hash && html.has(target) && !idsOf(target).includes(hash)) wrong.push(`${where}: ${to} has no such part`);
    }
    for (const m of text.matchAll(/<img\b[^>]*>/g)) if (!/\salt="/.test(m[0])) wrong.push(`${where}: picture without a description: ${m[0].slice(0, 90)}`);
    const title = /<title>([^<]*)<\/title>/.exec(text)?.[1];
    for (const m of text.matchAll(/<meta (?:property|name)="(?:og|twitter):title" content="([^"]*)"/g)) {
      if (title && decode(m[1]) !== decode(title)) wrong.push(`${where}: the link preview says “${m[1]}”, the page “${title}”`);
    }
    if (/<meta [^>]*content="[^"]*</.test(text)) wrong.push(`${where}: a <meta> has HTML in its text`);
    const levels = [...(text.match(/<main[\s\S]*<\/main>/)?.[0] ?? '').matchAll(/<h([1-6])\b/g)].map((m) => +m[1]);
    levels.forEach((n, i) => { if (i && n > levels[i - 1] + 1) wrong.push(`${where}: an h${n} follows an h${levels[i - 1]}`); });
    if (levels.filter((n) => n === 1).length !== 1 && text.includes('<main')) wrong.push(`${where}: ${levels.filter((n) => n === 1).length} main headings`);
  }
  for (const name of ['sitemap.xml', 'llms.txt', 'llms-full.txt']) {
    if (!existsSync(join(root, name))) continue;
    for (const m of readFileSync(join(root, name), 'utf8').matchAll(/https:\/\/sniffdog\.dev(\/[^\s<>)"'`,]*)?/g)) {
      const said = m[0].replace(/[.:]+$/, ''), [path, hash] = (said.slice(SITE.length) || '/').split('#'), target = fileOf(path.split('?')[0]);
      if (!target) wrong.push(`${name}: ${said} does not exist`);
      else if (hash && html.has(target) && !idsOf(target).includes(hash)) wrong.push(`${name}: ${said} has no such part`);
    }
  }
  return [...new Set(wrong)];
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) {
  const wrong = checkPages(process.argv[2] ?? 'dist');
  console.log(wrong.length ? wrong.join('\n') : 'every link, anchor and picture is there');
  process.exit(wrong.length ? 1 : 0);
}
