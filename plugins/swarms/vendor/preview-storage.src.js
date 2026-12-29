// Rebuild: npm i fake-indexeddb@6.2.9 && npx esbuild preview-storage.src.js --bundle --minify --format=iife --target=es2022
import * as idb from 'fake-indexeddb';
// A sandboxed page has no storage of its own. Give the app one that lasts as long as the page.
const set = (name, value) => { try { Object.defineProperty(globalThis, name, { value, configurable: true, writable: true }); } catch { /* keep the browser's */ } };
for (const [name, value] of Object.entries(idb)) if (/^IDB/.test(name)) set(name, value);
set('indexedDB', idb.indexedDB);
class Storage {
  #m = new Map();
  get length() { return this.#m.size; }
  key(i) { return [...this.#m.keys()][i] ?? null; }
  getItem(k) { return this.#m.get(String(k)) ?? null; }
  setItem(k, v) { this.#m.set(String(k), String(v)); }
  removeItem(k) { this.#m.delete(String(k)); }
  clear() { this.#m.clear(); }
}
const store = () => new Proxy(new Storage(), {
  get: (t, k) => { const v = Reflect.get(t, k, t); return typeof v === 'function' ? v.bind(t) : v === undefined && typeof k === 'string' ? t.getItem(k) ?? undefined : v; },
  set: (t, k, v) => { t.setItem(k, v); return true; },
  deleteProperty: (t, k) => { t.removeItem(k); return true; },
  has: (t, k) => k in Storage.prototype || t.getItem(k) !== null,
  ownKeys: t => Array.from({ length: t.length }, (_, i) => t.key(i)),
  getOwnPropertyDescriptor: (t, k) => t.getItem(k) === null ? undefined : { value: t.getItem(k), enumerable: true, configurable: true, writable: true },
});
set('localStorage', store()); set('sessionStorage', store());
const registration = { scope: './', active: null, waiting: null, installing: null, update: async () => {}, unregister: async () => true, addEventListener() {}, removeEventListener() {} };
set('caches', { open: async () => ({ match: async () => undefined, put: async () => {}, add: async () => {}, addAll: async () => {}, delete: async () => false, keys: async () => [] }), match: async () => undefined, has: async () => false, delete: async () => false, keys: async () => [] });
try { Object.defineProperty(navigator, 'serviceWorker', { configurable: true, value: { controller: null, ready: new Promise(() => {}), register: async () => registration, getRegistration: async () => undefined, getRegistrations: async () => [], addEventListener() {}, removeEventListener() {} } }); } catch { /* offline support is optional */ }
