import { useEffect, useRef, useState, type RefObject } from 'react';
import { houndField, type Field } from './houndField';
import { sculpture } from './sculpture';

/** Whether this person asked for less motion. */
export const calm = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

/** Runs ``start`` once, shortly before ``box`` comes into view, and cleans up after it. */
export function useNear(box: RefObject<HTMLElement | null>, start: () => (() => void) | void) {
  const run = useRef(start);
  useEffect(() => {
    let stop: (() => void) | void;
    const el = box.current;
    if (!el || !('IntersectionObserver' in window)) return;
    const near = new IntersectionObserver(([e]) => { if (e.isIntersecting) { near.disconnect(); stop = run.current(); } }, { rootMargin: '500px' });
    near.observe(el);
    return () => { near.disconnect(); stop?.(); };
  }, [box]);
}

/** The hound on ``canvas`` once ``box`` is near. ``drawn`` turns false where this browser cannot draw it. */
export function useHound(box: RefObject<HTMLElement | null>, canvas: RefObject<HTMLCanvasElement | null>, look: 'portrait' | 'night') {
  const field = useRef<Field | null>(null);
  const [drawn, setDrawn] = useState(true);
  useNear(box, () => {
    const el = canvas.current!, still = calm();
    let gone = false;
    const lost = () => { field.current?.stop(); field.current = null; setDrawn(false); };
    try { field.current = houndField(el, !still, look); } catch { field.current = null; }
    if (!field.current) { lost(); return; }
    el.addEventListener('webglcontextlost', lost);
    sculpture().then((mesh) => { if (gone) return; field.current?.head(mesh); if (still) field.current?.still(6000); }).catch(lost);
    return () => { gone = true; el.removeEventListener('webglcontextlost', lost); field.current?.stop(); field.current = null; };
  });
  return { field, drawn };
}
