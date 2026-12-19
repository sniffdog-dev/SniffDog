import { useState } from 'react';
import { Recording } from '../components/Recording';
import { Trace } from '../components/Trace';
import { Code } from '../components/ui';
import { INSTALL_UNIX, INSTALL_WINDOWS, SOURCE_REPO, TEAM_PRICE } from '../content';

// a real sequence, so the list is numbered
const STEPS = [
  { t: 'Find the cause', d: 'Start from an alert or a question. Sniffdog reads pods, events, logs and Prometheus metrics with read-only access.' },
  { t: 'Test the fix on a copy', d: 'The fix runs on a copy next to an unchanged copy, each taking a share of live traffic. A statistical test decides whether the difference is real, and stops early if things get worse. A change that can’t be tried on a copy is labelled, and checked after you approve it.' },
  { t: 'You decide', d: 'The original Deployment isn’t changed until you approve. A proven fix ships directly, or as a pull request with a receipt of the test.' },
];

const TOOLS: Array<[string, string]> = [
  ['Claude Code', '/docs/claude-code'],
  ['Cursor', '/docs/mcp'],
  ['VS Code', '/docs/mcp'],
  ['Windsurf', '/docs/mcp'],
  ['OpenAI Codex', '/docs/mcp'],
  ['Gemini CLI', '/docs/mcp'],
  ['Cline', '/docs/mcp'],
  ['Zed', '/docs/mcp'],
  ['Prometheus', '/docs/verification'],
  ['Argo CD', '/features#gitops'],
  ['GitHub', '/features#gitops'],
];

const INSTALLERS = {
  unix: { name: 'macOS and Linux', label: 'Terminal', code: INSTALL_UNIX },
  windows: { name: 'Windows', label: 'PowerShell', code: INSTALL_WINDOWS },
} as const;

function Install({ id }: { id?: string }) {
  const [os, setOs] = useState<keyof typeof INSTALLERS>('unix');
  const pick = INSTALLERS[os];
  return (
    <div className="install-box" id={id}>
      <div className="switch" role="group" aria-label="Operating system">
        {(Object.keys(INSTALLERS) as Array<keyof typeof INSTALLERS>).map((k) => (
          <button key={k} type="button" aria-pressed={os === k} onClick={() => setOs(k)}>{INSTALLERS[k].name}</button>
        ))}
      </div>
      <Code label={pick.label} code={pick.code} />
    </div>
  );
}

export function Home() {
  return (
    <>
      <section className="hero frame">
        <h1 className="home-title">Know a Kubernetes fix worked before you ship it</h1>
        <div className="hero-top">
          <div>
            <p className="lead">
              Sniffdog finds the cause of an incident, then tests the fix on a copy of your workload next to an
              unchanged copy. Where a change can be tried on a copy, you get a verdict before the original Deployment is changed.
            </p>
            <div className="actions">
              <a className="button" href="/docs/install">Get started free</a>
              <a className="link" href="/pricing">See pricing</a>
              <a className="link" href="#how">See how it works</a>
              <a className="link" href={SOURCE_REPO}>View on GitHub</a>
            </div>
          </div>
          <Install id="install" />
        </div>
        <Recording />
      </section>

      <section className="frame block plain" aria-labelledby="outages-title">
        <h2 id="outages-title">Tested on real outages</h2>
        <p className="sub">
          Public Kubernetes outages, rebuilt and tested. Results include the misses.
        </p>
        <p className="more"><a className="link" href="/outages">View results</a></p>
      </section>

      <section className="frame block" id="how" aria-labelledby="how-title">
        <h2 id="how-title">From alert to proven fix in three steps</h2>
        <ol className="steps three">
          {STEPS.map((s) => (
            <li key={s.t}><h3>{s.t}</h3><p>{s.d}</p></li>
          ))}
        </ol>
        <Trace />
        <p className="more">
          <a className="link" href="/docs/verification">How verification works</a>
          <a className="link" href="/features">Everything Sniffdog does</a>
        </p>
      </section>

      <section className="frame block" id="tools" aria-labelledby="tools-title">
        <h2 id="tools-title">Works with the tools you already use</h2>
        <p className="sub">
          Let Claude Code, Cursor and other AI agents propose the fix. Sniffdog tests it and sends back a verdict: proven,
          not proven or made things worse.
        </p>
        <ul className="tools">
          {TOOLS.map(([name, href]) => <li key={name}><a href={href}>{name}</a></li>)}
        </ul>
      </section>

      <section className="frame block plain" aria-labelledby="terms-title">
        <h2 id="terms-title">Free to start. Team plan when you need it.</h2>
        <p className="sub">
          Sniffdog is open source under Apache-2.0, with nothing to deploy in your cluster and read-only investigation.
          Put your whole team on one fix history with the Team plan: ${TEAM_PRICE.monthly} a month for {TEAM_PRICE.people} people,
          with a {TEAM_PRICE.trialDays}-day free trial and no card required.
        </p>
        <p className="more">
          <a className="link" href="/pricing">See pricing</a>
          <a className="link" href="/features#security">Security and control</a>
        </p>
      </section>

      <section className="frame block cta" aria-labelledby="cta-title">
        <h2 id="cta-title">Ship your next fix with proof</h2>
        <p>One command, then run <code>sniffdog</code>. It looks at your current cluster, read-only, and shows
          what matters most. The agent needs a model API key; that first look doesn’t.</p>
        <Install />
        <div className="actions">
          <a className="button" href="/docs/install">Get started free</a>
          <a className="link" href="/pricing">See pricing</a>
        </div>
      </section>
    </>
  );
}
