import { useState, type ReactNode } from 'react';
import { useSideways } from './sideways';

export function CopyButton({ text }: { text: string }) {
  const [done, setDone] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setDone(true);
      window.setTimeout(() => setDone(false), 1500);
    } catch { /* clipboard unavailable: leave the button as is */ }
  };
  return (
    <button type="button" className="copy" onClick={copy}>
      {done ? 'Copied' : 'Copy'}
    </button>
  );
}

/** A command or a config block, labelled, with its own Copy button. */
export function Code({ label, code, children }: { label: string; code: string; children?: ReactNode }) {
  const pre = useSideways<HTMLPreElement>();
  return (
    <div className="console snippet">
      <div className="console-head">
        <span>{label}</span>
        <CopyButton text={code} />
      </div>
      <pre ref={pre}><code>{children ?? code}</code></pre>
    </div>
  );
}

/** The hound. public/favicon.svg is the same drawing without the eye, for tiny sizes. */
export function Logo({ size = 24 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 512 512" aria-hidden="true" className="logo">
      <rect width="512" height="512" rx="90" fill="#1D45C4" />
      <path d="M118 220 C150 112 208 84 262 96 C302 105 320 138 342 164 C364 188 404 190 430 206 C454 222 456 262 438 288 C416 320 364 320 326 328 C302 334 294 356 298 388 C302 424 318 462 344 512 L96 512 C112 420 106 320 118 220 Z" fill="#FFFFFF" />
      <path d="M103.5 454 Q204.2 468.5 313.6 446.5 C321.1 466.3 331.4 487.8 344 512 L96 512 C99.3 493 101.7 473.7 103.4 454.1 Z M164 142 C104 148 66 218 70 304 C73 360 100 392 136 386 C186 378 214 310 216 236 C217 180 204 138 164 142 Z M396 192 C424 190 452 206 455 238 C456 260 436 264 420 254 C402 243 390 218 396 192 Z" fill="#8FA5EE" />
      <circle cx="290" cy="186" r="15" fill="#1D45C4" />
    </svg>
  );
}
