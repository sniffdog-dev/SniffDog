import { useState } from 'react';
import { HeroRun } from '../components/HeroRun';
import { Code } from '../components/ui';
import { INSTALL_UNIX, INSTALL_WINDOWS, SOURCE_REPO, TEAM_PRICE } from '../content';

// a real sequence, so the list is numbered
const STEPS = [
  { t: 'Finds the cause', d: 'Starts from an alert or a question and reads pods, events, logs and Prometheus metrics with read-only tools.' },
  { t: 'Tests the fix on a copy', d: 'The fix runs on a copy next to an unchanged copy, each taking a share of live traffic. A statistical test says whether it worked.' },
  { t: 'You decide', d: 'Nothing changes until a person approves. A proven fix ships directly, or as a pull request with a receipt of the test.' },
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
            <h1>Know whether a Kubernetes fix worked, before you ship it</h1>
            <p className="lead">
              Sniffdog finds the cause of a Kubernetes incident, then tests its fix on a copy of your workload next to
              an unchanged copy. You see what the fix really did before your Deployment is changed.
            </p>
            <div className="actions">
              <a className="link" href="#how">How it works</a>
              <a className="link" href={SOURCE_REPO}>View on GitHub</a>
            </div>
          </div>
          <Install id="install" />
        </div>
        <HeroRun />
      </section>

      <section className="frame block" id="real-run" aria-labelledby="real-run-title">
        <h2 id="real-run-title">A real run, recorded</h2>
        <p className="sub">
          Not an animation: our CI installs Sniffdog on a fresh kind cluster, plants an incident and records the terminal.
          The agent finds an oversized cache in the logs, proposes a smaller one, and the test on a copy proves it before
          the deployment changes. A second proposal, sent from a file
          the way Claude Code would send one, gets the same test.
        </p>
        <img className="real-run" src="/demo/first-run.gif" width={1079} height={739} loading="lazy" decoding="async"
          alt="A terminal recording: installing Sniffdog, sniffdog doctor, the agent investigating a checkout service in a kind cluster and proposing CACHE_MB=128, and two verdicts: memory use fell 67.7% and 82.5% against an unchanged copy." />
        <p className="more">
          <a className="link" href={`${SOURCE_REPO}/blob/main/.github/workflows/first-run.yml`}>Rerun it yourself</a>
        </p>
      </section>

      <section className="frame block" id="how" aria-labelledby="how-title">
        <h2 id="how-title">How it works</h2>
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
          Claude Code, Cursor and other AI agents send their fixes to Sniffdog, and get back proven, not proven or made
          things worse.
        </p>
        <ul className="tools">
          {TOOLS.map(([name, href]) => <li key={name}><a href={href}>{name}</a></li>)}
        </ul>
      </section>

      <section className="frame block plain" aria-labelledby="terms-title">
        <h2 id="terms-title">Free and open source</h2>
        <p className="sub">
          Apache-2.0, nothing to deploy in your cluster, and investigation is read-only. The Team plan, for shared
          history and approvals, is ${TEAM_PRICE.monthly} a month for {TEAM_PRICE.people} people, with
          a {TEAM_PRICE.trialDays}-day free trial.
        </p>
        <p className="more">
          <a className="link" href="/pricing">See pricing</a>
          <a className="link" href="/features#security">Security and control</a>
        </p>
      </section>

      <section className="frame block cta" aria-labelledby="cta-title">
        <h2 id="cta-title">Install it and test your first fix</h2>
        <p>One command, then run <code>sniffdog</code>. It asks for a model API key and uses your current kubeconfig.</p>
        <Install />
      </section>
    </>
  );
}
