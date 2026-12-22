/** What the figures made of metric lines share: compiling, and the rows of lines themselves. WebGL2, no library. */

/** Starts compiling. The browser does it beside the page where it can, so nothing freezes; ``ready`` says when it may be used. */
export function program(gl: WebGL2RenderingContext, vs: string, fs: string): WebGLProgram {
  const p = gl.createProgram()!;
  for (const [kind, src] of [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, fs]] as const) {
    const s = gl.createShader(kind)!;
    gl.shaderSource(s, src); gl.compileShader(s); gl.attachShader(p, s);
  }
  gl.linkProgram(p);
  return p;
}

/** Whether all of ``programs`` can be used now; throws when one never will. */
export function ready(gl: WebGL2RenderingContext, programs: WebGLProgram[]): boolean {
  const beside = gl.getExtension('KHR_parallel_shader_compile');
  if (beside && !programs.every((p) => gl.getProgramParameter(p, beside.COMPLETION_STATUS_KHR))) return false;
  for (const p of programs) if (!gl.getProgramParameter(p, gl.LINK_STATUS) && !gl.isContextLost()) {
    throw new Error([gl.getProgramInfoLog(p), ...(gl.getAttachedShaders(p) ?? []).map((s) => gl.getShaderInfoLog(s))].filter(Boolean).join(' '));
  }
  return true;
}

/** Tells whoever placed the figure that it cannot be drawn, the same way a lost graphics context does. */
export const giveUp = (canvas: HTMLCanvasElement) => { canvas.dispatchEvent(new Event('webglcontextlost')); };

const rgb = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255) as [number, number, number];
export const smooth = (t: number) => { const c = Math.min(1, Math.max(0, t)); return c * c * (3 - 2 * c); };
export const SLOW = 22; // ms from frame to frame: above it, a figure is drawn with less detail
export const PAPER = rgb('#eef2ec'), SHEET = rgb('#f8faf6'), FAINT = rgb('#b4c0b0'), PEN = rgb('#1d45c4'), INKY = rgb('#17211b'), HARM = rgb('#c2381f');
export const DUSK = rgb('#4d6fdd'), CHALK = rgb('#ffffff'); // the same figure, drawn in light on the pen's blue

/** Every row: first the paper that covers what is behind it, then the line on top; drawn in this order, back to front. */
export function rowsMesh(gl: WebGL2RenderingContext, cols: number, rows: number): { vao: WebGLVertexArrayObject; count: number } {
  const v = new Float32Array(rows * cols * 4 * 4), idx = new Uint32Array(rows * (cols - 1) * 12);
  let vi = 0, ii = 0;
  for (let r = 0; r < rows; r++) for (const kind of [0, 1]) {
    const first = vi / 4;
    for (let c = 0; c < cols; c++) for (const side of [-1, 1]) { v[vi++] = c / (cols - 1); v[vi++] = 1 - (r + 0.5) / rows; v[vi++] = side; v[vi++] = kind; }
    for (let c = 0; c < cols - 1; c++) { const b = first + c * 2; idx.set([b, b + 1, b + 2, b + 2, b + 1, b + 3], ii); ii += 6; }
  }
  const vao = gl.createVertexArray()!; gl.bindVertexArray(vao);
  gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer()); gl.bufferData(gl.ARRAY_BUFFER, v, gl.STATIC_DRAW);
  gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, gl.createBuffer()); gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, idx, gl.STATIC_DRAW);
  gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 4, gl.FLOAT, false, 0, 0);
  return { vao, count: idx.length };
}
