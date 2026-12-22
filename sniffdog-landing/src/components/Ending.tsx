/** How the bloodhound page ends: the hound once more, in light lines on blue, next to what works today. */

import { useRef, type PointerEvent } from 'react';
import { calm, useHound } from './figure';

export function Ending() {
  const box = useRef<HTMLElement>(null), canvas = useRef<HTMLCanvasElement>(null);
  const { field, drawn } = useHound(box, canvas, 'night');
  const move = (e: PointerEvent<HTMLElement>) => {
    if (e.pointerType !== 'mouse' || calm()) return;
    const r = e.currentTarget.getBoundingClientRect();
    field.current?.turn(((e.clientX - r.left) / r.width - 0.75) * -0.7, ((e.clientY - r.top) / r.height - 0.45) * -0.35);
  };
  return (
    <div className="frame ending-place">
      <section className="ending" ref={box} onPointerMove={move} onPointerLeave={() => field.current?.turn(0, 0)} aria-labelledby="now-title">
        {drawn && <canvas ref={canvas} aria-hidden="true" />}
        <div className="ending-words">
          <h2 id="now-title">Start with Sniffdog today</h2>
          <p>Sniffdog works now with the model provider you choose, or with a model running on your own machine.</p>
          <div className="actions">
            <a className="button" href="/docs/install">Get started free</a>
            <a className="link" href="/vision#roadmap">See the roadmap</a>
          </div>
        </div>
      </section>
    </div>
  );
}
