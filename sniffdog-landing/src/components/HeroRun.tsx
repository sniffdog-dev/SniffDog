/**
 * The hero, as one sequence: a terminal session finds the cause and proposes a fix, a person approves a test,
 * and then the strip chart records the two copies parting and stamps the verdict. The session and the chart
 * tell the same made-up incident (the numbers match Trace.tsx); nothing here is a real measurement.
 *
 * The lines are in the HTML from the start (prerendered, readable without JavaScript); CSS only reveals them in
 * turn. With reduced motion everything is shown at once.
 */

import type { CSSProperties } from 'react';
import { Trace } from './Trace';

type Line = { kind: 'cmd' | 'out' | 'ask' | 'run'; text: string; label?: string };

const SESSION: Line[] = [
  { kind: 'cmd', text: 'sniffdog' },
  { kind: 'out', label: 'incident', text: 'checkout: 4.6% of requests failing since 14:02' },
  { kind: 'out', label: 'cause', text: 'cache fills the memory limit, so pods keep restarting (CACHE_MB=512)' },
  { kind: 'out', label: 'fix', text: 'lower CACHE_MB to 128; expect errors down at least 20% within 10 min' },
  { kind: 'ask', text: 'Test it on a copy next to an unchanged copy? [y/N] y' },
  { kind: 'run', text: 'Both copies are taking a share of live traffic…' },
];

const STEP = 0.55; // seconds between lines
export const FEED_DELAY = SESSION.length * STEP + 0.3; // the chart starts once the session has finished

export function HeroRun() {
  return (
    <div className="run" style={{ '--feed-delay': `${FEED_DELAY}s` } as CSSProperties}>
      <div className="console run-term" role="img"
        aria-label="An illustrative Sniffdog session: an incident on checkout, its cause, a proposed fix, and a person approving a test on a copy.">
        <div className="console-head"><span>Terminal</span></div>
        <pre>
          {SESSION.map((l, i) => (
            <span key={i} className={`tl tl-${l.kind}`} style={{ '--i': i } as CSSProperties} aria-hidden="true">
              {l.kind === 'cmd' && <span className="tl-prompt">$ </span>}
              {l.label && <span className="tl-label">{l.label.padEnd(9)}</span>}
              {l.text}
            </span>
          ))}
        </pre>
      </div>
      <Trace />
    </div>
  );
}
