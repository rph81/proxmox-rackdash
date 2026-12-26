/* What every page needs: the state, reading, changing and a few texts. */

import { confirmDialog, dialog, encryptedAddress, h, button, isNumber, server, ServerError, setLook, toast } from './neu.js';

export const kiosk = new URLSearchParams(location.search).get('kiosk') === '1';

export const state = {
  snapshot: null,          // the last answer of /api/state
  config: null,            // the settings, as this page shows them
  rrd: null,               // the server's history of the last hour
  live: null,              // the last minutes in detail
  page: 'overview',
  sub: null,               // what is open on the page: a fan, a machine ...
  lastTouch: Date.now(),
  rotateAt: Date.now(),
  saving: 0, savedAt: 0,   // an answer from before a change says nothing about it
  lost: null,              // why this page cannot reach its own program
};

/** Set by app.js. The pages call these, so that they need not know it. */
export const app = { go() {}, render() {}, poll() {}, patchUi };

// ---------------------------------------------------------------- changing

// The launcher of the touchscreen hands over the screen's own key after the
// `#`. It stays in the memory of this page only.
let screenKey = '';
if (kiosk) {
  const match = /^#k=([\w-]+)$/.exec(location.hash);
  if (match) screenKey = match[1];
}
if (location.hash.startsWith('#k=')) history.replaceState(null, '', location.pathname + location.search);

/** A window larger than the panel shows everything larger, not only with more room. */
export const enlarged = () => (innerWidth > 1000 ? Math.min(3, Math.max(1, Math.min(innerWidth / 1280, innerHeight / 400))) : 1);
export const enlarge = () => document.documentElement.style.setProperty('zoom', enlarged());

/** The status of the answer: 200 when the screen is unlocked, 0 without an answer. */
async function useScreenKey() {
  if (!screenKey) return 401;
  const answer = await fetch('/api/unlock', { method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key: screenKey, remember: true }) }).catch(() => null);
  return answer ? answer.status : 0;
}

async function unlockScreen() {
  if (!screenKey) {                                         // like any other browser
    if ((state.snapshot?.access || {}).key_exists === false) return false;
    return undefined;
  }
  const status = await useScreenKey();
  if (status === 200) return true;
  if (status === 0 || status >= 500) return false;          // not reachable now; the next change tries again
  await message('This screen is locked', 'Restart the screen to unlock it again:', 'sudo systemctl restart rackdash-kiosk');
  return false;
}

export const link = server({
  keyText: 'Changes need the RackDash key. It is made on the RackDash device with “sudo rackdash key --new”.',
  onaccess: (open) => { if (state.snapshot?.access) state.snapshot.access.locked = !open; },
  elsewhere: () => encryptedAddress(state.snapshot?.access),
  own: unlockScreen,
  ownKey: () => Boolean(screenKey),
});
/** The screen unlocks itself as soon as its program answers. A refusal is final. */
export async function firstUnlock() {
  if (kiosk && screenKey && ![200, 400, 401, 403].includes(await useScreenKey())) setTimeout(firstUnlock, 5000);
}

export const message = (title, text, command) => dialog((close) => [
  h('div', { class: 'hd big' }, title), h('p', null, text), command ? h('code', { class: 'cmd' }, command) : null,
  h('div', { class: 'chs end' }, button('Close', () => close(), { class: 'go' }))], title);

let saving = Promise.resolve();
/** Save settings one after the other, each based on the result of the one before. */
export function save(patch) {
  const result = saving.then(() => saveNow(patch));
  saving = result.catch(() => {});
  return result;
}

async function saveNow(patch) {
  state.saving++;
  const send = (revision) => link.change('PUT', '/api/config', { revision, ...patch });
  try {
    try {
      state.config = await send(state.config.revision);
    } catch (error) {
      if (error.status !== 409) throw error;
      const present = error.body.config;
      if (await confirmDialog('The settings were changed elsewhere',
        'Another device has saved settings in the meantime. They stay; only what you just changed would be replaced.',
        'Save mine', 'Discard mine')) state.config = await send(present.revision);
      else state.config = present;
    }
    applyLook(); app.render();
    return state.config;
  } catch (error) {
    // Back to what is really stored. The number of the settings has not
    // changed, so the regular reading would not notice the difference.
    const stored = await link.get('/api/config').catch(() => null);
    if (stored) { state.config = stored; applyLook(); }
    if (error.status === 403) noKey(error.message);
    else toast(`Not saved. ${error.message.replace(/^Not saved: /, '')}`, true);
    app.render(); app.poll();
    throw error;
  } finally { state.saving--; state.savedAt = Date.now(); }
}

function noKey(text) {
  if (document.querySelector('dialog')) return undefined;
  const at = text.lastIndexOf(': ');
  return message('This change needs a key', at > 0 ? `${text.slice(0, at)}:` : text, at > 0 ? text.slice(at + 2) : '');
}

/** Change how the page looks or behaves: at once here, and stored. */
export function patchUi(changes) {
  Object.assign(state.config.ui, changes);
  applyLook(); app.render();
  save({ ui: changes }).catch(() => {});
}

export function applyLook() {
  const ui = state.config.ui;
  setLook({ surface: ui.surface, accent: ui.accent, dials: ui.dial_color === 'accent' ? 'accent' : 'value',
    usage: ui.usage_stops, temp: ui.temp_stops });
  document.documentElement.style.setProperty('--hs', Math.min(160, ui.header_scale) / 130);
}

export { ServerError };

// ------------------------------------------------------------------- texts

const UNITS = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
export function bytes(value, digits) {
  if (!isNumber(value)) return '–';
  let n = Math.abs(value), i = 0;
  while (n >= 1000 && i < UNITS.length - 1) { n /= 1024; i++; }     // 1000: never "1012 MB"
  return `${n.toFixed(digits ?? (i < 2 || n >= 100 || Math.abs(n - Math.round(n)) < 0.05 ? 0 : 1))} ${UNITS[i]}`;
}
export const rate = (value) => (isNumber(value) ? `${bytes(value)}/s` : '–');
/** "38 of 128 GB": the unit once when it is the same. */
export function share(used, total) {
  if (!total) return '–';
  const a = bytes(used), b = bytes(total);
  return a.split(' ')[1] === b.split(' ')[1] ? `${a.split(' ')[0]} of ${b}` : `${a} of ${b}`;
}
export const percent = (value, digits = 0) => (isNumber(value) ? `${value.toFixed(value > 0 && value < 10 ? Math.max(1, digits) : digits)} %` : '–');
export function lasting(seconds) {
  if (!isNumber(seconds) || seconds <= 0) return '–';
  const minutes = Math.floor(seconds / 60), hours = Math.floor(minutes / 60), days = Math.floor(hours / 24);
  if (days) return `${days} d ${hours % 24} h`;
  return hours ? `${hours} h ${minutes % 60} min` : `${minutes} min`;
}
export const linkSpeed = (mbit) => (!isNumber(mbit) ? '–' : mbit >= 1000 ? `${+(mbit / 1000).toFixed(1)} Gbit` : `${mbit} Mbit`);
export const loadText = (load) => (load?.length ? load.map((v) => v.toFixed(2)).join(' · ') : '–');

/** "4 min old" when a source has stopped answering, otherwise nothing. */
export function old(name) {
  const source = state.snapshot?.sources?.[name];
  if (!source?.enabled || source.ok) return '';
  if (source.age === null) return source.error ? 'no answer' : '';
  const a = source.age;
  return `${a < 90 ? `${Math.round(a)} s` : a < 5400 ? `${Math.round(a / 60)} min` : `${Math.round(a / 3600)} h`} old`;
}

// ------------------------------------------------------------------ series

export const pairs = (times, values) => (Array.isArray(times) && Array.isArray(values) ? times.map((t, i) => [t, values[i] ?? null]) : []);
export function withNow(points, value) { return isNumber(value) && points.length ? [...points, [Date.now() / 1000, value]] : points; }
export function figures(points, since = 0) {
  let sum = 0, count = 0, high = null, at = null;
  for (const [t, v] of points) {
    if (!isNumber(v) || t < since) continue;
    sum += v; count++;
    if (high === null || v > high) { high = v; at = t; }
  }
  return { average: count ? sum / count : null, high, at };
}
export function latest(points) {
  for (let i = points.length - 1; i >= 0; i--) if (isNumber(points[i][1])) return points[i][1];
  return null;
}
/** A rate over time, added up: how much was moved. */
export function amount(points, since) {
  let total = 0, seen = false;
  points.forEach(([t, v], i) => {
    if (!isNumber(v) || t < since) return;
    const width = points[i + 1] ? points[i + 1][0] - t : points[i - 1] ? t - points[i - 1][0] : 60;
    total += v * width; seen = true;
  });
  return seen ? total : null;
}

/** Set text only when it differs, so that nothing on the screen flickers. */
export function put(node, text) { if (node.textContent !== text) node.textContent = text; }
