// Every time the rebuilt outages were run, and what came back. Newest last.

const OUTAGES = ['DNS', 'Webhook', 'Network', 'Memory', 'Priority'] as const;
type Result = 'Found' | 'Missed' | 'Warned only' | 'Not built' | null;
type Row = { version: string; results: Result[] };
type Attempt = { t: string; note?: string; rows: Row[] };

const ATTEMPTS: Attempt[] = [
  { t: 'Initial run', note: 'The network test failed to build.',
    rows: [{ version: '0.2.11', results: ['Found', 'Missed', 'Not built', 'Found', 'Found'] }] },
  { t: 'Network retest', rows: [{ version: '0.2.11', results: [null, null, 'Missed', null, null] }] },
  { t: 'First fix', note: 'Scoring tightened: a warning no longer counts.',
    rows: [{ version: 'Pre-release', results: ['Found', 'Warned only', null, 'Found', null] }] },
  { t: 'Full retest', note: 'Run twice, with the same results.',
    rows: [{ version: 'Pre-release', results: ['Found', 'Found', 'Found', 'Found', 'Found'] }] },
  { t: 'Closer network rebuild', note: 'Updated to match the original write-up.',
    rows: [
      { version: '0.2.11', results: [null, null, 'Missed', null, null] },
      { version: 'Pre-release', results: [null, null, 'Found', null, null] },
    ] },
  { t: 'Released versions',
    rows: [
      { version: '0.2.11', results: ['Found', 'Missed', 'Missed', 'Found', 'Found'] },
      { version: '0.2.12', results: ['Found', 'Found', 'Found', 'Found', 'Found'] },
    ] },
  { t: 'Rerun on 0.4.0', note: '22 December 2026. Same tests and criteria.',
    rows: [{ version: '0.4.0', results: ['Found', 'Found', 'Found', 'Found', 'Found'] }] },
];

const tone = (r: Result) => (r === 'Found' ? 'hit' : r === 'Missed' || r === 'Warned only' ? 'miss' : 'other');

export function OutageLog() {
  return (
    <>
      <section className="frame hero compact">
        <h1>Test history</h1>
        <p className="lead">
          All test runs, including misses. Runs 1 to 6 took place on 19 December 2026.
        </p>
      </section>

      <section className="frame log" aria-label="Test runs">
        <table>
          <thead>
            <tr>
              <th scope="col">Run</th>
              <th scope="col">Sniffdog</th>
              {OUTAGES.map((o) => <th key={o} scope="col">{o}</th>)}
            </tr>
          </thead>
          {ATTEMPTS.map((a, n) => (
            <tbody key={a.t}>
              {a.rows.map((row, i) => (
                <tr key={row.version}>
                  {i === 0 && (
                    <th scope="rowgroup" rowSpan={a.rows.length}>
                      <span className="name">{n + 1}. {a.t}</span>
                      {a.note && <span className="why">{a.note}</span>}
                    </th>
                  )}
                  <td className="version" data-released={/^\d/.test(row.version) || undefined}>{row.version}</td>
                  {row.results.map((r, k) => (
                    <td key={OUTAGES[k]} data-outage={OUTAGES[k]} className={r ? undefined : 'none'}>
                      {r ? <span className={`chip ${tone(r)}`}>{r}</span> : <span aria-label="not run">–</span>}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          ))}
        </table>
        <p className="note">
          A dash means not run.
        </p>
        <p className="more">
          <a className="link" href="/outages">Back to results</a>
        </p>
      </section>
    </>
  );
}
