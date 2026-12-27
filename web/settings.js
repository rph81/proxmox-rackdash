/* The settings: five tabs, none of which has to be scrolled on the panel. */

import { accentPicker, ago, button, clock, day, dial, dialog, facts, h, icon, segment, stepper, stopRow, toast, toggle, TEMP_STOPS, USAGE_STOPS } from './neu.js';
import { app, kiosk, linkSpeed, patchUi, put, save, state } from './core.js';
import { startRefresh } from './care.js';
import { PLACES, sensorName, startDials, SYSTEM_DIALS } from './pages.js';

const TABS = [['theme', 'Theme'], ['screen', 'Screen'], ['care', 'Screen care'], ['connections', 'Connections'], ['about', 'About']];
const ui = () => state.config.ui;
const line = (title, control) => h('div', { class: 'hd n' }, title, control.node || control);
const head = (title, note) => h('div', { class: 'hd' }, title, note ? h('small', null, note) : null);
const panel = (...children) => h('div', { class: 'pn', 'data-scroll': true }, children);
const time = (seconds) => (!seconds ? 'Never' : seconds < 60 ? `${seconds} s` : seconds < 3600 ? `${+(seconds / 60).toFixed(1)} min` : `${+(seconds / 3600).toFixed(1)} h`);
/** The offered steps, with the present value among them if it is another one. */
const withOwn = (steps, value) => (steps.includes(value) ? steps : [...steps, value].sort((a, b) => a - b));

function theme() {
  const previews = [10, 35, 55, 66, 80, 95].map((v) => { const d = dial({ size: 62 }); d.update({ value: v }); return { v, d }; });
  const redraw = () => previews.forEach(({ v, d }) => d.update({ value: v, colour: undefined }));
  const change = (changes) => { patch(changes); redraw(); };
  const steps = h('div', { class: 'acp' });
  const drawSteps = () => steps.replaceChildren(
    stopRow('Usage', ' %', ui().usage_stops, (next) => { change({ usage_stops: next }); drawSteps(); drawUsual(); }),
    stopRow('Temperature', '°', ui().temp_stops, (next) => { change({ temp_stops: next }); drawSteps(); drawUsual(); }));
  // Offered only when there is something to undo.
  const usual = button('Standard colours', () => {
    change({ usage_stops: USAGE_STOPS.map((x) => x.slice()), temp_stops: TEMP_STOPS.map((x) => x.slice()) }); drawSteps(); drawUsual();
  });
  const drawUsual = () => { usual.hidden = JSON.stringify([ui().usage_stops, ui().temp_stops]) === JSON.stringify([USAGE_STOPS, TEMP_STOPS]); };
  drawSteps(); drawUsual();
  const picker = accentPicker({ accent: ui().accent, favourites: ui().favorites, onpick: (accent) => change({ accent }), onsave: (favorites) => patch({ favorites }) });
  return [panel(
    h('div', { class: 'hd' }, 'Surface', segment([['light', 'White'], ['dark', 'Black'], ['auto', 'Automatic']], ui().surface, (surface) => change({ surface }), 'Surface').node), picker.node),
  panel(h('div', { class: 'hd' }, 'Dials and bars', usual, segment([['threshold', 'By value'], ['accent', 'Accent colour']], ui().dial_color, (v) => change({ dial_color: v }), 'Colour of dials and bars').node),
    h('div', { class: 'pv' }, previews.map((p) => p.d.node)), steps)];
}

function screen() {
  const places = h('div', { class: 'chs pick', 'data-scroll': true }), count = h('small');
  const drawPlaces = () => {
    const chosen = startDials(), all = [...SYSTEM_DIALS, ...(state.snapshot.temps?.sensors || []).map((s) => [s.id, sensorName(s.label, 20)])];
    put(count, `${chosen.length} of ${PLACES} places`);
    places.replaceChildren(button([ui().overview_dials === null ? icon('ok', 16) : '', 'Automatic'], () => { patch({ overview_dials: null }); drawPlaces(); }, { class: ui().overview_dials === null ? 'cur' : '' }),
      ...all.map(([id, name]) => {
        const on = chosen.includes(id);
        return button([on ? icon('ok', 16) : '', name], () => {
          if (!on && chosen.length >= PLACES) { toast(`All ${PLACES} places are taken. Remove one first.`); return; }
          patch({ overview_dials: on ? chosen.filter((x) => x !== id) : [...chosen, id] }); drawPlaces();
        }, { class: on ? 'cur' : '', 'aria-pressed': on });
      }));
  };
  drawPlaces();
  const pages = [['overview', 'Overview'], ['performance', 'Usage'], ['temps', 'Temps'], ['vms', 'VMs'], ['proxmox', 'Node'], ...(state.config.homeassistant.url ? [['homeassistant', 'Home']] : [])];
  return [panel(h('div', { class: 'hd' }, 'Dials of the start page', count), places,
    h('div', { class: 'hd fp' }, 'First page', segment(pages, ui().start_page, (v) => patch({ start_page: v }), 'First page').node)),
  panel(
    stepper('Dim the screen after', { value: ui().dim_after, steps: withOwn([0, 60, 120, 300, 600, 900, 1800, 3600], ui().dim_after), text: time }, (v) => patch({ dim_after: v })).node,
    stepper('Change the page by itself after', { value: ui().rotate_seconds, steps: withOwn([0, 10, 15, 30, 60, 120, 300], ui().rotate_seconds), text: time }, (v) => patch({ rotate_seconds: v })).node,
    stepper('Size of the top line', { value: ui().header_scale, low: 100, high: 160, step: 10, text: (v) => `${v} %` }, (v) => patch({ header_scale: v })).node,
    toggle('24-hour clock', '', ui().clock_24h, (v) => patch({ clock_24h: v })).node,
    toggle('Show the values of this device', '', ui().show_pi, (v) => patch({ show_pi: v })).node)];
}

const HOURS = Array.from({ length: 48 }, (_, i) => `${String(Math.floor(i / 2)).padStart(2, '0')}:${i % 2 ? '30' : '00'}`);
/** Half hours, beginning at noon or midnight, so that the usual times lie next to each other. */
function hours(value, from) {
  const all = HOURS.includes(value) || !value ? HOURS : [...HOURS, value].sort();
  const at = all.indexOf(from);
  return [...all.slice(at), ...all.slice(0, at)];
}

function care() {
  const on = Boolean(ui().sleep_from && ui().sleep_to), dark = h('div', { class: 'acp' });
  let length = 30;
  const drawDark = (yes) => dark.replaceChildren(...(yes ? [
    stepper('From', { value: ui().sleep_from, steps: hours(ui().sleep_from, '12:00') }, (v) => patch({ sleep_from: v })).node,
    stepper('Until', { value: ui().sleep_to, steps: hours(ui().sleep_to, '00:00') }, (v) => patch({ sleep_to: v })).node] : []));
  drawDark(on);
  return [panel(
    stepper('Screensaver after', { value: ui().saver_after, steps: withOwn([0, 60, 120, 300, 600, 900, 1800, 3600], ui().saver_after), text: time }, (v) => patch({ saver_after: v })).node,
    line('It shows', segment([['status', 'Clock and status'], ['black', 'Black']], ui().saver_style, (v) => patch({ saver_style: v }), 'The screensaver shows')),
    toggle('A fault wakes the screen', 'In the dark hours it shows only a dim red line', ui().wake_on_fault, (v) => patch({ wake_on_fault: v })).node,
    toggle('Move the picture slightly', 'A few pixels every 2 minutes, against burnt-in shapes', ui().pixel_shift, (v) => patch({ pixel_shift: v })).node),
  panel(toggle('Dark hours', 'The screen is black. A tap shows the page for 2 minutes', on, (v) => {
    patch(v ? { sleep_from: '23:00', sleep_to: '07:00' } : { sleep_from: '', sleep_to: '' }); drawDark(v);
  }).node, dark,
  line('Refresh the screen', segment([[10, '10 min'], [30, '30 min'], [60, '1 h']], length, (v) => { length = v; }, 'Length of the refresh')),
  h('div', { class: 'hd n' }, h('small', { class: 'wrap' }, 'Slow full-screen colours fade shapes that are already visible. A tap ends it.'), h('span', { class: 'sp' }), button('Start now', () => startRefresh(length))))];
}

/** One address, optionally with a key. */
function addressDialog({ title, text, value, key, send }) {
  return dialog((close) => {
    const field = h('input', { class: 'fld', type: 'url', value, placeholder: 'http://', 'aria-label': 'Address', autofocus: true });
    const secret = key ? h('input', { class: 'fld', type: 'password', autocomplete: 'off', placeholder: key, 'aria-label': 'Key' }) : null;
    const problem = h('small', { class: 'cb', role: 'alert' }), go = h('button', { class: 'bt go', type: 'submit' }, 'Save');
    return h('form', { onsubmit: async (event) => {
      event.preventDefault(); go.disabled = true;
      const address = field.value.trim();
      if (address && !/^https?:\/\/[^\s/]+/.test(address)) problem.textContent = 'The address begins with http:// or https://';
      else { try { await send(address, secret ? secret.value.trim() : ''); close(true); } catch (error) { problem.textContent = error.message; } }
      go.disabled = false;
    } }, h('div', { class: 'hd big' }, title), h('p', null, text), field, secret, problem,
    h('div', { class: 'chs' }, button('Cancel', () => close(false)), go));
  }, title);
}

function connections() {
  const list = h('div', { class: 'acp' }), safe = h('div', { class: 'stl' }), fanNote = h('small'), cfg = state.config;
  const fan = h('span', { class: 'fld url' }), home = h('span', { class: 'fld url' }), auto = cfg.proxmox.link_auto ? 0 : cfg.proxmox.link_mbit;
  live = () => {
    const { sources, temps, proxmox } = state.snapshot;
    list.replaceChildren(...['node', 'guests', 'storage', 'tasks', 'disks', 'fan'].map((name) => {
      const s = sources[name];
      const text = !s.enabled ? 'not set up' : s.ok ? ago(s.age) : s.age === null ? (s.error ? 'no answer' : 'waiting') : `${ago(s.age)}, trying again`;
      return h('div', { class: 'kv', title: s.error || '' }, h('b', { class: 'sr' }, h('span', { class: `dot ${!s.enabled ? 'off' : s.ok ? '' : s.age === null && s.error ? 'bad' : 'am'}` }), s.label), h('small', { class: s.enabled && !s.ok ? 'ca' : '' }, text));
    }));
    safe.replaceChildren(icon(proxmox.ok ? 'lock' : 'warn'), proxmox.ok ? 'The identity of the Proxmox server is checked' : proxmox.error || 'Proxmox has not answered yet');
    safe.classList.toggle('good', Boolean(proxmox.ok));
    put(fanNote, !sources.fan.enabled ? 'not set up' : [temps.version ? `version ${temps.version}` : 'no answer yet', state.config.fanctl.token ? 'key stored' : 'no key'].join(', '));
    put(fan, state.config.fanctl.url || 'No address'); put(home, state.config.homeassistant.url || 'Not shown');
  };
  live();
  return [h('div', { class: 'pn sc', 'data-scroll': true }, head('Sources', 'each one is read on its own'), list, safe),
    panel(h('div', { class: 'hd' }, 'Fan control', fanNote), h('div', { class: 'chs' }, fan, button('Change', () => addressDialog({
      title: 'Fan control', value: cfg.fanctl.url, key: cfg.fanctl.token ? 'Key (leave empty to keep it)' : 'Key',
      text: 'The address of the fan program. A new address needs its key again, because a key is only ever sent to the server it was entered for.',
      send: (url, token) => save({ fanctl: { url, enabled: Boolean(url), ...(token ? { token } : {}) } }) }))),
    h('div', { class: 'hd' }, 'Home Assistant page', h('small', null, cfg.homeassistant.url ? 'shown' : 'hidden')), h('div', { class: 'chs' }, home, button('Change', () => addressDialog({
      title: 'Home Assistant page', value: cfg.homeassistant.url, text: 'The dashboard that is shown on the page “Home”. An empty address hides the page.',
      // Which page may be shown is part of the page's own rules, so it is loaded again.
      send: async (url) => { await save({ homeassistant: { url } }); location.reload(); } }))),
    stepper('Full scale of the network dial', { value: auto, steps: withOwn([0, 1000, 2500, 5000, 10000], auto), text: (v) => (v ? linkSpeed(v) : 'Automatic') },
      (v) => save({ proxmox: v ? { link_auto: false, link_mbit: v } : { link_auto: true } }).catch(() => {})).node)];
}

function about() {
  const facts1 = h('div', { class: 'acp' }), access = state.snapshot.access || {};
  live = () => {
    const s = state.snapshot, started = new Date(s.started * 1000);
    facts1.replaceChildren(...facts([['RackDash', s.version], ['Fan control', s.temps.version || '–'], ['Proxmox', s.proxmox.release ? `VE ${s.proxmox.release}` : '–'],
      ['Running since', `${day(started)}, ${clock(started, ui().clock_24h)}`], ['Screen', `${innerWidth} × ${innerHeight}`], ['This device', s.pi.model || '–'],
      ['Settings file', s.warning ? 'the last good copy is in use' : 'in order']]));
  };
  live();
  return [h('div', { class: 'pn top0', 'data-scroll': true }, head('This program'), facts1),
    h('div', { class: 'pn top0', 'data-scroll': true }, head('Changes from other devices'),
      h('span', null, `${kiosk ? 'This touchscreen may always change the settings.' : 'The touchscreen may always change the settings.'} A phone or computer needs the RackDash key${access.key_exists ? '.' : ', and none has been made yet.'}`),
      kiosk ? null : h('div', { class: 'chs' }, access.locked === false ? button([icon('lock'), 'Lock this device'], () => app.lock()) : button([icon('open'), 'Unlock this device'], () => app.unlock())),
      head('The version before', 'one command brings it back'), h('code', { class: 'cmd' }, 'sudo ./install.sh --rollback'))];
}

let live = null, known = '';
const stored = () => { const { revision, ...rest } = state.config; return JSON.stringify(rest); };
/** A change made on this page, which therefore need not be built again. */
function patch(changes) { patchUi(changes); known = stored(); }

const BUILD = { theme, screen, care, connections, about };
export function settings(sub) {
  let tab = BUILD[sub?.tab] ? sub.tab : 'theme';
  const node = h('div', { class: 'bd thm' }), tabs = segment(TABS, tab, (v) => { tab = v; draw(); }, 'Settings');
  function draw() { live = null; node.replaceChildren(tabs.node, ...BUILD[tab]()); known = stored(); }
  draw();
  return { node, remove() { live = null; }, update() {
    if (stored() !== known && !document.querySelector('main dialog')) draw();      // changed on another device
    else if (live) live();
  } };
}
