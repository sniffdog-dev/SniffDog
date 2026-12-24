// A page's own HTML as Markdown, for AI agents that ask for it. It is made from the finished page, so the two always say the same.
const VOID = new Set(['br', 'hr', 'img', 'input', 'meta', 'link', 'source', 'wbr', 'path', 'circle', 'rect', 'line']);
const SKIP = new Set(['script', 'style', 'svg', 'canvas', 'button', 'noscript', 'template', 'picture', 'video', 'input', 'select', 'form']);
const HEADING = /\banchor\b/; // a heading that links to itself: the address says nothing new
const BLOCK = new Set(['p', 'div', 'section', 'article', 'header', 'footer', 'main', 'aside', 'figure', 'figcaption', 'ul', 'ol', 'dl', 'dt', 'dd', 'table', 'pre', 'blockquote', 'details', 'summary', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'li', 'fieldset', 'legend', 'nav']);
const NAMED = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ' };
const plain = (s) => s.replace(/&(#x?[0-9a-f]+|\w+);/gi, (all, e) => e[0] === '#'
  ? String.fromCodePoint(e[1].toLowerCase() === 'x' ? parseInt(e.slice(2), 16) : Number(e.slice(1))) : NAMED[e] ?? all);

function tree(html) {
  const root = { tag: '', attrs: {}, kids: [] }, open = [root];
  for (const m of html.matchAll(/<!--[\s\S]*?-->|<(\/?)([a-zA-Z][\w-]*)((?:"[^"]*"|'[^']*'|[^'">])*)>|[^<]+/g)) {
    const at = open[open.length - 1];
    if (m[0].startsWith('<!--')) continue;
    if (!m[2]) { at.kids.push(plain(m[0])); continue; }
    const tag = m[2].toLowerCase();
    if (m[1]) {
      const i = open.findLastIndex((n) => n.tag === tag);
      if (i > 0) open.length = i;
      continue;
    }
    const attrs = Object.fromEntries([...m[3].matchAll(/([\w:-]+)(?:="([^"]*)")?/g)].map((a) => [a[1].toLowerCase(), plain(a[2] ?? '')]));
    const node = { tag, attrs, kids: [] };
    at.kids.push(node);
    if (!VOID.has(tag) && !m[3].endsWith('/')) open.push(node);
  }
  return root;
}

const find = (n, test) => typeof n === 'string' ? null : test(n) ? n : n.kids.reduce((got, k) => got ?? find(k, test), null);
const text = (n) => typeof n === 'string' ? n : n.tag === 'br' ? '\n' : n.kids.map(text).join('');
const squeeze = (s) => s.replace(/[ \t\n]+/g, ' ');

export function markdown(html, { site, path = '/' }) {
  const link = (href) => new URL(href, site + path).href;
  const hidden = (n) => SKIP.has(n.tag) || (n.attrs['aria-hidden'] === 'true' && n.tag !== 'pre') || 'data-human' in n.attrs
    || (n.tag === 'nav' && !/\bnext\b/.test(n.attrs.class ?? '')); // the way around the site, not the page; "next" lists pages worth reading

  /** The pieces one after the other, with a space where the page keeps two of them apart by its layout. */
  const APART = new Set(['a', 'small', 'ins', 'del', 'time']);
  const join = (kids) => kids.reduce((got, k, i) => {
    const before = kids[i - 1], piece = inline(k), apart = [before, k].every((x) => x && typeof x !== 'string') && (APART.has(k.tag) || APART.has(before.tag)
      || (k.tag === 'span' && before.tag === 'span' && k.attrs.class && before.attrs.class));
    return got + (apart && piece && got && !/\s$/.test(got) ? ' ' : '') + piece;
  }, '');
  function inline(n) {
    if (typeof n === 'string') return squeeze(n);
    if (hidden(n)) return '';
    if (n.tag === 'br') return '\n';
    if (n.tag === 'code' || n.tag === 'kbd') { const t = squeeze(text(n)).trim(); return t ? '`' + t + '`' : ''; }
    const inside = join(n.kids);
    if (n.tag === 'a') { const t = inside.trim(); return !t ? '' : !n.attrs.href || (n.attrs.href.startsWith('#') && HEADING.test(n.attrs.class ?? '')) ? inside : `[${t}](${link(n.attrs.href)})`; }
    if (n.tag === 'strong' || n.tag === 'b') return inside.trim() ? `**${inside.trim()}**` + (/\s$/.test(inside) ? ' ' : '') : '';
    return BLOCK.has(n.tag) ? ` ${inside} ` : inside;
  }
  const tidy = (s) => s.replace(/[ \t]+/g, ' ').replace(/ *\n */g, '\n').replace(/ ([.,;:!?])(?=\s|$)/g, '$1').trim();
  const cell = (n) => tidy(inline(n)).replace(/\n/g, ' ').replace(/\|/g, '\\|');

  function rows(n, out = []) { for (const k of n.kids) if (typeof k !== 'string') { if (k.tag === 'tr') out.push(k); else rows(k, out); } return out; }

  function blocks(n, depth = 0) {
    const out = [];
    let run = '';
    const flush = () => { const t = tidy(run); if (t) out.push(t); run = ''; };
    for (const k of n.kids) {
      if (typeof k === 'string') { run += squeeze(k); continue; }
      if (hidden(k)) continue;
      const wraps = !BLOCK.has(k.tag) && find(k, (x) => BLOCK.has(x.tag) && !hidden(x));
      if (!BLOCK.has(k.tag) && !wraps) { const piece = inline(k); run += (APART.has(k.tag) && run && !/\s$/.test(run) && /[)\w.]$/.test(run) ? ' ' : '') + piece; continue; }
      flush();
      if (/^h[1-6]$/.test(k.tag)) { const t = tidy(inline(k)).replace(/\n/g, ' '); if (t) out.push('#'.repeat(Number(k.tag[1])) + ' ' + t); }
      else if (k.tag === 'pre') { const t = text(k).replace(/\n+$/, ''); if (t.trim()) out.push('```\n' + t + '\n```'); }
      else if (k.tag === 'hr') out.push('---');
      else if (k.tag === 'nav') {
        out.push(k.kids.filter((a) => a.tag === 'a').map((a) => {
          const [name, ...rest] = a.kids.filter((x) => typeof x !== 'string').map((x) => tidy(inline({ ...x, tag: 'span' })));
          return `- [${name}](${link(a.attrs.href)})${rest.length ? `: ${rest.join(' ')}` : ''}`;
        }).join('\n'));
      } else if (k.tag === 'ul' || k.tag === 'ol') {
        const items = k.kids.filter((x) => x.tag === 'li' && !hidden(x)).map((li, i) => {
          const body = blocks(li, depth + 1).map((b) => b.replace(/^#+ (.*)$/, '**$1**')).join('\n\n');
          return body && (k.tag === 'ol' ? `${(Number(k.attrs.start) || 1) + i}. ` : '- ') + body.replace(/\n(?=[^\n])/g, k.tag === 'ol' ? '\n   ' : '\n  ');
        }).filter(Boolean);
        if (items.length) out.push(items.join(items.some((x) => x.includes('\n\n')) ? '\n\n' : '\n'));
      } else if (k.tag === 'table') {
        const held = []; // cells that reach down over the rows below them
        const all = rows(k).map((r) => {
          const own = r.kids.filter((c) => c.tag === 'td' || c.tag === 'th'), line = [];
          while (own.length || held[line.length]?.left > 0) {
            const at = line.length;
            if (held[at]?.left > 0) { held[at].left -= 1; line.push(held[at].said); continue; }
            const c = own.shift(), said = cell(c);
            held[at] = { said, left: Number(c.attrs.rowspan ?? 1) - 1 };
            line.push(said);
          }
          return line;
        });
        if (all.length) out.push([all[0], all[0].map(() => '---'), ...all.slice(1)].map((r) => `| ${r.join(' | ')} |`).join('\n'));
      } else if (k.tag === 'blockquote') out.push(blocks(k).join('\n\n').replace(/^/gm, '> '));
      else if (k.tag === 'dt' || k.tag === 'summary') { const t = tidy(inline(k)); if (t) out.push(`**${t}**`); }
      else out.push(...blocks(k, depth));
    }
    flush();
    return out;
  }
  const main = find(tree(html), (n) => n.tag === 'main');
  if (!main) throw new Error('the page has no <main>');
  return blocks(main).join('\n\n').replace(/\n{3,}/g, '\n\n') + '\n';
}
