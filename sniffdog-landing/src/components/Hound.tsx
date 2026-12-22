/**
 * The coming-soon figure for bloodhound: a chart pen records a metric as usual, the incident is a spike, and the same line goes on
 * to draw a hound, from the tail over the back to the nose, and follows the trail to the cause. An illustration, not a measurement.
 */

import { useState, type CSSProperties, type ReactElement } from 'react';

const W = 1120;
const H = 430;
const STEP = 28;
const USUAL = 'M0 248.9 L7 245.9 L14 247.6 L21 245.4 L28 242.1 L35 247.8 L42 254.6 L49 253.1 L56 251.4 L63 252.7 L70 248.2 L77 242.9 L84 246.9 L91 251.7 L98 249.3 L105 248.3 L112 249.6 L119 244.2 L126 238.8 L133 243.3 L140 248.4 L147 247.9 L154 250.0 L161 253.2 L168 248.3 L175 243.5 L182 247.7 L189 251.4 L196 250.3 L203 253.0 L210 255.4 L217 248.7 L224 242.5 L231 244.8 L238 246.1 L245 244.5 L252 248.5 L259 252.0 L266 246.3 L273 241.7 L280 244.7 L287 246.0 L294 245.7 L301 251.9 L308 256.5 L315 251.5 L322 247.4 L329 249.0 L336 247.5 L343 245.5 L350 251.1';
// tail, back, head, nose, and on along the ground: one line
const LINE = 'M350 247 C362 247 371 242 374 228 C372 196 327 172 337 78 C348 140 372 178 406 189 C450 175 505 200 560 194 C600 190 622 172 656 171 C696 172 722 196 746 206 C762 194 788 199 803 216 C815 229 817 244 819 257 C822 268 838 277 850 293 C860 306 868 320 874 333 C884 341 890 354 884 363 C880 369 873 371 868 370 C876 373 880 372 884 371 L884 370.8 L891 371.1 L898 371.3 L905 369.6 L912 369.4 L919 371.8 L926 372.8 L933 372.2 L940 372.8 L947 372.6 L954 370.2 L961 369.4 L968 371.1 L975 371.5 L982 370.9 L989 371.7 L996 371.4 L1003 369.0 L1010 368.4 L1017 370.2 L1024 370.7 L1031 370.9 L1038 372.6 L1045 372.7 L1052 370.5 L1059 370.1';
const UNDER = 'M868 370 C858 387 832 384 822 366 C812 360 800 350 793 336 C780 346 752 334 740 312 C722 306 700 314 682 304 C690 324 688 344 696 358 C708 361 714 368 712 372 L676 372 C670 352 656 322 634 298 C600 318 536 304 484 264 C496 292 476 312 482 336 C484 350 492 359 500 362 C510 365 514 369 512 372 L468 372 C462 350 454 336 438 320 C414 298 388 272 374 228';
const BODY = `${LINE.slice(0, LINE.indexOf(' C876'))} ${UNDER.slice(UNDER.indexOf('C'))} Z`;
const EAR = 'M764 214 C736 230 720 284 730 330 C736 356 764 358 776 334 C789 304 792 258 784 224';
const FAR = ['M642 302 C634 324 616 344 606 362 C602 368 608 372 616 372 L634 372 C640 350 652 334 662 324',
  'M452 326 C440 340 424 350 416 362 C412 368 416 372 424 372 L446 372 C450 360 458 352 463 344'];
const FACE = ['M800 254 C805 248 813 249 817 256',
  'M803 274 C808 288 820 296 824 310',
  'M842 358 C834 356 828 350 825 342'];
const NOSE = 'M873 332 C884 341 891 354 885 363 C876 363 866 348 873 332Z';
const SCENT = 'M1062 352 C1030 338 1004 360 972 348 S916 346 896 350';

const along = (d: string) => ({ offsetPath: `path("${d}")` }) as CSSProperties;

function Drawing() {
  const grid: ReactElement[] = [];
  for (let x = 0; x <= W; x += STEP) grid.push(<path key={`x${x}`} d={`M${x} 0V${H}`} className={x % (STEP * 5) ? 'g-minor' : 'g-major'} />);
  for (let y = 8; y <= H; y += STEP) grid.push(<path key={`y${y}`} d={`M0 ${y}H${W}`} className={(y - 8) % (STEP * 5) ? 'g-minor' : 'g-major'} />);
  return (
    <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-labelledby="hound-title hound-desc">
      <title id="hound-title">A metric line that turns into a bloodhound on the trail</title>
      <desc id="hound-desc">
        An illustration. A chart pen records a metric as usual. At the incident the line jumps, and goes on to draw a bloodhound with its nose
        to the ground, following a trail to the cause.
      </desc>
      <g className="hound-grid">{grid}</g>
      <path d={BODY} className="hound-body" />
      {FAR.map((d) => <path key={d} d={d} pathLength={1} className="hound-far" />)}
      <path d={USUAL} pathLength={1} className="hound-usual" />
      <path d={UNDER} pathLength={1} className="hound-under" />
      <path d={LINE} pathLength={1} className="hound-line" />
      <g className="hound-head">
        {FACE.map((d) => <path key={d} d={d} />)}
        <circle cx="809" cy="258" r="3" />
        <path d={NOSE} className="nose" />
      </g>
      <path d={EAR} className="hound-ear" />
      {[0, 1, 2].map((i) => <circle key={i} r="3.2" className="scent" style={{ ...along(SCENT), animationDelay: `${4.6 + i * 1.1}s` }} />)}
      <circle cx="1076" cy="371" r="11" className="cause-ring" />
      <circle cx="1076" cy="371" r="5" className="cause" />
      <text x="337" y="60" className="hound-label" textAnchor="middle">incident</text>
      <text x="1076" y="344" className="hound-label late" textAnchor="middle">cause</text>
      <circle r="5" className="tip tip-usual" style={along(USUAL)} />
      <circle r="5.5" className="tip tip-line" style={along(LINE)} />
    </svg>
  );
}

export function Hound() {
  const [round, again] = useState(0);
  return (
    <figure className="hound">
      <div className="hound-paper"><Drawing key={round} /></div>
      <figcaption>
        <span>An illustration: an incident, and the trail to its cause.</span>
        <button type="button" onClick={() => again(round + 1)}>Draw it again</button>
      </figcaption>
    </figure>
  );
}
