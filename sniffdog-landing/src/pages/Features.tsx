import type { ReactNode } from 'react';
import { TwoReadings } from '../components/TwoReadings';
import { DiffBlock } from '../components/Visuals';
import { Code } from '../components/ui';
import { FAQ, FEATURES, SOURCE_REPO, type Feature } from '../content';

// The detail that used to sit on the home page lives here: why a control, the full sequence, agents, GitOps,
// security and the questions people ask. The home page keeps one line of each and links here.

const STEPS = [
  {
    t: 'Investigate',
    d: 'Paste an alert or ask a question in your terminal. Sniffdog reads pods, events, logs and Prometheus metrics with read-only access.',
  },
  {
    t: 'Propose a testable fix',
    d: 'Each fix states the change, the metric it should move, by how much and by when, and when the test should stop.',
  },
  {
    t: 'Test against an unchanged copy',
    d: 'The fix runs on a copy of the workload next to an identical, unchanged copy. Each serves a share of live traffic until the test completes or a guardrail stops it. The test leaves the original Deployment unchanged, and the copies add pods for the length of it. Where a copy would do harm, as with a StatefulSet, a DaemonSet or a queue worker, some of the workload’s own pods get the change first, after you agree. Some changes, such as to a Service or a ConfigMap, can’t be tried on a copy: Sniffdog says so, applies them when you approve, checks before and after, and undoes them if they don’t help.',
  },
  {
    t: 'Ship what is proven',
    d: 'Approve a proven fix and it is applied, with a tamper-evident receipt. Where Git manages the workload, image, environment and resource changes become a pull request instead. A fix that fails is discarded along with its test copies.',
  },
];

const SECURITY = [
  { t: 'You approve every change', d: 'A person approves starting a test and every change to your cluster. In Claude Code you approve a test in a dialog that Claude cannot answer, in Slack with a button. Sending a fix to production is always done at a terminal. The MCP tools have no approve operation, and the Claude Code plugin blocks Claude from running the approval commands.' },
  { t: 'Read-only investigation', d: 'Sniffdog lists and reads pods, Deployments, events, logs, metrics and the settings around a workload, such as its Services and ConfigMaps. Investigation does not read Secrets, and settings that look like credentials are hidden. When a change replaces a setting, the approval shows what is there now, with anything that could be a secret hidden. Access follows the kubeconfig you provide, and we recommend a read-only one for investigation. Testing and applying a fix also needs permission to change what the fix touches.' },
  { t: 'Scoped changes', d: 'Protected namespaces, limits on change size and no scale-downs. A fix is limited to the workload linked to the incident and the Service, ConfigMap or network policy that serves it. Raising a namespace quota affects the whole namespace, and the approval says so.' },
  { t: 'Safer log reading', d: 'Log text is treated as data, and secrets are redacted before a model reads it. This lowers the risk of prompt injection. It does not remove it.' },
  { t: 'Automatic rollback', d: 'A test stops as soon as a guardrail metric gets worse. If Sniffdog is interrupted mid-test, the next sniffdog command on that machine removes leftover test copies and rolls back an in-flight change. If the machine never comes back, the cluster removes the copies itself when their time is up, provided your account may create a Job. An undo leaves alone what someone has edited since, and says so.' },
  { t: 'Runs in your environment', d: 'We suggest starting on staging. Fix history, receipts and notes stay on your machine, or with your team if you use the Team plan. Without it, no names, logs or code from your cluster are sent to us. The model provider you choose receives your questions and the context the agent reads to answer them: pod logs (secrets redacted, output truncated), events, metric results, workload settings (values that look like credentials hidden) and saved notes.' },
  { t: 'Cost controls', d: 'Every answer shows its token usage and cost, and a per-session budget caps spending on model calls. You bring your own model key.' },
  { t: 'Open source', d: 'The code is open source under Apache-2.0, so you can read and change it before you give Sniffdog access to a cluster.', href: SOURCE_REPO, link: 'Read the source on GitHub' },
];

// Illustrative rows, not real results. The names are generic on purpose.
const SCORECARD = [
  { agent: 'agent:coder', proven: 7, notProven: 1, worse: 0, score: '0.53', effect: '+31%' },
  { agent: 'agent:oncall-bot', proven: 11, notProven: 2, worse: 1, score: '0.52', effect: '+23%' },
  { agent: 'agent:scripts', proven: 4, notProven: 4, worse: 1, score: '0.19', effect: '+8%' },
];

const ON_PAGE: Array<[string, string]> = [
  ['why', 'Why a control'],
  ['how', 'How a fix is tested'],
  ...FEATURES.map((f): [string, string] => [f.id, f.title]),
  ['security', 'Security and control'],
  ['faq', 'Questions'],
];

function Section({ f, children }: { f: Feature; children?: ReactNode }) {
  return (
    <section className="frame feature" id={f.id} aria-labelledby={`${f.id}-h`}>
      <div className="text">
        <h2 id={`${f.id}-h`}>{f.title}</h2>
        <p>{f.lead}</p>
        {f.link && <p><a className="link" href={f.link[0]}>{f.link[1]}</a></p>}
      </div>
      <div>
        <ul className="ticks">{f.points.map((p) => <li key={p}>{p}</li>)}</ul>
        {f.code && <Code label={f.code[0]} code={f.code[1]} />}
        {children}
      </div>
    </section>
  );
}

function Scorecard() {
  return (
    <figure className="ledger">
      <table>
        <caption>Fixes by agent, tested on a copy</caption>
        <thead>
          <tr><th scope="col">Agent</th><th scope="col">Proven</th><th scope="col">Not proven</th><th scope="col">Worse</th><th scope="col">Score</th><th scope="col">Effect</th></tr>
        </thead>
        <tbody>
          {SCORECARD.map((r) => (
            <tr key={r.agent}>
              <th scope="row">{r.agent}</th><td>{r.proven}</td><td>{r.notProven}</td>
              <td className={r.worse ? 'harm' : ''}>{r.worse}</td><td>{r.score}</td><td>{r.effect}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <figcaption>
        Illustrative example, not real results. In a 2026 benchmark of language models on microservice incident
        recovery, 39.5% to 62% of correctly diagnosed incidents still received an invalid recovery action.<sup><a href="#source-1" aria-label="Source 1">1</a></sup>
      </figcaption>
    </figure>
  );
}

export function Features() {
  return (
    <>
      <section className="frame hero features-hero">
        <h1>Everything you need to ship fixes with proof</h1>
        <p className="lead">
          From the first question about an incident to a verified fix in Git. Every feature on this page is free and
          open source.
        </p>
        <div className="actions">
          <a className="button" href="/docs/install">Get started free</a>
          <a className="link" href="/pricing">See pricing</a>
        </div>
        <nav className="toc" aria-label="On this page">
          {ON_PAGE.map(([id, t]) => <a key={id} href={`#${id}`}>{t}</a>)}
        </nav>
      </section>

      <section className="frame block" id="why" aria-labelledby="why-title">
        <div className="text">
          <h2 id="why-title">Why before-and-after checks mislead</h2>
          <p>
            Incidents often resolve for reasons unrelated to the fix: traffic drops, caches warm up, an upstream
            dependency recovers. A before-and-after comparison credits the fix with all of it. Sniffdog compares the
            fixed copy with an unchanged copy under the same traffic, so you see what the fix itself did.
          </p>
          <p>
            <a className="link" href="/docs/verification">How verification works</a>
          </p>
        </div>
        <TwoReadings />
      </section>

      <section className="frame block" id="how" aria-labelledby="how-title">
        <h2 id="how-title">How a fix is tested</h2>
        <ol className="steps">
          {STEPS.map((s) => (
            <li key={s.t}><h3>{s.t}</h3><p>{s.d}</p></li>
          ))}
        </ol>
      </section>

      {FEATURES.map((f) => (
        <Section key={f.id} f={f}>
          {f.id === 'agents' && <Scorecard />}
          {f.id === 'gitops' && <DiffBlock />}
        </Section>
      ))}

      <section className="frame block" id="security" aria-labelledby="security-title">
        <h2 id="security-title">Security and control</h2>
        <dl className="safety">
          {SECURITY.map((s) => (
            <div key={s.t}>
              <dt>{s.t}</dt>
              <dd>{s.d}{s.href && <> <a className="link" href={s.href}>{s.link}</a></>}</dd>
            </div>
          ))}
        </dl>
      </section>

      <section className="frame block" id="faq" aria-labelledby="faq-title">
        <h2 id="faq-title">Frequently asked questions</h2>
        <div className="faq">
          {FAQ.map((f) => (
            <details key={f.q}>
              <summary>{f.q}</summary>
              <p>{f.a}</p>
            </details>
          ))}
        </div>
      </section>

      <section className="frame block cta" aria-labelledby="features-cta">
        <h2 id="features-cta">Ship your next fix with proof</h2>
        <p>Install Sniffdog in one line and run your first verified fix.</p>
        <div className="actions">
          <a className="button" href="/docs/install">Get started free</a>
          <a className="link" href="/pricing">See pricing</a>
        </div>
      </section>

      <aside className="frame sources" aria-label="Sources">
        <p id="source-1">
          1. R2Act (Qi et al., 2026), as cited in Incident-Arena, arXiv 2610.00648. Scorecard figures on this page are
          illustrative.
        </p>
      </aside>
    </>
  );
}
