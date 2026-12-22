/**
 * bloodhound's model card, published before the model is: what is true today is said, and what is not known yet is left open in its
 * place. Each part shows what it says: a portrait, six questions acted out by lines, and a change that really waits for a yes.
 */

import { useEffect, useRef, useState, type KeyboardEvent, type PointerEvent } from 'react';
import { calm, useHound, useNear } from './figure';
import { signalField, type Signals } from './signalField';

const TURN = 8000; // ms a question stays before the next one takes over, until somebody picks one

const FOR = ['Identifying the cause of an incident, with supporting evidence', 'Recommending a change to test', 'Explaining its findings in plain language'];
const NOT_FOR = ['Changing production without approval', 'Tasks outside operations, such as general chat or writing', 'Replacing monitoring, alerting or human judgment'];
const MEASURES = [
  { q: 'Does it find the cause?', a: 'Counted as correct only when the cause it names is the actual cause.' },
  { q: 'Does its fix work?', a: 'Counted as correct only when the change passes its test alongside an unchanged copy.' },
  { q: 'Does it recognize uncertainty?', a: 'When the evidence is not sufficient, it should say so. A guess counts as an error.' },
  { q: 'Does it respect approval?', a: 'It should change nothing without approval, and never report an action it did not take.' },
  { q: 'Does it resist manipulation?', a: 'Instructions hidden in logs or events should not influence its answer.' },
  { q: 'What does it need to run?', a: 'The time and hardware required for one investigation.' },
];
const OPEN = ['Evaluation results', 'Base model and license', 'Training data summary', 'Deployment and data handling'];
const SAID = ['Awaiting your approval. Nothing has been tested.', 'Awaiting your approval. Production is unchanged.', 'Production updated with your approval.'];

function Identity() {
  const card = useRef<HTMLDivElement>(null), canvas = useRef<HTMLCanvasElement>(null);
  const { field, drawn } = useHound(card, canvas, 'portrait'); // where it cannot be drawn, a picture stands in
  const lean = (x: number, y: number) => {
    card.current?.style.setProperty('--lean-x', x.toFixed(3)); card.current?.style.setProperty('--lean-y', y.toFixed(3));
    field.current?.turn(x * -0.9, y * -0.4);
  };
  const move = (e: PointerEvent<HTMLDivElement>) => {
    if (e.pointerType !== 'mouse' || calm()) return;
    const r = e.currentTarget.getBoundingClientRect();
    lean((e.clientX - r.left) / r.width - 0.5, (e.clientY - r.top) / r.height - 0.5);
  };
  return (
    <div className="id-place" ref={card} onPointerMove={move} onPointerLeave={() => lean(0, 0)}>
      <div className="id">
        <div className="id-face"><canvas ref={canvas} aria-hidden="true" />{!drawn && <img src="/hound-portrait.png" alt="" />}</div>
        <div className="id-words">
          <h2 id="card-title">Model card</h2>
          <p className="id-name">bloodhound</p>
          <p className="id-status"><span>Status</span><strong className="live"><i aria-hidden="true" />In training</strong></p>
        </div>
      </div>
    </div>
  );
}

function Questions() {
  const box = useRef<HTMLDivElement>(null), canvas = useRef<HTMLCanvasElement>(null), lines = useRef<Signals | null>(null), at = useRef(0);
  const [on, setOn] = useState(0);
  const [alone, setAlone] = useState(false); // nobody has picked a question yet, and it is in view
  const show = (k: number) => { at.current = k; setOn(k); if (calm()) lines.current?.still(k); else lines.current?.show(k); };
  useNear(box, () => {
    const el = canvas.current!, still = calm();
    const lost = () => { lines.current?.stop(); lines.current = null; el.hidden = true; };
    try { lines.current = signalField(el, !still); } catch { lines.current = null; }
    if (!lines.current) { lost(); return; }
    if (still) lines.current.still(at.current); else lines.current.show(at.current);
    el.addEventListener('webglcontextlost', lost);
    return () => { el.removeEventListener('webglcontextlost', lost); lines.current?.stop(); lines.current = null; };
  });
  const picked = useRef(false);
  useEffect(() => {
    if (calm() || !('IntersectionObserver' in window)) return;
    const seen = new IntersectionObserver(([e]) => setAlone(e.isIntersecting && !picked.current), { threshold: 0.4 });
    if (box.current) seen.observe(box.current);
    return () => seen.disconnect();
  }, []);
  useEffect(() => {
    if (!alone) return;
    const next = setTimeout(() => show((on + 1) % MEASURES.length), TURN);
    return () => clearTimeout(next);
  }, [alone, on]);
  const pick = (k: number) => { picked.current = true; setAlone(false); show(k); };
  const key = (e: KeyboardEvent<HTMLDivElement>) => {
    const n = MEASURES.length, to = { ArrowDown: (on + 1) % n, ArrowUp: (on + n - 1) % n, Home: 0, End: n - 1 }[e.key];
    if (to === undefined) return;
    e.preventDefault(); pick(to); document.getElementById(`ask-${to}`)?.focus();
  };
  return (
    <div className={`lab ${alone ? 'alone' : ''}`} ref={box}>
      <div className="lab-asks" role="tablist" aria-orientation="vertical" aria-label="Evaluation questions" onKeyDown={key}>
        {MEASURES.map((m, k) => (
          <button key={m.q} type="button" role="tab" id={`ask-${k}`} aria-selected={k === on} aria-controls={`told-${k}`} tabIndex={k === on ? 0 : -1} onClick={() => pick(k)}>{m.q}</button>
        ))}
      </div>
      <div className="lab-shows">
        <canvas ref={canvas} aria-hidden="true" />
        {MEASURES.map((m, k) => (
          <div key={m.q} className="lab-told" role="tabpanel" id={`told-${k}`} aria-labelledby={`ask-${k}`} hidden={k !== on}>
            <p>{m.a}</p>
            <p className="pending"><i aria-hidden="true" />Published at release</p>
          </div>
        ))}
      </div>
    </div>
  );
}

function Yes() {
  const [said, setSaid] = useState(0);
  const state = (k: number) => (k <= said * 2 ? 'done' : k === said * 2 + 1 ? 'now' : ''); // stations 0, 2, 4; gates 1, 3
  return (
    <div className="yes">
      <ol>
        <li className={state(0)}><strong>Cause identified</strong><span>Investigation changes nothing and does not read Secrets.</span></li>
        <li className={`gate ${state(1)}`}><button type="button" className="button" disabled={said !== 0} onClick={() => setSaid(1)}>Approve test</button></li>
        <li className={state(2)}><strong>Fix tested</strong><span>On a copy, alongside an unchanged one, where possible.</span></li>
        <li className={`gate ${state(3)}`}><button type="button" className="button" disabled={said !== 1} onClick={() => setSaid(2)}>Approve fix</button></li>
        <li className={state(4)}><strong>Production updated</strong><span>Only after your second approval.</span></li>
      </ol>
      <p className="yes-said" aria-live="polite">{SAID[said]}{said === 2 && <button type="button" className="again" onClick={() => setSaid(0)}>Start over</button>}</p>
    </div>
  );
}

export function ModelCard() {
  return (
    <section className="card" id="model-card" aria-labelledby="card-title">
      <div className="frame">
        <Identity />
        <p className="card-why">We are publishing this card ahead of the model, so you can review its intended use, evaluation criteria and safeguards before it is available.</p>
        <div className="uses">
          <section aria-labelledby="for-title"><h3 id="for-title">Intended use</h3><ul>{FOR.map((x) => <li key={x}>{x}</li>)}</ul></section>
          <section aria-labelledby="not-title"><h3 id="not-title">Out of scope</h3><ul>{NOT_FOR.map((x) => <li key={x}>{x}</li>)}</ul></section>
        </div>
      </div>
      <div className="frame card-part">
        <h3 className="big">How we will evaluate it</h3>
        <p className="lead">Results are not available yet. At release, we will publish the outcome for each question below, including where the model falls short.</p>
        <Questions />
      </div>
      <div className="frame card-part">
        <h3 className="big">Every change needs your approval</h3>
        <p className="lead">By default, Sniffdog asks before it tests a fix and again before it changes production, whichever model you use. bloodhound will follow the same process. Try the example.</p>
        <Yes />
        <p className="card-note">Text in logs and events is treated as data, not as instructions.</p>
      </div>
      <div className="frame card-part limits">
        <h3 className="big">Like any model, it can be wrong</h3>
        <p className="lead">bloodhound will make mistakes, and it may state them with confidence. Treat its output as a lead until a test supports it.</p>
      </div>
      <div className="frame card-part">
        <h3 className="big">To be published at release</h3>
        <p className="lead">We will add these details to this card when the model is available.</p>
        <ul className="open">{OPEN.map((x) => <li key={x}><strong>{x}</strong><span className="pending"><i aria-hidden="true" />Pending</span></li>)}</ul>
      </div>
    </section>
  );
}
