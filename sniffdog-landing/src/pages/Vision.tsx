// Where Sniffdog is going. Written in outcomes for the person using it: no methods, no model internals, no dates.
import { SOURCE_REPO } from '../content';

const BELIEFS = [
  {
    t: 'A fix is a claim until it is tested',
    d: 'Incidents get fixed under pressure, by people and now by AI agents. A change that seems to work and a change that works look the same until you test them. Sniffdog exists so the difference shows before the original is changed.',
  },
  {
    t: 'Agents should earn trust the way engineers do',
    d: 'With results you can check, not confidence. Whichever agent your team uses, its fixes should come with evidence a person can read and approve.',
  },
  {
    t: 'Every incident should make the next one shorter',
    d: 'What your team learns fixing one incident, what worked and what did not, should be there the next time, for everyone on call.',
  },
];

const TODAY = [
  'Fixes tested on a copy of the workload next to an unchanged copy on the same traffic, with a verdict: proven, not proven, or made things worse.',
  'Works inside Claude Code, Cursor and other agents, and on its own in the terminal.',
  'A memory of past incidents and the fixes that worked.',
  'Sniffdog Team: one shared history of fixes, verdicts and approvals for up to 10 people.',
  'Practice incidents, to try it when nothing is broken.',
];

const ROADMAP: Array<{ when: string; items: Array<{ t: string; d: string }> }> = [
  {
    when: 'Now',
    items: [
      { t: 'Test more kinds of fixes', d: 'More of the changes an incident calls for, tested before the original changes.' },
      { t: 'A shorter first run', d: 'Fewer steps from install to your first verdict.' },
      { t: 'bloodhound, in training', d: 'Our own model for operations work.' },
    ],
  },
  {
    when: 'Next',
    items: [
      { t: 'Faster, cheaper investigations', d: 'Answers sooner, for less spent on model calls.' },
      { t: 'More for teams on call together', d: 'Handing over, reviewing and approving across a shift.' },
    ],
  },
  {
    when: 'Later',
    items: [
      { t: 'bloodhound inside Sniffdog', d: 'Our own model working alongside the agent you already use.' },
      { t: 'More of your stack', d: 'The same evidence for more of the systems your services depend on.' },
    ],
  },
];

export function Vision() {
  return (
    <>
      <section className="frame hero">
        <h1>Where Sniffdog is going</h1>
        <p className="lead">
          Production fixes should come with evidence, not hope. We are building toward a world where every change made
          during an incident, by a person or an AI agent, is tested before the original is changed, and every result
          makes the next incident shorter.
        </p>
      </section>

      <section className="frame block" aria-labelledby="beliefs-title">
        <h2 id="beliefs-title">What we believe</h2>
        <ul className="cards">
          {BELIEFS.map((b) => <li key={b.t}><h3>{b.t}</h3><p>{b.d}</p></li>)}
        </ul>
      </section>

      <section className="frame block vision" aria-labelledby="today-title">
        <h2 id="today-title">What you can use today</h2>
        <ul className="ticks">{TODAY.map((t) => <li key={t}>{t}</li>)}</ul>
        <p className="after"><a className="link" href="/features">Everything Sniffdog does</a></p>
      </section>

      <section className="frame block vision" id="roadmap" aria-labelledby="roadmap-title">
        <h2 id="roadmap-title">What is coming</h2>
        <ul className="cards">
          {ROADMAP.map((col) => (
            <li key={col.when}>
              <h3>{col.when}</h3>
              <div className="road">{col.items.map((i) => <p key={i.t}><strong>{i.t}.</strong> {i.d}</p>)}</div>
            </li>
          ))}
        </ul>
        <p className="after">No dates: we would rather ship it than promise it. <a className="link" href={`${SOURCE_REPO}/releases`}>What changed in each release</a></p>
      </section>

      <section className="frame block" id="bloodhound" aria-labelledby="bloodhound-title">
        <h2 id="bloodhound-title">bloodhound</h2>
        <p className="lead">
          bloodhound is our own model, built for operations work. It is in training now. When it is ready, we will
          publish what it can do, measured the way we measure fixes: on tests anyone can rerun.
        </p>
      </section>

      <section className="frame block cta" aria-labelledby="vision-cta">
        <h2 id="vision-cta">Try what is here today</h2>
        <p>Install Sniffdog in one line and test your first fix.</p>
        <div className="actions">
          <a className="button" href="/docs/install">Install Sniffdog</a>
          <a className="link" href="/pricing">See pricing</a>
        </div>
      </section>
    </>
  );
}
