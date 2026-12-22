/**
 * A short film that follows the scroll. The frames come in one file, most needed first, and are unpacked only around the place where
 * the person is; wherever the film rests, a sharper still takes over. Plain 2D canvas, no library.
 */

/** Part of the film: its frames, and the stretch of scroll over which it plays. It fades in over the first ``fade`` of that stretch. */
export type Part = { frames: number; from: number; to: number; fade: number };
export type Reel = { frames: string; stills: string[]; parts: Part[]; anchorX: number; anchorY: number };
export type Film = { stop: () => void; seek: (u: number) => void; turn: (x: number, y: number) => void };
/** Where a point of the picture, from 0 to 1, is on the canvas. */
export type Place = (x: number, y: number) => [number, number];

const AHEAD = 9, BEHIND = 4, KEEP = 10, AT_ONCE = 4;

/** Reads [index, length, bytes] after [index, length, bytes], and hands every frame on as it arrives. */
async function unpack(url: string, signal: AbortSignal, got: (index: number, frame: Blob) => void) {
  const answer = await fetch(url, { signal });
  if (!answer.ok || !answer.body) throw new Error(`film: ${answer.status}`);
  const reader = answer.body.getReader();
  let held = new Uint8Array(0);
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return;
    const next = new Uint8Array(held.length + value.length);
    next.set(held); next.set(value, held.length); held = next;
    let at = 0;
    while (held.length - at >= 8) {
      const head = new DataView(held.buffer, held.byteOffset + at, 8), size = head.getUint32(4, true);
      if (held.length - at - 8 < size) break;
      got(head.getUint32(0, true), new Blob([held.slice(at + 8, at + 8 + size)], { type: 'image/webp' }));
      at += 8 + size;
    }
    held = held.slice(at);
  }
}

const picture = async (url: string, signal: AbortSignal) => createImageBitmap(await (await fetch(url, { signal })).blob());

/** Plays ``reel`` on ``canvas``. With ``moving`` off it shows only the stills. ``tell`` hears of every drawing. */
export function film(canvas: HTMLCanvasElement, reel: Reel, moving: boolean, tell?: (u: number, place: Place) => void): Film | null {
  const ink = canvas.getContext('2d', { alpha: false });
  if (!ink || !('createImageBitmap' in window)) return null;
  const quit = new AbortController(), first: number[] = [];
  let total = 0;
  for (const p of reel.parts) { first.push(total); total += p.frames; }
  const packed = new Map<number, Blob>(), open = new Map<number, ImageBitmap>(), busy = new Set<number>(), stills: Array<ImageBitmap | undefined> = [];
  let want = 0, now = 0, wantX = 0, wantY = 0, x = 0, y = 0, sharp = 0, settled = 0, last = 0, tick = 0, seen = true, stopped = false, dirty = true, way = 1;

  const still = (i: number) => { if (reel.stills[i] && !(i in stills)) { stills[i] = undefined; picture(reel.stills[i], quit.signal).then((b) => { stills[i] = b; dirty = true; }, () => {}); } };
  const nearest = (part: number, frame: number) => {
    for (let d = 0; d < reel.parts[part].frames; d++) for (const f of [frame - d, frame + d]) { const b = f >= 0 && f < reel.parts[part].frames && open.get(first[part] + f); if (b) return b; }
    return null;
  };
  /** Unpack what is about to be seen, and let go of what is not. */
  function tend(centre: number) {
    const wanted: number[] = [];
    for (let d = 0; d <= AHEAD; d++) { wanted.push(centre + d * way); if (d && d <= BEHIND) wanted.push(centre - d * way); }
    for (const i of wanted) {
      const blob = packed.get(i);
      if (!blob || open.has(i) || busy.has(i) || busy.size >= AT_ONCE) continue;
      busy.add(i);
      createImageBitmap(blob).then((b) => { busy.delete(i); if (stopped) b.close(); else { open.set(i, b); dirty = true; } }, () => { busy.delete(i); packed.delete(i); });
    }
    for (const [i, b] of open) if (Math.abs(i - centre) > KEEP && open.size > 6) { b.close(); open.delete(i); }
  }
  function draw(ms: number) {
    const dense = Math.min(2, window.devicePixelRatio || 1), w = Math.min(2560, Math.round(canvas.clientWidth * dense)), h = Math.round(w * canvas.clientHeight / Math.max(1, canvas.clientWidth));
    if (!w || !h) return;
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    const drift = moving ? 1.018 + 0.012 * Math.sin(ms / 5200) : 1, side = moving ? x * 0.014 : 0, rise = moving ? y * 0.01 : 0;
    let place: Place = (a, b) => [a, b];
    const put = (b: ImageBitmap, alpha: number) => {
      const k = Math.max(w / b.width, h / b.height) * drift, bw = b.width * k, bh = b.height * k;
      const left = Math.min(0, Math.max(w - bw, (w - bw) * reel.anchorX - side * w)), top = Math.min(0, Math.max(h - bh, (h - bh) * reel.anchorY - rise * h));
      ink!.globalAlpha = alpha; ink!.drawImage(b, left, top, bw, bh);
      place = (a, c) => [(left + a * bw) / w, (top + c * bh) / h];
    };
    ink!.imageSmoothingQuality = 'high';
    const scene = Math.round(now), rest = stills[scene];
    if (!moving) { if (rest) put(rest, 1); tell?.(now, place); return; }
    let any = false;
    reel.parts.forEach((p, i) => {
      if (now < p.from && i) return;
      const next = reel.parts[i + 1];
      if (next && now >= next.from + (next.to - next.from) * next.fade) return; // covered by the part that follows
      const g = Math.min(1, Math.max(0, (now - p.from) / (p.to - p.from))) * (p.frames - 1), f = g + (Math.round(g) - g) * settled, a = Math.floor(f); // two frames mix only while it moves
      const alpha = i ? Math.min(1, (now - p.from) / ((p.to - p.from) * p.fade)) : 1;
      const one = nearest(i, a), two = open.get(first[i] + a + 1);
      if (!one) return;
      put(one, any || !i ? alpha : 1); any = true;
      const mix = Math.min(1, Math.max(0, (f - a - 0.2) / 0.6));
      if (two && mix > 0) put(two, alpha * mix);
    });
    if (rest && (sharp > 0 || !any)) { put(rest, any ? sharp : 1); any = true; }
    if (any) { canvas.dataset.ready = ''; tell?.(now, place); }
  }
  function loop(ms: number) {
    if (stopped) return;
    tick = requestAnimationFrame(loop);
    if (!seen || document.hidden) { last = 0; return; }
    const step = Math.min(3, last ? (ms - last) / 16 : 1), before = now;
    last = ms;
    now += (want - now) * (1 - Math.pow(0.9, step));
    if (Math.abs(want - now) < 0.0008) now = want;
    x += (wantX - x) * 0.05 * step; y += (wantY - y) * 0.05 * step;
    if (now !== before) way = now > before ? 1 : -1;
    const scene = Math.round(now), close = Math.abs(now - scene) < 0.004;
    sharp = Math.min(1, Math.max(0, sharp + (close ? 0.05 : -0.2) * step));
    settled = Math.min(1, Math.max(0, settled + (Math.abs(want - now) < 0.004 ? 0.1 : -0.3) * step));
    still(scene);
    const part = reel.parts.findLastIndex((p, i) => !i || now >= p.from), p = reel.parts[part];
    tend(first[part] + Math.round(Math.min(1, Math.max(0, (now - p.from) / (p.to - p.from))) * (p.frames - 1)));
    draw(ms);
  }
  const watch = 'IntersectionObserver' in window ? new IntersectionObserver(([e]) => { seen = e.isIntersecting; if (!seen) { open.forEach((b) => b.close()); open.clear(); } }) : null;
  watch?.observe(canvas);
  still(0);
  if (moving) {
    tick = requestAnimationFrame(loop);
    unpack(reel.frames, quit.signal, (i, b) => { packed.set(i, b); }).then(() => reel.stills.forEach((_, i) => still(i)), () => reel.stills.forEach((_, i) => still(i)));
  } else {
    reel.stills.forEach((_, i) => still(i));
    const size = () => canvas.clientWidth * 1e4 + canvas.clientHeight, show = () => { if (stopped) return; tick = requestAnimationFrame(show); if (dirty || now !== want || size() !== last) { dirty = false; now = want; last = size(); draw(0); if (stills[Math.round(now)]) canvas.dataset.ready = ''; } };
    tick = requestAnimationFrame(show);
  }
  return {
    stop: () => { stopped = true; cancelAnimationFrame(tick); quit.abort(); watch?.disconnect(); open.forEach((b) => b.close()); stills.forEach((b) => b?.close()); },
    seek: (u) => { want = u; },
    turn: (a, b) => { wantX = a; wantY = b; },
  };
}
