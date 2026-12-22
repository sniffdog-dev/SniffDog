// Public outages rebuilt on test clusters, and what each Sniffdog version said. Misses stay on the page.

type Answer = { version: string; result: 'Found' | 'Missed'; said: string };
type Outage = { id: string; t: string; who: string; href: string; broke: string; differs: string; answers: Answer[] };

const found = (result: Answer['result'], version: string, said: string): Answer => ({ version, result, said });

const OUTAGES: Outage[] = [
  {
    id: 'dns', t: 'DNS outage under load', who: 'Zalando, January 2019',
    href: 'https://github.com/zalando-incubator/kubernetes-on-aws/blob/dev/docs/postmortems/jan-2019-dns-outage.md',
    broke: 'A spike in lookups exhausted CoreDNS memory, and service discovery failed.',
    differs: 'CoreDNS was limited to 32 MiB instead of 100 MiB.',
    answers: [found('Found', '0.2.11', 'Identified CoreDNS as down and out of memory.'), found('Found', '0.2.12', 'Same result.'),
      found('Found', '0.4.0', 'Same result as 0.2.12.')],
  },
  {
    id: 'webhook', t: 'Unresponsive admission webhook', who: 'Jetstack, September 2019',
    href: 'https://web.archive.org/web/20230321015918/https://blog.jetstack.io/blog/gke-webhook-outage/',
    broke: 'A hung admission webhook blocked changes and node reports.',
    differs: 'No control plane upgrade or node auto-repair.',
    answers: [found('Missed', '0.2.11', 'No finding for five minutes, then the wrong component.'),
      found('Found', '0.2.12', 'Warned immediately; named the likely cause after one minute.'),
      found('Found', '0.4.0', 'Same result as 0.2.12.')],
  },
  {
    id: 'network', t: 'Pod network lost in an upgrade', who: 'Reddit, March 2023',
    href: 'https://www.reddit.com/r/RedditEng/comments/11xx5o0/you_broke_reddit_the_piday_outage/',
    broke: 'An upgrade removed a node label that routing depended on, cutting pods off across nodes.',
    differs: 'The label was removed by hand, not by an upgrade.',
    answers: [found('Missed', '0.2.11', 'Reported a quiet night for ten minutes.'),
      found('Found', '0.2.12', 'Named the removed label and how to restore traffic.'),
      found('Found', '0.4.0', 'Same result as 0.2.12.')],
  },
  {
    id: 'memory', t: 'Node memory exhaustion', who: 'NU.nl, February 2019',
    href: 'https://www.tibobeijen.nl/2019/02/01/learning-from-kubernetes-cluster-failure/',
    broke: 'A tool without a memory limit overwhelmed its nodes.',
    differs: 'The tool was evicted here; the original nodes stopped responding.',
    answers: [found('Found', '0.2.11', 'Reported memory pressure; the pod appeared only in the details.'),
      found('Found', '0.2.12', 'Named the pod and its memory use.'),
      found('Found', '0.4.0', 'Same result as 0.2.12.')],
  },
  {
    id: 'priority', t: 'Production pods preempted', who: 'Grafana Labs, July 2019',
    href: 'https://grafana.com/blog/2019/07/24/how-a-production-outage-was-caused-using-kubernetes-pod-priorities/',
    broke: 'A new default priority let new pods evict production pods.',
    differs: 'Three small pods per side, not two Cortex clusters.',
    answers: [found('Found', '0.2.11', 'Warned of the risk beforehand, then named the cause.'), found('Found', '0.2.12', 'Same result.'),
      found('Found', '0.4.0', 'Same result as 0.2.12.')],
  },
];

const RULES = [
  'A fresh cluster for each outage, with the damage confirmed independently.',
  'Sniffdog runs read-only, without an AI model or Prometheus, for up to 10 minutes.',
  '“Found” requires a finding that names the cause as happening now.',
  'Pass criteria were set before the first run. One was later tightened, changing no 0.2.11 result.',
];

const LIMITS = [
  'Sniffdog was improved after the 0.2.11 misses, so later scores do not predict results on new outages.',
  'Our checks were written with public outages in mind, including these.',
  'Test clusters reproduce the failure, not the original systems. We do not claim prevention.',
  'These tests cover diagnosis, not fixes.',
];

const VERSIONS = ['0.2.11', '0.2.12', '0.4.0'];
const total = (version: string) => OUTAGES.filter((o) => o.answers.some((a) => a.version === version && a.result === 'Found')).length;
const Chip = ({ result }: { result: Answer['result'] }) => <span className={`chip ${result === 'Found' ? 'hit' : 'miss'}`}>{result}</span>;

export function Outages() {
  return (
    <>
      <section className="frame hero compact">
        <h1>Real Kubernetes outages, tested</h1>
        <p className="lead">
          Public outages rebuilt on test clusters. Every result is shown, including misses.
        </p>
        <table className="board">
          <thead>
            <tr><th scope="col">Outage</th>{VERSIONS.map((v) => <th key={v} scope="col">Sniffdog {v}</th>)}</tr>
          </thead>
          <tbody>
            {OUTAGES.map((o) => (
              <tr key={o.id}>
                <th scope="row"><a href={`#${o.id}`}>{o.t}</a></th>
                {o.answers.map((a) => <td key={a.version}><Chip result={a.result} /></td>)}
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr><th scope="row">Causes found</th>{VERSIONS.map((v) => <td key={v}>{total(v)} of {OUTAGES.length}</td>)}</tr>
          </tfoot>
        </table>
        <p className="note">{LIMITS[0]}</p>
      </section>

      <section className="frame block tight" aria-labelledby="outages-title">
        <h2 id="outages-title">The outages</h2>
        <ol className="outages">
          {OUTAGES.map((o) => (
            <li key={o.id} id={o.id}>
              <div className="what">
                <h3>{o.t}</h3>
                <p>{o.broke}</p>
                <p className="from">Modelled on <a href={o.href}>{o.who}</a></p>
                <p className="differs">Different from the original: {o.differs}</p>
              </div>
              <div className="answers">
                {o.answers.map((a) => (
                  <div key={a.version} className={a.result === 'Found' ? 'answer' : 'answer missed'}>
                    <p className="who">Sniffdog {a.version} <Chip result={a.result} /></p>
                    <p>{a.said}</p>
                  </div>
                ))}
              </div>
            </li>
          ))}
        </ol>
      </section>

      <section className="frame block tight pair">
        <div aria-labelledby="rules-title">
          <h2 id="rules-title">Method</h2>
          <ul className="plain-list">{RULES.map((r) => <li key={r}>{r}</li>)}</ul>
        </div>
        <div aria-labelledby="limits-title">
          <h2 id="limits-title">Limits</h2>
          <ul className="plain-list">{LIMITS.slice(1).map((r) => <li key={r}>{r}</li>)}</ul>
        </div>
        <p className="more">
          <a className="link" href="/outages/log">Test history</a>
        </p>
        <p className="note">Not affiliated with the companies named. Descriptions are based on their public write-ups.</p>
      </section>
    </>
  );
}
