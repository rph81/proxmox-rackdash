/* The frame around the pages: navigation, top line, reading. */

import { button, clock, h, icon, isNumber, setLook, valueColour } from './neu.js';
import { app, applyLook, enlarge, firstUnlock, kiosk, lasting, link, old, percent, put, state } from './core.js';
import { fanDetail, heat, machine, machines, overview, server, showFaults, summary, usage, usageDetail } from './pages.js';
import { settings } from './settings.js';
import { bindCare, tick, touched } from './care.js';

const POLL_MS = 2000, RRD_MS = 30000;
const PAGES = [['overview', 'Overview', 'overview'], ['performance', 'Usage', 'usage'], ['temps', 'Temps', 'temps'], ['vms', 'VMs', 'vms'],
  ['proxmox', 'Node', 'node'], ['homeassistant', 'Home', 'home'], ['settings', 'Settings', 'settings']];
const BUILD = {
  overview, performance: (sub) => (sub ? usageDetail(sub.usage) : usage()), temps: (sub) => (sub ? fanDetail(sub.fan) : null) || heat(),
  vms: (sub) => (sub ? machine(sub) : machines()), proxmox: server, settings, homeassistant: () => ({ node: h('div', { hidden: true }), update() {} }),
};

// ------------------------------------------------------------------ frame

const rail = document.getElementById('rail'), main = document.getElementById('main');
const buttons = new Map(PAGES.map(([id, name, sign]) => [id, h('button', { type: 'button', onclick: () => { touched(); app.go(id); } }, icon(sign), name)]));
rail.append(...buttons.values());

const lamp = h('span', { class: 'dot off', role: 'img' }), name = h('span', { class: 'nm' }), release = h('small');
const pi = h('div', { class: 'pi', hidden: true }), up = h('small', { class: 'up' }), time = h('span', { class: 'cl' });
const faultText = h('span'), fault = button([icon('warn'), faultText], () => showFaults(), { class: 'flt', hidden: true });
document.getElementById('top').append(lamp, name, release, h('span', { class: 'sp' }), pi, fault, h('span', { class: 'sp' }), up, time);

const vitals = ['Temp', 'CPU', 'GPU'].map((title) => {
  const dot = h('i'), value = h('span'), word = h('small', null, title);
  return { title, dot, value, word, node: h('span', null, word, h('b', null, dot, value)) };
});
pi.append(h('small', { class: 'who' }, 'Pi'), ...vitals.map((v) => v.node));

function drawTop() {
  const snap = state.snapshot, s = summary();
  lamp.className = `dot ${{ bad: 'bad', am: 'am', wait: 'off' }[s.level] || ''}`; lamp.setAttribute('aria-label', s.title);
  put(name, snap?.proxmox.node || (state.config?.proxmox.host || 'Not set up').replace(/^https?:\/\/|:\d+$/g, ''));
  put(release, snap?.proxmox.release ? `VE ${snap.proxmox.release}` : '');
  put(up, old('node') || (isNumber(snap?.system?.uptime) ? `up ${lasting(snap.system.uptime)}` : ''));
  // On the start page the large field below says it.
  fault.hidden = !['bad', 'am'].includes(s.level) || state.page === 'overview';
  fault.className = `bt flt ${s.cls}`; put(faultText, s.title);
  const own = snap?.pi || {}, [heatNow, cpu, gpu] = vitals;
  pi.hidden = !state.config?.ui.show_pi || !(isNumber(own.temp) || isNumber(own.cpu) || isNumber(own.gpu)) || (!fault.hidden && innerWidth > 1000);
  const show = (v, value, text, kind) => {
    v.node.hidden = !isNumber(value); put(v.value, text);
    v.dot.style.setProperty('--c', kind ? valueColour(value, kind) : 'transparent');
    v.dot.hidden = !kind;
  };
  if (isNumber(own.temp)) show(heatNow, own.temp, `${own.temp.toFixed(1)}°`, 'temp'); else heatNow.node.hidden = true;
  if (isNumber(own.cpu)) show(cpu, own.cpu, percent(own.cpu), 'usage'); else cpu.node.hidden = true;
  // Without a load reading the only figure is the clock of the graphics unit.
  const load = (own.gpu_unit || '%') === '%';
  if (isNumber(own.gpu)) show(gpu, own.gpu, load ? percent(own.gpu) : `${Math.round(own.gpu)} ${own.gpu_unit}`, load ? 'usage' : null); else gpu.node.hidden = true;
}
const drawClock = () => put(time, clock(new Date(), state.config ? state.config.ui.clock_24h : true));

// ------------------------------------------------------------------ pages

let current = null, frame = null;
const homeUrl = () => state.config?.homeassistant.url || '';

app.go = (id, sub = null) => {
  if (id === 'homeassistant' && !homeUrl()) id = 'overview';
  current?.remove?.(); current?.node.remove();
  state.page = id; state.sub = sub; state.rotateAt = Date.now();
  for (const [key, node] of buttons) { node.classList.toggle('cur', key === id); if (key === id) node.setAttribute('aria-current', 'page'); else node.removeAttribute('aria-current'); }
  current = BUILD[id](sub);
  if (id === 'temps' && sub && !current.node.classList.contains('fan')) state.sub = null;
  main.append(current.node);
  drawHome();
  app.render();
};

/** Home Assistant is loaded once and then kept, so that it is there at once. */
function drawHome() {
  buttons.get('homeassistant').hidden = !homeUrl();
  const visible = state.page === 'homeassistant';
  if (visible && !frame) {
    frame = h('iframe', { class: 'ha', title: 'Home Assistant', src: homeUrl(), allow: 'fullscreen' });
    main.append(frame);
  }
  if (frame) frame.hidden = !visible;
}

app.render = () => {
  if (!state.snapshot || !state.config || !current) return;
  drawTop(); drawClock();
  current.update();
};
app.unlock = () => link.unlock().then(() => app.poll());
app.lock = () => link.lock().then(() => app.poll());

// ---------------------------------------------------------------- reading

let polling = null;
app.poll = () => { polling ||= read().finally(() => { polling = null; }); return polling; };

async function read() {
  // There is deliberately no pause while the page is "hidden": some browsers
  // report that although the panel is lit, and it would then stay as it is.
  const asked = Date.now();
  try {
    const snapshot = await link.get('/api/state');
    // After an update the screen loads the page that belongs to it.
    if (state.version && snapshot.version !== state.version) { location.reload(); return; }
    const first = !state.config;
    state.version = snapshot.version; state.lost = null; state.snapshot = snapshot;
    const fresh = !state.saving && asked > state.savedAt;
    if (first || (fresh && snapshot.config.revision !== state.config.revision)) { state.config = snapshot.config; applyLook(); }
    if (first) app.go(state.config.ui.start_page); else app.render();
  } catch (error) {
    if (error.status === undefined) throw error;                     // a mistake in this page
    state.lost = { since: state.lost?.since || Date.now() / 1000, text: error.message };
    if (state.snapshot) app.render(); else drawTop();
  }
}
async function readHistory() {
  try { state.rrd = await link.get('/api/rrd?timeframe=hour'); app.render(); } catch { /* the state says what is wrong */ }
}

// ------------------------------------------------------------------ start

if (kiosk) document.body.classList.add('kiosk');
setLook({ surface: 'dark' });
bindCare();
window.addEventListener('resize', enlarge); enlarge();
// Taps inside the Home Assistant frame do not arrive here. That this window
// loses the focus to it is the only sign.
window.addEventListener('blur', () => { if (document.activeElement === frame && frame) touched(); });
for (const event of ['contextmenu', 'dblclick']) window.addEventListener(event, (e) => { if (kiosk) e.preventDefault(); });

drawTop(); drawClock();
firstUnlock();
app.poll().then(readHistory);
setInterval(app.poll, POLL_MS);
setInterval(readHistory, RRD_MS);
setInterval(() => { drawClock(); tick(); }, 1000);
