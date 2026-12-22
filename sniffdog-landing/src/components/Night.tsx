/**
 * The opening of the About page: one night on call, as a film that follows the scroll. The camera leaves the one lit window, the
 * lights come back in one of two towers, and the sun rises. With less motion, or on a slow line, it is four pictures.
 */

import { useEffect, useRef, useState } from 'react';
import tallFilm from '../assets/night/film-tall.bin?url';
import wideFilm from '../assets/night/film-wide.bin?url';
import tall0 from '../assets/night/tall-0.webp';
import tall1 from '../assets/night/tall-1.webp';
import tall2 from '../assets/night/tall-2.webp';
import tall3 from '../assets/night/tall-3.webp';
import wide0 from '../assets/night/wide-0.webp';
import wide1 from '../assets/night/wide-1.webp';
import wide2 from '../assets/night/wide-2.webp';
import wide3 from '../assets/night/wide-3.webp';
import { calm } from './figure';
import { film, type Film, type Part, type Reel } from './film';
import { smooth } from './lines';

const HOURS = [
  { at: 192, t: 'Built for whoever is on call', d: 'A service is failing, and someone has just been woken up. Every minute counts, and nobody has the full picture yet.' },
  { at: 206, t: 'The first fix is often a guess', d: 'It looks right, so it goes in. Sometimes it works. Sometimes it only hides the problem until the next night.' },
  { at: 221, t: 'It should be a test', d: 'We build Sniffdog so that a fix is tried on a copy first, wherever that is possible, next to an unchanged one.' },
  { at: 420, t: 'And the morning should be quiet', d: 'The service is stable, the evidence is on record, and the next person on call can read what happened.' },
];
const LAST = HOURS.length - 1;
const clock = (m: number) => `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(Math.floor(m % 60)).padStart(2, '0')}`;

/** When each part plays: out of the window, then the towers, then the morning. Every scene rests on the last frame of its part. */
const parts = (a: number, b: number, c: number): Part[] => [{ frames: a, from: 0, to: 1, fade: 0 }, { frames: b, from: 1.22, to: 2, fade: 0.36 }, { frames: c, from: 2.18, to: 3, fade: 0.3 }];
const WIDE: Reel = { frames: wideFilm, stills: [wide0, wide1, wide2, wide3], parts: parts(40, 24, 36), anchorX: 0.8, anchorY: 0.6 };
const TALL: Reel = { frames: tallFilm, stills: [tall0, tall1, tall2, tall3], parts: parts(24, 14, 22), anchorX: 0.5, anchorY: 0.75 };
/** The feet of the two towers in the picture of the third moment. */
const FEET = { wide: [[0.5194, 0.93], [0.8009, 0.93]], tall: [[0.255, 0.792], [0.7078, 0.792]] };
const PORTRAIT = '(max-aspect-ratio: 1/1)';

/** Whether a film of a few megabytes is welcome on this connection. */
function roomy() {
  const line = (navigator as Navigator & { connection?: { saveData?: boolean; effectiveType?: string } }).connection;
  return !line?.saveData && !/2g|3g/.test(line?.effectiveType ?? '');
}

export function Night() {
  const place = useRef<HTMLElement>(null), canvas = useRef<HTMLCanvasElement>(null), time = useRef<HTMLParagraphElement>(null);
  const left = useRef<HTMLParagraphElement>(null), right = useRef<HTMLParagraphElement>(null);
  const [tested, setTested] = useState(false); // the two towers are in the picture

  useEffect(() => {
    const el = canvas.current, box = place.current, stage = box?.firstElementChild as HTMLElement | null;
    if (!box || !stage || !el) return;
    const still = calm(), words = Array.from(box.querySelectorAll<HTMLElement>('.launch-words > .frame')), portrait = window.matchMedia(PORTRAIT);
    let reel: Film | null = null;
    const scroll = () => {
      const u = Math.min(LAST, Math.max(0, (stage.getBoundingClientRect().top - box.getBoundingClientRect().top) / stage.clientHeight)), near = Math.round(u);
      box.classList.toggle('day', still ? near === LAST : u > 2.62);
      if (time.current) { const k = Math.min(LAST - 1, Math.floor(u)); time.current.textContent = clock(still ? HOURS[near].at : HOURS[k].at + (HOURS[k + 1].at - HOURS[k].at) * smooth(u - k)); }
      words.forEach((w, i) => { w.style.opacity = String(i === LAST ? (still ? 1 : smooth((u - LAST + 0.24) / 0.16)) : 1 - smooth((u - i - 0.04) / 0.13)); }); // gone before they reach the clock, and the last ones wait for the light
      reel?.seek(still ? near : u);
      setTested(still ? near === 2 : u > 1.62 && u < 2.2);
    };
    const start = () => {
      reel?.stop();
      const feet = portrait.matches ? FEET.tall : FEET.wide;
      reel = film(el, portrait.matches ? TALL : WIDE, !still && roomy(), (_, at) => [left, right].forEach((label, i) => {
        const [x, y] = at(feet[i][0], feet[i][1]);
        if (label.current) { label.current.style.left = `${(x * 100).toFixed(2)}%`; label.current.style.top = `${(Math.min(0.93, y) * 100).toFixed(2)}%`; }
      }));
      scroll();
    };
    const point = (e: PointerEvent) => { if (e.pointerType === 'mouse') reel?.turn(e.clientX / window.innerWidth - 0.5, e.clientY / window.innerHeight - 0.5); };
    start();
    portrait.addEventListener('change', start);
    window.addEventListener('scroll', scroll, { passive: true }); window.addEventListener('resize', scroll);
    if (!still) window.addEventListener('pointermove', point, { passive: true });
    return () => {
      reel?.stop(); portrait.removeEventListener('change', start);
      window.removeEventListener('scroll', scroll); window.removeEventListener('resize', scroll); window.removeEventListener('pointermove', point);
    };
  }, []);

  return (
    <section ref={place} className="launch night" aria-labelledby="night-title">
      <div className="launch-stage" aria-hidden="true">
        <picture><source media={PORTRAIT} srcSet={tall0} /><img src={wide0} alt="" fetchPriority="high" /></picture>
        <canvas ref={canvas} />
        <div className="frame night-clock"><p ref={time}>{clock(HOURS[0].at)}</p></div>
        <p ref={left} className={`tower ${tested ? 'on' : ''}`}>Unchanged</p>
        <p ref={right} className={`tower better ${tested ? 'on' : ''}`}>With the fix</p>
      </div>
      <div className="launch-words">
        {HOURS.map((h, i) => (
          <div className={`frame ${i === LAST ? 'morning' : ''}`} key={h.at}>
            {i === 0 ? <h1 id="night-title">{h.t}</h1> : <h2>{h.t}</h2>}
            <p className="lead">{h.d}</p>
          </div>
        ))}
      </div>
    </section>
  );
}
