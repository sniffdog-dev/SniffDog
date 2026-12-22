/**
 * The opening of the bloodhound page: one figure that stays in place while the words pass over it. The figure is live (houndField.ts);
 * where the browser cannot draw it, the pen drawing stands in, and nothing moves for someone who asked for less motion.
 */

import { useEffect, useRef, useState } from 'react';
import { SOURCE_REPO } from '../content';
import { Hound } from './Hound';
import { houndField, type Field } from './houndField';
import { sculpture } from './sculpture';

const SCENES = [
  { t: 'Find the root cause', d: 'During an incident, many signals change at once. bloodhound is designed to identify the one that matters and show the evidence behind it.' },
  { t: 'Recommend the fix', d: 'bloodhound recommends a change. Where possible, Sniffdog tests it on a copy, alongside an unchanged one.' },
  { t: 'Keep you in control', d: 'bloodhound does not change your cluster on its own. You review the result and decide.' },
];

export function Launch() {
  const place = useRef<HTMLElement>(null), canvas = useRef<HTMLCanvasElement>(null);
  const [scene, setScene] = useState(0);
  const [drawn, setDrawn] = useState(true); // false: this browser cannot draw the figure

  useEffect(() => {
    const el = canvas.current, box = place.current;
    if (!el || !box) return;
    const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    let field: Field | null = null;
    const lost = () => { field?.stop(); field = null; setDrawn(false); };
    try { field = houndField(el, !still); } catch { field = null; }
    if (!field) { const later = setTimeout(() => setDrawn(false)); return () => clearTimeout(later); }
    let shown = -1;
    sculpture().then((mesh) => { field?.head(mesh); shown = -1; scroll(); }).catch(lost);
    const scroll = () => {
      const u = Math.min(SCENES.length, Math.max(0, (el.getBoundingClientRect().top - box.getBoundingClientRect().top) / el.clientHeight));
      const k = Math.floor(u), f = u - k, at = k + Math.min(1, Math.max(0, (f - 0.3) / 0.4)); // each scene rests before the next
      const near = Math.round(u);
      if (still) { if (near !== shown) field?.still(6000, near); } else field?.stage(at);
      if (near !== shown) { shown = near; setScene(near); }
    };
    const point = (e: PointerEvent) => {
      if (e.pointerType !== 'mouse') return;
      const r = el.getBoundingClientRect();
      field?.turn(((e.clientX - r.left) / r.width - 0.7) * -0.75, ((e.clientY - r.top) / r.height - 0.45) * -0.35);
    };
    scroll();
    window.addEventListener('scroll', scroll, { passive: true });
    window.addEventListener('resize', scroll);
    if (!still) window.addEventListener('pointermove', point, { passive: true });
    el.addEventListener('webglcontextlost', lost);
    return () => {
      field?.stop();
      window.removeEventListener('scroll', scroll); window.removeEventListener('resize', scroll); window.removeEventListener('pointermove', point);
      el.removeEventListener('webglcontextlost', lost);
    };
  }, []);

  return (
    <section ref={place} className={`launch ${drawn ? '' : 'plain-launch'}`} aria-labelledby="launch-title">
      {drawn && (
        <div className="launch-stage" aria-hidden="true">
          <canvas ref={canvas} />
          <p className={`launch-label unchanged ${scene === 2 ? 'on' : ''}`}>Unchanged</p>
          <p className={`launch-label changed ${scene === 2 ? 'on' : ''}`}>With the fix</p>
        </div>
      )}
      <div className="launch-words">
        <div className="frame">
          <p className="soon">Coming soon</p>
          <h1 id="launch-title">bloodhound</h1>
          <p className="lead">Our own model for Kubernetes operations. Currently in training, and designed to work inside Sniffdog.</p>
          <div className="actions">
            <a className="button" href="#model-card">Read the model card</a>
            <a className="link" href={`${SOURCE_REPO}/releases`}>Follow releases</a>
          </div>
        </div>
        {SCENES.map((s) => <div className="frame" key={s.t}><h2>{s.t}</h2><p className="lead">{s.d}</p></div>)}
      </div>
      {!drawn && <div className="frame"><Hound /></div>}
      {drawn && <p className="launch-note">Illustration only, not measured data.</p>}
    </section>
  );
}
