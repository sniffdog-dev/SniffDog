/**
 * Six small scenes on a field of metric lines, one for each question the model card asks. They act out what the question means.
 * Illustrations: nothing in them is measured. WebGL2, no library.
 */

import { FAINT, HARM, INKY, PAPER, PEN, SLOW, giveUp, program, ready, rowsMesh, smooth } from './lines';

const SCENES = `#version 300 es
precision highp float;
layout(location=0) in vec4 a; // column 0..1, row 0..1 (back to front), side -1|1, 0 cover | 1 line
uniform vec2 uView; uniform float uTime,uDpr,uCols,uRows,uMix; uniform vec2 uSince; uniform ivec2 uKind;
out vec3 vInk; out float vCover; out vec2 vAt; // pen, ink, harm
float h1(float n){return fract(sin(n*127.1)*43758.5453);}
float bell(float x,float c,float w){float d=(x-c)/w;return exp(-d*d);}
float row(float y,float at){return step(abs(y-(floor(at*uRows)+.5)/uRows),.3/uRows);}
float top(float y){return step(y,1./uRows);} // the front row, lifted: nothing is drawn over it
float ease(float a,float b,float x){return smoothstep(a,b,x);}
float ridge(float x,float c,float s){float t=uTime*1.5;return bell(x,c,.05)*(.84+.16*sin(t+s))+.5*bell(x,c-.075,.03)*(.8+.2*sin(t*1.7+s))+.6*bell(x,c+.07,.034)*(.8+.2*sin(t*1.3+2.+s));}
vec4 scene(int k,vec2 q,float t){ // height, pen, ink, harm
  vec4 o=vec4(0.);
  if(k==0){ // many signals move, one is the cause: it is looked for, and found
    vec2 c[7]=vec2[7](vec2(.2,.72),vec2(.8,.8),vec2(.34,.36),vec2(.62,.52),vec2(.16,.5),vec2(.86,.32),vec2(.46,.84));
    float s=mod(t,8.);
    for(int i=0;i<7;i++){ float f=float(i); bool main_=i==3; float m=bell(q.x,c[i].x,main_?.062:.045)*bell(q.y,c[i].y,main_?.05:.035);
      o.x+=m*(main_?.34:.1+.05*sin(uTime*1.3+f*2.));
      float at=.7*(f<3.?f+1.:0.); float on_=main_?ease(3.,3.6,s)*ease(8.,7.5,s):i<3?ease(at-.25,at,s)*ease(at+.6,at+.35,s):0.;
      o.y+=on_*bell(q.x,c[i].x,.13)*bell(q.y,c[i].y,.034); }
  } else if(k==1){ // the same trouble twice; the fix goes into one of them
    float r=bell(q.y,.46,.055),down=1.-.92*ease(1.,3.2,mod(t,8.))*ease(8.,7.4,mod(t,8.));
    o.x=r*.36*(ridge(q.x,.27,0.)+ridge(q.x,.73,1.)*down); float crest=bell(q.y,.46,.026);
    o.z=crest*ease(.24,.1,abs(q.x-.27)); o.y=crest*ease(.24,.1,abs(q.x-.73));
  } else if(k==2){ // the line stops where the evidence does
    float r=top(q.y),known=ease(.62,.5,q.x); o.y=r*known; o.x=r*(.48+known*(.05*sin(q.x*17.-uTime*1.2)+.028*sin(q.x*41.+uTime*.9))); o.w=0.;
    o.x+=(1.-r)*.012*sin(q.x*9.+uTime*.5)*ease(.5,.7,q.x);
  } else if(k==3){ // between two rails, whatever it does
    float r=top(q.y); o.z=max(row(q.y,.66),row(q.y,.3)); o.y=r; o.x=r*(.47+.085*sin(q.x*7.-uTime*1.1)+.045*sin(q.x*15.+uTime*.8));
  } else if(k==4){ // something pulls at it; it stays straight
    float p=.5+.5*sin(uTime*.9-1.2); float m=bell(q.x,.52,.11)*bell(q.y,.64,.06); o.x=m*.28*p*(1.+.12*sin(q.x*60.+uTime*5.));
    o.w=bell(q.x,.52,.17)*bell(q.y,.64,.045)*ease(.1,.5,p); o.y=top(q.y); o.x+=o.y*.45;
  } else { // what one investigation takes, from its start to its end
    float s=mod(t,7.)/4.6; float done=ease(s+.01,s-.01,(q.x-.12)/.76)*ease(1.5,1.42,s); float shape=ease(.12,.24,q.x)*ease(.88,.62,q.x)*(.75+.25*sin(q.x*21.+1.));
    float r=bell(q.y,.46,.07); o.x=r*.24*shape*mix(.18,1.,done); o.y=bell(q.y,.46,.045)*done*ease(.08,.14,q.x)*ease(.92,.86,q.x);
  }
  return o;
}
vec4 field(vec2 q){return mix(scene(uKind.x,q,uSince.x),scene(uKind.y,q,uSince.y),uMix);}
float height(vec2 q,out vec4 f){ f=field(q); float r=floor(q.y*uRows+.5),x=q.x*1.15,t=uTime;
  float n=.5*sin(x*19.+r*1.7+t*.9+h1(r)*6.3)+.32*sin(x*43.-r*2.3+t*1.4)+.18*sin(x*97.+r*4.1-t*2.1);
  return f.x+n*.0068*(1.-clamp(f.y+f.z+f.w,0.,1.)*.85); }
void main(){
  vec2 q=a.xy; float e=1./uCols; vec4 f,u; float h=height(q,f),hr=height(q+vec2(e,0.),u);
  vec2 p=vec2(q.x*uView.x,(q.y+h)*uView.y),d=normalize(vec2(e*uView.x,(hr-h)*uView.y));
  vInk=clamp(f.yzw,0.,1.); float w=max(.75,max(vInk.x*2.9,max(vInk.y*2.,vInk.z*2.2)));
  if(a.w<.5)p.y-=a.z>0.||a.y<1./uRows?0.:(max(h,0.)+1.6/uRows)*uView.y; else p+=vec2(-d.y,d.x)*a.z*(w*uDpr*.5+.6);
  vCover=1.-a.w; vAt=q; gl_Position=vec4(p/uView*2.-1.,0.,1.);
}`;

const INK = `#version 300 es
precision highp float;
in vec3 vInk; in float vCover; in vec2 vAt; uniform vec3 uPaper,uFaint,uPen,uDark,uHarm; out vec4 o;
void main(){
  if(vCover>.5){o=vec4(uPaper,1.);return;}
  float side=smoothstep(0.,.06,vAt.x)*smoothstep(1.,.94,vAt.x)*smoothstep(1.,.92,vAt.y)*max(smoothstep(0.,.04,vAt.y),smoothstep(.1,.7,vInk.x)); // what is lifted does not fade
  vec3 c=mix(mix(mix(uFaint,uDark,vInk.y*.85),uHarm,smoothstep(.05,.7,vInk.z)),uPen,smoothstep(.1,.7,vInk.x));
  o=vec4(c,side);
}`;

export type Signals = { show: (scene: number) => void; still: (scene: number) => void; stop: () => void };

export function signalField(canvas: HTMLCanvasElement, moving = true): Signals | null {
  const gl = canvas.getContext('webgl2', { antialias: true, alpha: false, failIfMajorPerformanceCaveat: true, preserveDrawingBuffer: !moving });
  if (!gl) return null;
  gl.clearColor(...PAPER, 1); gl.clear(gl.COLOR_BUFFER_BIT); // paper, not black, until the first picture
  const COLS = 260, ROWS = 62, p = program(gl, SCENES, INK), rows = rowsMesh(gl, COLS, ROWS);
  const names = ['uView', 'uTime', 'uDpr', 'uCols', 'uRows', 'uMix', 'uSince', 'uKind', 'uPaper', 'uFaint', 'uPen', 'uDark', 'uHarm'] as const;
  let at = {} as Record<(typeof names)[number], WebGLUniformLocation | null>, able = false;
  const check = () => {
    able ||= ready(gl, [p]);
    if (able && !('uView' in at)) at = Object.fromEntries(names.map((n) => [n, gl.getUniformLocation(p, n)])) as typeof at;
    return able;
  };
  let from = 0, to = 0, began = 0, since: [number, number] = [0, 0], seen = false, stopped = false, frame = 0, last = 0;
  let sharp = Math.min(2, window.devicePixelRatio || 1), late = 0, counted = 0;

  function draw(ms: number, mix: number, sinceFrom: number, sinceTo: number) {
    const g = gl!, w = Math.round(canvas.clientWidth * sharp), h = Math.round(canvas.clientHeight * sharp);
    if (!w || !h) return;
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    g.viewport(0, 0, w, h); g.clearColor(...PAPER, 1); g.clear(g.COLOR_BUFFER_BIT);
    g.enable(g.BLEND); g.blendFuncSeparate(g.SRC_ALPHA, g.ONE_MINUS_SRC_ALPHA, g.ONE, g.ONE);
    g.useProgram(p); g.bindVertexArray(rows.vao);
    g.uniform2f(at.uView, w, h); g.uniform1f(at.uTime, ms / 1000); g.uniform1f(at.uDpr, sharp); g.uniform1f(at.uCols, COLS); g.uniform1f(at.uRows, ROWS);
    g.uniform1f(at.uMix, mix); g.uniform2f(at.uSince, sinceFrom / 1000, sinceTo / 1000); g.uniform2i(at.uKind, from, to);
    g.uniform3f(at.uPaper, ...PAPER); g.uniform3f(at.uFaint, ...FAINT); g.uniform3f(at.uPen, ...PEN); g.uniform3f(at.uDark, ...INKY); g.uniform3f(at.uHarm, ...HARM);
    g.drawElements(g.TRIANGLES, rows.count, g.UNSIGNED_INT, 0);
  }
  function loop(ms: number) {
    if (stopped) return;
    frame = requestAnimationFrame(loop);
    if (!seen || document.hidden) { last = 0; return; }
    try { if (!check()) return; } catch { giveUp(canvas); return; }
    if (!began) { began = ms; since = [ms, ms]; }
    const step = last ? ms - last : 16;
    last = ms;
    if (step < 250 && ++counted > 20) {
      late += step > SLOW ? 1 : 0;
      if (counted >= 80) { if (late > 25 && sharp > 0.75) sharp = Math.max(0.75, sharp * 0.72); counted = late = 0; }
    }
    draw(ms - began, smooth((ms - since[1]) / 700), ms - since[0], ms - since[1]);
  }
  const watch = 'IntersectionObserver' in window ? new IntersectionObserver(([e]) => { seen = e.isIntersecting; }) : null;
  if (watch) watch.observe(canvas); else seen = true;
  if (moving) frame = requestAnimationFrame(loop);
  return {
    show: (k) => { if (k === to) return; from = to; to = k; since = [since[1], performance.now()]; },
    still: function again(k) {
      if (stopped) return;
      from = to = k;
      try { check(); } catch { giveUp(canvas); return; }
      if (able) draw(4200, 1, 4200, 4200); else setTimeout(() => { if (to === k) again(k); }, 40);
    },
    stop: () => { stopped = true; cancelAnimationFrame(frame); watch?.disconnect(); },
  };
}
