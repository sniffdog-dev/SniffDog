import { useEffect, useState } from 'react';

const URL_STATUS = 'https://api.sniffdog.dev/v1/status';
const FRESH = 15 * 60_000; // checked every 5 minutes: older than this, we do not know
type Day = { day: string; checks: number; failures: number };
type Told = { checked_at: number | null; team_service: 'up' | 'down' | 'unknown'; days: Day[] };
type Seen = { state: 'asking' | 'up' | 'down' | 'unknown'; at?: number; days: Day[] };

const HEAD = {
  asking: 'Checking…', up: 'Everything is working', down: 'The team service is not answering', unknown: 'We can’t tell right now',
};
const SAYS = {
  asking: '', up: '',
  down: 'Work on your own machine goes on, and your records are sent when it is back. Teammates’ fixes and shared history wait until then.',
  unknown: 'The check itself did not answer. That does not mean the team service is down.',
};

/** Read once a minute while the page is open. What is shown comes from the check, never from a guess. */
function useStatus(): Seen {
  const [seen, setSeen] = useState<Seen>({ state: 'asking', days: [] });
  useEffect(() => {
    let open = true;
    const ask = () => fetch(URL_STATUS, { signal: AbortSignal.timeout(10_000) })
      .then((r) => (r.ok ? (r.json() as Promise<Told>) : Promise.reject(new Error('no answer'))))
      .then((t) => {
        const fresh = t.checked_at !== null && Date.now() - t.checked_at < FRESH;
        if (open) setSeen({ state: fresh ? t.team_service : 'unknown', at: t.checked_at ?? undefined, days: t.days });
      })
      .catch(() => { if (open) setSeen((s) => ({ ...s, state: 'unknown' })); });
    void ask();
    const timer = setInterval(() => void ask(), 60_000);
    return () => { open = false; clearInterval(timer); };
  }, []);
  return seen;
}

const word = (d: Day) => (d.failures === 0 ? 'every check answered' : `${d.failures} of ${d.checks} checks failed`);

export function Status() {
  const { state, at, days } = useStatus();
  return (
    <section className="frame terms">
      <nav className="crumbs" aria-label="Breadcrumb"><a href="/">Home</a> <span aria-hidden="true">/</span> <span>Status</span></nav>
      <h1>Status</h1>
      <div className={`status-now status-${state}`} role="status">
        <p><strong>{HEAD[state]}</strong></p>
        {SAYS[state] && <p>{SAYS[state]}</p>}
        {at && <p className="plan-note">Last checked {new Date(at).toLocaleString()}. Checked every 5 minutes.</p>}
      </div>
      <div className="terms-body">
        {days.length > 0 && (
          <section>
            <h2>Team service, by day</h2>
            <ol className="status-days">
              {days.map((d) => (
                <li key={d.day} className={d.failures === 0 ? 'ok' : d.failures > 1 ? 'bad' : 'some'} title={`${d.day}: ${word(d)}`}>
                  <span className="sr-only">{d.day}: {word(d)}</span>
                </li>
              ))}
            </ol>
            <p className="plan-note">{days[0].day} to {days[days.length - 1].day}</p>
          </section>
        )}
        <section>
          <h2>What this covers</h2>
          <p>
            The hosted service of the Team plan. The free product runs on your own machine with your own model provider, and does not
            depend on it. Something wrong that you don’t see here? <a href="/support">Tell us</a>.
          </p>
        </section>
      </div>
    </section>
  );
}
