/**
 * The hero: a recorded session of the released program on a test cluster (.github/workflows/first-run.yml, paths=show).
 * Nothing in it is drawn for the site. It plays by itself, without sound, unless the visitor prefers less motion; the
 * controls pause it either way. Phones don't show it: its text is too small to read there.
 */

import { useEffect, useRef } from 'react';
import { SOURCE_REPO } from '../content';

// the numbers are the recording's own: replace them together with the files in public/demo
const RECORDING = {
  width: 1144,
  height: 850,
  opensAt: 6, // seconds: the finding is on screen, not an empty terminal; the loop shows the rest
  label: 'A recorded terminal session: Sniffdog finds that the checkout service keeps running out of memory, tests a smaller cache on a copy, shows both copies while the test runs, proves that memory use fell 67.7%, and ships the change after a person approves it.',
  caption: 'A real run on a test cluster, recorded by our CI: Sniffdog finds a service that keeps running out of memory, proposes a smaller cache, tests it on a copy next to an unchanged copy, and ships it after approval. Memory use fell 67.7% (95% interval 65.9% to 69.5%). A script presses the keys, and long waits are sped up.',
};

export function Recording() {
  const video = useRef<HTMLVideoElement>(null);
  useEffect(() => {
    if (window.matchMedia('(prefers-reduced-motion: reduce), (max-width: 640px)').matches) return;
    video.current?.play().catch(() => { /* the browser said no: the poster and the controls stay */ });
  }, []);
  return (
    <figure className="recording">
      <video ref={video} src={`/demo/sniffdog.mp4#t=${RECORDING.opensAt}`} poster="/demo/sniffdog.png" width={RECORDING.width} height={RECORDING.height}
        muted loop playsInline controls preload="metadata" aria-label={RECORDING.label} />
      <figcaption>
        {RECORDING.caption}{' '}
        <a className="link" href={`${SOURCE_REPO}/blob/main/.github/workflows/first-run.yml`}>Rerun it yourself</a>
      </figcaption>
    </figure>
  );
}
