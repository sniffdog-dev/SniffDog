import file from '../assets/hound.bin?url';

let mesh: Promise<ArrayBuffer> | null = null;
/** The baked head, fetched once however many figures show it. */
export function sculpture(): Promise<ArrayBuffer> {
  mesh ??= fetch(file).then((r) => (r.ok ? r.arrayBuffer() : Promise.reject(new Error('no figure'))));
  return mesh;
}
