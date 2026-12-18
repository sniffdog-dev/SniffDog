import { useState } from 'react';
import { HeroRun } from '../components/HeroRun';
import { Code } from '../components/ui';
import { INSTALL_UNIX, INSTALL_WINDOWS, SOURCE_REPO, TEAM_PRICE } from '../content';

// a real sequence, so the list is numbered
const STEPS = [
  { t: 'Find the cause', d: 'Start from an alert or a question. Sniffdog reads pods, events, logs and Prometheus metrics with read-only access.' },
  { t: 'Test the fix on a copy', d: 'The fix runs on a copy next to an unchanged copy, each taking a share of live traffic. A statistical test decides whether the difference is real, and stops early if things get worse.' },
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
        <div className="hero-top">
          <div>
            <h1>Know a Kubernetes fix worked before you ship it</h1>
            <p className="lead">
              Sniffdog finds the cause of an incident, then tests the fix on a copy of your workload next to an
              unchanged copy. You get a verdict before the original Deployment is changed.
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
        <HeroRun />
      </section>

      <section className="frame block" id="real-run" aria-labelledby="real-run-title">
        <h2 id="real-run-title">See it work on a real cluster</h2>
        <p className="sub">
          Not an animation. This is a recorded run on a test cluster: our CI installs Sniffdog, plants an incident and
          records the terminal. The agent finds an oversized cache in the logs and proposes a smaller one. The test on a
          copy proves it: memory use fell 67.7% (64.6% to 70.8%) against the unchanged copy, before the Deployment
          changed. A second fix, sent from a file the way Claude Code would send one, got the same test and fell 82.4%.
        </p>
        <img className="real-run" src="/demo/first-run.gif" width={1079} height={739} loading="lazy" decoding="async"
          alt="A terminal recording: installing Sniffdog, sniffdog doctor, the agent investigating a checkout service on a test cluster and proposing CACHE_MB=128, and two verdicts: memory use fell 67.7% and 82.4% against an unchanged copy." />
        <p className="more">
          <a className="link" href={`${SOURCE_REPO}/blob/main/.github/workflows/first-run.yml`}>Rerun it yourself</a>
        </p>
      </section>

      <section className="frame block" id="how" aria-labelledby="how-title">
        <h2 id="how-title">From alert to proven fix in three steps</h2>
        <ol className="steps three">
          {STEPS.map((s) => (
            <li key={s.t}><h3>{s.t}</h3><p>{s.d}</p></li>
          ))}
        </ol>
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
        <p>One command, then run <code>sniffdog</code>. It asks for a model API key and uses your current kubeconfig.</p>
        <Install />
        <div className="actions">
          <a className="button" href="/docs/install">Get started free</a>
          <a className="link" href="/pricing">See pricing</a>
        </div>
      </section>
    </>
  );
}
