import { useEffect, useRef } from 'react';

/** What scrolls sideways can be reached and moved with the keyboard; what fits is not a stop for Tab. */
export function useSideways<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const seen = new ResizeObserver(() => {
      if (el.scrollWidth > el.clientWidth) el.tabIndex = 0;
      else el.removeAttribute('tabindex');
    });
    seen.observe(el);
    return () => seen.disconnect();
  }, []);
  return ref;
}
