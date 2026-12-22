/**
 * bloodhound's figure: a field of metric lines that takes shape. A hound's head, sculpted beforehand and baked to a small mesh with its
 * light and shadow, is drawn to a height map; every line of the field is lifted by it and drawn thicker where the head is dark, and front
 * lines cover the ones behind. The same field then shows one signal that stands out, a change next to an unchanged copy, and calm.
 * WebGL2, no library. An illustration: nothing in it is measured.
 */

import { CHALK, DUSK, FAINT, INKY, PAPER, PEN, SLOW, giveUp, program, ready, rowsMesh, smooth } from './lines';

const HEAD = `#version 300 es
precision highp float;
layout(location=0) in vec3 aAt; layout(location=1) in vec2 aNormal; layout(location=2) in vec2 aTone; // tone, how much it hangs
uniform vec2 uTurn,uSpan; uniform float uTime,uSniff;
out vec3 vNormal; out float vTone,vZ,vWet;
mat2 rot(float a){float c=cos(a),s=sin(a);return mat2(c,-s,s,c);}
void main(){
  vec3 p=aAt*1.5,n=vec3(aNormal,1.-abs(aNormal.x)-abs(aNormal.y)); if(n.z<0.)n.xy=(1.-abs(n.yx))*vec2(n.x<0.?-1.:1.,n.y<0.?-1.:1.); n=normalize(n);
  float side=p.x<0.?-1.:1.; vec3 q=vec3(abs(p.x),p.yz);
  vWet=max(smoothstep(.17,.13,length((p-vec3(0.,-.06,1.1))*vec3(1.,1.2,1.))),smoothstep(.085,.07,length(q-vec3(.2,.25,.335))));
  p.y+=uSniff*.014*smoothstep(.3,.0,length(p-vec3(0.,-.06,1.1)));
  vec3 root=vec3(side*.37,.36,-.1),e=p-root; // the ears swing from where they grow
  e.xy=rot(aTone.y*side*(.05*sin(uTime*.9+side*.6)+uTurn.x*.12)-aTone.y*side*.03)*e.xy; e.yz=rot(aTone.y*.07*sin(uTime*.7+side))*e.yz; p=root+e;
  p.xz=rot(-uTurn.x)*p.xz; p.yz=rot(-uTurn.y)*p.yz; n.xz=rot(-uTurn.x)*n.xz; n.yz=rot(-uTurn.y)*n.yz;
  vNormal=n; vTone=aTone.x; vZ=p.z; gl_Position=vec4((p.xy+vec2(0.,.12))/(uSpan*.5),-p.z*.55,1.);
}`;

const LIGHT = `#version 300 es
precision highp float;
in vec3 vNormal; in float vTone,vZ,vWet; out vec4 o; // height, darkness, there or not
void main(){
  vec3 n=normalize(vNormal),l=normalize(vec3(-.55,.7,.62));
  float glint=pow(max(dot(reflect(-l,n),vec3(0.,0.,1.)),0.),26.)*.55*vWet;
  o=vec4(clamp((vZ+.75)/1.95,0.,1.),1.-clamp((vTone+glint)*mix(.55,1.,smoothstep(0.,.32,n.z)),0.,1.),1.,1.);
}`;

const LINES = `#version 300 es
precision highp float;
layout(location=0) in vec4 a; // column 0..1, row 0..1 (back to front), side -1|1, 0 cover | 1 line
uniform sampler2D uMap; uniform vec2 uView,uTexel; uniform float uTime,uRise,uDpr,uAspect,uCols,uRows; uniform vec4 uStage; uniform vec3 uPlace; uniform float uSweep,uFlip; uniform vec2 uPeak; // how high the signals are, how far down they stand
out float vInk,vCover,vCut,vOther; out vec2 vAt;
float h1(float n){return fract(sin(n*127.1)*43758.5453);}
float depth(vec2 uv){return texture(uMap,uv).r;}
float on(vec2 uv){return texture(uMap,uv).b;}
vec2 toMap(vec2 q){return (q-uPlace.xy)/uPlace.z*vec2(uAspect,1.)+.5;}
float inside(vec2 m){return step(0.,m.x)*step(m.x,1.)*step(0.,m.y)*step(m.y,1.);}
float noise(vec2 q){float r=floor(q.y*uRows+.5);float x=q.x*uAspect;float t=uTime;
  return .5*sin(x*19.+r*1.7+t*.9+h1(r)*6.3)+.32*sin(x*43.-r*2.3+t*1.4)+.18*sin(x*97.+r*4.1-t*2.1);}
float bump(float x,float c,float w){float d=(x-c)/w;return exp(-d*d);}
float peaks(float x,float c,float s){float t=uTime*1.6;return bump(x,c,.034)*(.82+.18*sin(t+s))+.52*bump(x,c-.05,.02)*(.8+.2*sin(t*1.7+s))+.62*bump(x,c+.047,.022)*(.8+.2*sin(t*1.3+2.+s));}
float height(vec2 q){
  vec2 m=toMap(q); float in_=inside(m);
  float n=noise(q)*.006*(1.-.92*in_*on(m)*uStage.x*smoothstep(m.y*.75,m.y*.75+.35,uRise*1.12));
  float swell=.02*bump(q.x,uSweep,.05)*(1.-uRise);
  float head=in_>0.?depth(m):0.;
  float wake=smoothstep(m.y*.75,m.y*.75+.35,uRise*1.12);
  float s0=(head-.3*on(m)*in_)*uPlace.z*.1*wake;
  float row1=exp(-pow((q.y-.46+uPeak.y)/.05,2.));
  float s1=peaks(q.x,.68,0.)*row1*.34*uPeak.x;
  float rl=exp(-pow((q.y-.44+uPeak.y)/.045,2.));
  float ease=.5+.5*cos(clamp(mod(uTime,7.)/2.4,0.,1.)*3.14159);
  float s2=(peaks(q.x,.57,0.)+peaks(q.x,.8,1.)*mix(.1,1.,ease))*rl*.27*uPeak.x;
  float beat=uStage.w*step(abs(q.y-(floor(.27*uRows)+.5)/uRows),.3/uRows); // calm: one line, and a pulse that passes
  n=mix(n,.03*bump(q.x,mod(uTime*.16,1.3)-.15,.012)-.012*bump(q.x,mod(uTime*.16,1.3)-.125,.012),beat);
  return n*(1.+.6*uStage.y)*mix(1.,.5,uStage.w)+swell+s0*uStage.x+s1*uStage.y+s2*uStage.z;
}
void main(){
  vec2 q=a.xy; float e=1./uCols;
  float h=height(q),hl=height(q-vec2(e,0.)),hr=height(q+vec2(e,0.));
  vec2 px=uView; vec2 p=vec2(q.x*px.x,(q.y+h)*px.y);
  vec2 dir=normalize(vec2(2.*e*px.x,(hr-hl)*px.y));
  vec2 m=toMap(q); float in_=inside(m); float mask=in_*on(m)*uStage.x*smoothstep(m.y*.75,m.y*.75+.35,uRise*1.12);
  float dark=in_>0.?texture(uMap,m).g:0.; dark=mix(dark,pow(1.-dark,2.2)*.86,uFlip); // light lines on a dark ground draw the light
  float one=exp(-pow((q.y-.46+uPeak.y)/.022,2.))*uStage.y*smoothstep(.2,.02,abs(q.x-.68));
  float two=exp(-pow((q.y-.44+uPeak.y)/.02,2.))*uStage.z*smoothstep(.13,.03,abs(q.x-.8));
  vOther=exp(-pow((q.y-.44+uPeak.y)/.02,2.))*uStage.z*smoothstep(.13,.03,abs(q.x-.57));
  float calm=uStage.w*step(abs(q.y-(floor(.27*uRows)+.5)/uRows),.3/uRows);
  float gap=px.y/uDpr/uRows; // between two lines
  vInk=max(max(mask,one),max(two,calm));
  float w=mix(.55,gap*mix(.1,.86,pow(dark,1.25)),mask); w=max(w,max(max(one,max(two,vOther*.8))*1.7,calm*2.6));
  if(a.w<.5){ p.y-=a.z>0.?0.:(max(h,0.)+1.6/uRows)*px.y; } else { p+=vec2(-dir.y,dir.x)*a.z*(w*uDpr*.5+.6); }
  vCover=1.-a.w; vAt=q;
  // where a line leaves the figure it is cut, not drawn down to the ground
  float ea=in_*on(toMap(q-vec2(e,0.))),eb=in_*on(toMap(q+vec2(e,0.))); float up=uStage.x*smoothstep(m.y*.75,m.y*.75+.35,uRise*1.12); vCut=1.-smoothstep(.15,.6,abs(ea-eb))*up;
  vCut*=1.-smoothstep(.07,.16,abs(in_*depth(toMap(q-vec2(e,0.)))-in_*depth(toMap(q+vec2(e,0.)))))*up;
  gl_Position=vec4(p/px*2.-1.,0.,1.);
}`;

const INK = `#version 300 es
precision highp float;
in float vInk,vCover,vCut,vOther; in vec2 vAt; uniform vec3 uPaper,uFaint,uPen,uInk; uniform float uFade; out vec4 o;
void main(){
  if(vCover>.5){o=vec4(uPaper,1.);return;}
  float side=smoothstep(0.,.07,vAt.x)*smoothstep(1.,.93,vAt.x)*smoothstep(1.,.9,vAt.y)*smoothstep(0.,.05,vAt.y);
  float quiet=mix(uFade,1.,smoothstep(.34,.62,vAt.x)); // calmer behind the words
  o=vec4(mix(mix(uFaint,uInk,vOther*.7),uPen,smoothstep(.1,.7,vInk)),mix(.8*quiet,1.,max(vInk,vOther))*side*vCut);
}`;

export type Field = {
  /** The baked head has arrived: it rises out of the lines. */
  head: (mesh: ArrayBuffer) => void;
  stop: () => void;
  turn: (x: number, y: number) => void;
  /** 0 the head, 1 one signal, 2 a change next to an unchanged copy, 3 calm; between them the field changes over. */
  stage: (s: number) => void;
  /** One frame, as it looks after ``ms``. */
  still: (ms: number, s?: number) => void;
};

const REST = 0.72; // three quarters to the left, towards the words

/** Start drawing on ``canvas``; null when this browser cannot do it well. ``moving`` false draws single frames on request only;
 * ``portrait`` shows the head alone, looking at you; ``night`` draws it in light lines on the pen's blue. */
export function houndField(canvas: HTMLCanvasElement, moving = true, look: 'day' | 'portrait' | 'night' = 'day'): Field | null {
  const gl = canvas.getContext('webgl2', { antialias: true, alpha: false, failIfMajorPerformanceCaveat: true, preserveDrawingBuffer: !moving });
  if (!gl) return null;
  const portrait = look === 'portrait', night = look === 'night', ground = night ? PEN : PAPER;
  gl.clearColor(...ground, 1); gl.clear(gl.COLOR_BUFFER_BIT); // paper, not black, until the first picture
  const small = !portrait && canvas.clientWidth < 700;
  const COLS = small ? 240 : portrait ? 300 : 460, ROWS = small ? 164 : portrait ? 118 : 150, FACE = portrait ? 0.1 : REST;
  const MAP: [number, number] = small ? [400, 400] : [480, 480];
  const heads = program(gl, HEAD, LIGHT), lines = program(gl, LINES, INK);
  const known = new Map<string, WebGLUniformLocation | null>();
  const at = (p: WebGLProgram, n: string) => {
    const key = (p === heads ? 'h' : 'l') + n;
    if (!known.has(key)) known.set(key, gl.getUniformLocation(p, n));
    return known.get(key)!;
  };

  const rows = rowsMesh(gl, COLS, ROWS);

  const map = gl.createTexture(); gl.bindTexture(gl.TEXTURE_2D, map);
  gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, MAP[0], MAP[1], 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
  for (const [k, x] of [[gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_MAG_FILTER, gl.LINEAR], [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE]]) gl.texParameteri(gl.TEXTURE_2D, k, x);
  const target = gl.createFramebuffer(); gl.bindFramebuffer(gl.FRAMEBUFFER, target);
  gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, map, 0);
  const deep = gl.createRenderbuffer(); gl.bindRenderbuffer(gl.RENDERBUFFER, deep); gl.renderbufferStorage(gl.RENDERBUFFER, gl.DEPTH_COMPONENT16, MAP[0], MAP[1]);
  gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.RENDERBUFFER, deep);

  let hound: WebGLVertexArrayObject | null = null, faces = 0, arrived = 0;
  let wantX = 0, wantY = 0, x = 0, y = 0, want = 0, now = 0, frame = 0, began = 0, last = 0, stopped = false, seen = true, able = false;
  let sharp = Math.min(2, window.devicePixelRatio || 1), late = 0, counted = 0;

  function draw(ms: number) {
    const g = gl!, w = Math.round(canvas.clientWidth * sharp), h = Math.round(canvas.clientHeight * sharp);
    if (!w || !h) return;
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    const t = ms / 1000, rise = hound ? smooth(((ms - arrived) / 1000 - 0.7) / 2.6) : 0;
    const sink = smooth(now / 0.6), up = rise * (1 - sink); // it goes back into the lines, nose first, before the signal comes
    const idleX = Math.sin(t * 0.37) * 0.16 + Math.sin(t * 0.83) * 0.05, idleY = Math.sin(t * 0.51) * 0.045;
    if (hound && now < 0.98) {
      g.bindFramebuffer(g.FRAMEBUFFER, target); g.viewport(0, 0, MAP[0], MAP[1]);
      g.disable(g.BLEND); g.enable(g.DEPTH_TEST); g.clearColor(0, 0, 0, 0); g.clear(g.COLOR_BUFFER_BIT | g.DEPTH_BUFFER_BIT);
      g.useProgram(heads); g.bindVertexArray(hound);
      g.uniform2f(at(heads, 'uTurn'), FACE + x + idleX + (1 - rise) * 0.25, y + idleY + 0.05 + sink * 0.5); g.uniform2f(at(heads, 'uSpan'), 2.3, 2.3);
      g.uniform1f(at(heads, 'uTime'), t); g.uniform1f(at(heads, 'uSniff'), Math.max(0, Math.sin(t * 0.55) - 0.55) * Math.sin(t * 17));
      g.drawElements(g.TRIANGLES, faces, g.UNSIGNED_SHORT, 0);
      g.disable(g.DEPTH_TEST);
    }
    g.bindFramebuffer(g.FRAMEBUFFER, null); g.viewport(0, 0, w, h);
    g.clearColor(...ground, 1); g.clear(g.COLOR_BUFFER_BIT);
    g.enable(g.BLEND); g.blendFuncSeparate(g.SRC_ALPHA, g.ONE_MINUS_SRC_ALPHA, g.ONE, g.ONE);
    g.useProgram(lines); g.bindVertexArray(rows.vao);
    const near = (k: number) => smooth(1 - Math.abs(now - k)), one = (n: string, a: number) => g.uniform1f(at(lines, n), a);
    g.uniform2f(at(lines, 'uView'), w, h); g.uniform2f(at(lines, 'uTexel'), 1 / MAP[0], 1 / MAP[1]);
    one('uTime', t); one('uRise', up); one('uFlip', night ? 1 : 0); one('uDpr', sharp); one('uAspect', w / h); one('uCols', COLS); one('uRows', ROWS);
    one('uSweep', (t / 1.5) * 1.3 - 0.15); one('uFade', small || portrait ? 1 : 0.45);
    g.uniform4f(at(lines, 'uStage'), now < 0.98 ? 1 : 0, now < 1 ? smooth((now - 0.45) / 0.55) : near(1), near(2), near(3));
    g.uniform2f(at(lines, 'uPeak'), small ? 0.6 : 1, small ? 0.1 : 0);
    const size = small ? 0.55 : portrait ? 1.16 : Math.min(1.02, (w / h) * 0.6); // the face never reaches the words
    g.uniform3f(at(lines, 'uPlace'), small ? 0.56 : portrait ? 0.5 : 1.01 - (size / (w / h)) * 0.47, small ? 0.3 : portrait ? 0.39 : 0.4, size);
    g.uniform3f(at(lines, 'uPaper'), ...ground); g.uniform3f(at(lines, 'uFaint'), ...(night ? DUSK : FAINT)); g.uniform3f(at(lines, 'uPen'), ...(night ? CHALK : PEN)); g.uniform3f(at(lines, 'uInk'), ...INKY);
    g.drawElements(g.TRIANGLES, rows.count, g.UNSIGNED_INT, 0);
  }

  function loop(ms: number) {
    if (stopped) return;
    frame = requestAnimationFrame(loop);
    if (!seen || document.hidden) { last = 0; return; }
    if (!able) { try { able = ready(gl!, [heads, lines]); } catch { giveUp(canvas); } return; }
    began ||= ms;
    const step = last ? ms - last : 16;
    last = ms;
    if (step < 250 && ++counted > 20) { // a machine that cannot keep up gets a less sharp figure, not a jerky one
      late += step > SLOW ? 1 : 0;
      if (counted >= 80) { if (late > 25 && sharp > 0.75) sharp = Math.max(0.75, sharp * 0.72); counted = late = 0; }
    }
    if (hound && arrived < 0) arrived = ms - began;
    const k = Math.min(1, step / 16);
    x += (wantX - x) * 0.06 * k; y += (wantY - y) * 0.06 * k; now += (want - now) * 0.08 * k;
    draw(ms - began);
  }
  const watch = 'IntersectionObserver' in window ? new IntersectionObserver(([e]) => { seen = e.isIntersecting; }) : null;
  watch?.observe(canvas);
  if (moving) frame = requestAnimationFrame(loop);
  return {
    head: (mesh) => {
      if (stopped) return;
      const [points, count] = new Uint32Array(mesh, 0, 2), split = 8 + points * 10;
      hound = gl.createVertexArray(); gl.bindVertexArray(hound);
      gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer()); gl.bufferData(gl.ARRAY_BUFFER, new Uint8Array(mesh, 8, points * 10), gl.STATIC_DRAW);
      gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, gl.createBuffer()); gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint8Array(mesh, split, count * 2), gl.STATIC_DRAW);
      for (const [i, size, type, from] of [[0, 3, gl.SHORT, 0], [1, 2, gl.BYTE, 6], [2, 2, gl.UNSIGNED_BYTE, 8]]) { gl.enableVertexAttribArray(i); gl.vertexAttribPointer(i, size, type, true, 10, from); }
      faces = count; arrived = moving ? -1 : 0; // it rises when it is first seen
    },
    stop: () => { stopped = true; cancelAnimationFrame(frame); watch?.disconnect(); },
    turn: (a, b) => { wantX = a; wantY = b; },
    stage: (s) => { want = s; },
    still: function again(ms, s = 0) {
      if (stopped) return;
      want = now = s; x = wantX; y = wantY;
      try { able ||= ready(gl, [heads, lines]); } catch { giveUp(canvas); return; }
      if (able) draw(ms); else setTimeout(() => { if (want === s) again(ms, s); }, 40);
    },
  };
}
