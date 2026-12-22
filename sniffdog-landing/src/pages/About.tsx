// Who is behind Sniffdog, without names, places or numbers: what we work on, what anyone can check, and how to reach us.
import { Night } from '../components/Night';
import { SOURCE_REPO } from '../content';

const PROMISES = [
  { t: 'You can read the code', d: 'The core of Sniffdog is open source under Apache 2.0, so you can see what runs against your cluster.', a: 'Read the source', to: SOURCE_REPO },
  { t: 'You can see our misses', d: 'We test Sniffdog on rebuilt public outages and publish every result, including the ones it got wrong.', a: 'See the outage tests', to: '/outages' },
  { t: 'You make the decision', d: 'By default, nothing in your cluster is tested or changed until a person approves it.', a: 'How approval works', to: '/docs/verification' },
];

export function About() {
  return (
    <>
      <Night />
      <section className="frame about-us" aria-labelledby="about-title">
        <h2 id="about-title">We are a small team working on one problem</h2>
        <div>
          <p className="lead">Fixing production under pressure is one of the hardest parts of running software. Time is short, the evidence is scattered, and a wrong change can make things worse.</p>
          <p className="lead">We are building the tool we believe every on-call engineer should have: one that finds the cause, tests the fix and leaves the decision to you.</p>
        </div>
      </section>
      <section className="frame about-promises" aria-labelledby="promises-title">
        <h2 id="promises-title">Don’t take our word for it</h2>
        <ul>{PROMISES.map((p) => <li key={p.t}><h3>{p.t}</h3><p>{p.d}</p><a className="link" href={p.to}>{p.a}</a></li>)}</ul>
      </section>
      <section className="frame block cta about-talk" aria-labelledby="talk-title">
        <h2 id="talk-title">Talk to us</h2>
        <p>Questions, problems and ideas are welcome at <a className="link" href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a>. The people who build Sniffdog read them.</p>
        <div className="actions">
          <a className="button" href="/docs/install">Get started free</a>
          <a className="link" href="/vision">See where we are going</a>
        </div>
      </section>
    </>
  );
}
