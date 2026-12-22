// What AI agents read, made from the finished pages: every page as Markdown, llms.txt, llms-full.txt and the skill index.
import { createHash } from 'node:crypto';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { markdown } from './markdown.mjs';

const SKILLS = ['sniffdog'];
const put = (file, text) => { mkdirSync(dirname(resolve(file)), { recursive: true }); writeFileSync(resolve(file), text); };
export const markdownPath = (path) => path === '/' ? '/index.md' : `${path}.md`;

export function writeForAgents(routes, { site, version }) {
  const pages = routes.map((r) => {
    const body = markdown(readFileSync(resolve(r.path === '/' ? 'dist/index.html' : `dist${r.path}/index.html`), 'utf8'), { site, path: r.path });
    const url = site + (r.path === '/' ? '/' : r.path);
    const text = `> ${r.description}\n>\n> Page: ${url} (updated ${r.updated}). All pages: ${site}/llms.txt\n\n${body}`;
    put(`dist${markdownPath(r.path)}`, text);
    return { ...r, url, text };
  });
  const line = (p) => `- [${p.crumb ?? p.title.replace(/ \| Sniffdog$/, '')}](${site}${markdownPath(p.path)}): ${p.description}`;
  const some = (test) => pages.filter(test).map(line).join('\n');
  const LEGAL = ['/privacy', '/terms', '/refunds'];
  const intro = readFileSync(resolve('src/llms-intro.md'), 'utf8').replaceAll('{{version}}', version).trim();
  put('dist/llms.txt', `${intro}

## Docs

${some((p) => p.kind === 'doc')}

## Guides

${some((p) => p.kind === 'guide')}

## Product

${some((p) => (p.kind === 'home' || p.kind === 'page') && !LEGAL.includes(p.path))}

## Optional

- [Everything in one file](${site}/llms-full.txt): the docs, the guides, features and pricing
${some((p) => LEGAL.includes(p.path))}
`);
  const full = pages.filter((p) => p.kind === 'doc' || p.kind === 'guide' || p.path === '/features' || p.path === '/pricing');
  put('dist/llms-full.txt', `${intro}\n\n${full.map((p) => `---\n\n${p.text}`).join('\n')}`);

  // Agent Skills discovery, version 0.2.0: the digest is that of the file as it is served
  const skills = SKILLS.map((name) => {
    const path = `/.well-known/agent-skills/${name}/SKILL.md`, file = readFileSync(resolve(`public${path}`));
    const description = /^description: (.*)$/m.exec(file.toString('utf8'))?.[1];
    if (!description) throw new Error(`${path} has no description`);
    return { name, type: 'skill-md', description, url: path, digest: `sha256:${createHash('sha256').update(file).digest('hex')}` };
  });
  put('dist/.well-known/agent-skills/index.json', JSON.stringify({ $schema: 'https://schemas.agentskills.io/discovery/0.2.0/schema.json', skills }, null, 2) + '\n');
  return pages;
}
