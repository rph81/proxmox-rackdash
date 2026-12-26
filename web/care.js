/* Care of the screen. A panel that shows the same picture on the same pixels
 * for weeks keeps a shadow of it. So the picture moves a few pixels, an idle
 * screen hands over to a moving screensaver, the dark hours are black, and a
 * refresh can fade what is already there. The panel is connected by HDMI, so
 * a page cannot switch its light off. */

import { clamp, clock, h, icon, isNumber } from './neu.js';
import { app, enlarged, percent, put, state } from './core.js';
import { allFaults, summary } from './pages.js';

const ORBIT = [[0, 0], [2, 0], [2, 2], [0, 2], [-2, 2], [-2, 0], [-2, -2], [0, -2], [2, -2], [3, 1], [-1, 3], [-3, -1], [1, -3]];
const SHIFT_MS = 120000;
const NIGHT_MS = 120000;       // a tap in the dark hours shows the page this long
const CARD_MS = 25000;         // shorter than the glide of 28 s, so the card never stops
const COLOURS = ['#ffffff', '#ff0000', '#00ff00', '#0000ff', '#000000'], COLOUR_MS = 12000;
const LOST_MS = 30000;         // a short interruption does not wake anybody

const care = { shiftAt: Date.now(), shift: 0, saver: null, moved: 0, dimmed: false, refresh: null, known: new Set() };
const $ = (id) => document.getElementById(id);
let card, time, line, more, night;

const minutes = (text) => { const [a, b] = text.split(':').map(Number); return a * 60 + b; };
/** 23:00 to 07:00 goes over midnight, 01:00 to 06:00 does not. */
export function inDarkHours(ui, date) {
  if (!ui.sleep_from || !ui.sleep_to || ui.sleep_from === ui.sleep_to) return false;
  const now = date.getHours() * 60 + date.getMinutes(), from = minutes(ui.sleep_from), to = minutes(ui.sleep_to);
  return from < to ? now >= from && now < to : now >= from || now < to;
}

export function touched() {
  state.lastTouch = Date.now(); state.rotateAt = Date.now();
  if (care.dimmed) { care.dimmed = false; $('dim').style.setProperty('opacity', '0'); setTimeout(() => { if (!care.dimmed) $('dim').hidden = true; }, 600); }
}

/** Faults that are worth waking somebody. */
const serious = () => allFaults().filter((f) => f.level === 'bad' && !(f.id === 'lost' && Date.now() - f.since * 1000 < LOST_MS));

/** Once a second. */
export function tick() {
  if (!state.config) return;
  const ui = state.config.ui, now = Date.now(), dark = inDarkHours(ui, new Date(now));

  const faults = serious(), fresh = faults.some((f) => !care.known.has(f.id));
  care.known = new Set(faults.map((f) => f.id));
  if (fresh && ui.wake_on_fault && !dark) { if (care.refresh) stopRefresh(); touched(); }

  if (ui.pixel_shift && now - care.shiftAt > SHIFT_MS) { care.shiftAt = now; care.shift = (care.shift + 1) % ORBIT.length; shift(); }
  else if (!ui.pixel_shift && care.shift) { care.shift = 0; shift(); }
  if (care.refresh) { tickRefresh(now); return; }

  const idle = now - state.lastTouch;
  if (ui.dim_after > 0 && !care.dimmed && idle > ui.dim_after * 1000) {
    care.dimmed = true; $('dim').hidden = false;
    requestAnimationFrame(() => $('dim').style.setProperty('opacity', String(1 - ui.dim_level / 100)));
  }
  // Never away from something that was opened on purpose. Nobody can tell
  // whether Home Assistant is being used, so it takes no part.
  if (ui.rotate_seconds > 0 && !state.sub && !document.querySelector('dialog') && now - state.rotateAt > ui.rotate_seconds * 1000
      && !['settings', 'homeassistant'].includes(state.page)) {
    const order = ['overview', 'performance', 'temps', 'vms', 'proxmox'];
    app.go(order[(order.indexOf(state.page) + 1) % order.length]);
  }
  saver(dark && idle > NIGHT_MS ? 'night' : ui.saver_after > 0 && idle > ui.saver_after * 1000 ? 'idle' : null);
  if (care.saver) { drawSaver(); if (now - care.moved > CARD_MS) moveCard(); }
}

function shift() {
  const [x, y] = ORBIT[care.shift], root = document.documentElement.style;
  root.setProperty('--shift-x', `${x}px`); root.setProperty('--shift-y', `${y}px`);
}

function saver(kind) {
  if (kind === care.saver) return;
  care.saver = kind;
  const node = $('saver');
  if (kind) {
    node.dataset.kind = kind; node.hidden = false; drawSaver(); moveCard();
    requestAnimationFrame(() => { if (care.saver) node.classList.add('on'); });
  } else {
    // It keeps catching taps until the fade is over.
    node.classList.remove('on');
    setTimeout(() => { if (!care.saver) node.hidden = true; }, 1200);
  }
}

function moveCard() {
  const scale = enlarged();
  care.moved = Date.now();
  card.style.setProperty('--x', `${Math.round(10 + Math.random() * Math.max(0, innerWidth / scale - card.offsetWidth - 20))}px`);
  card.style.setProperty('--y', `${Math.round(10 + Math.random() * Math.max(0, innerHeight / scale - card.offsetHeight - 20))}px`);
}

function drawSaver() {
  const ui = state.config.ui, dark = care.saver === 'night', s = summary(), faults = serious();
  const full = !dark && ui.saver_style === 'status', red = !full && ui.wake_on_fault && faults.length > 0;
  for (const node of [time, line, more]) node.hidden = !full;
  night.hidden = !red;
  if (red) put(night.lastChild, s.line.startsWith('since') ? `${s.title}, ${s.line.split(' · ')[0]}` : s.title);
  if (!full) return;
  put(time, clock(new Date(), ui.clock_24h));
  if (line.dataset.state !== s.icon + s.level) {
    line.dataset.state = s.icon + s.level; line.className = { bad: 'bad', am: 'am' }[s.level] || '';
    line.firstChild.replaceWith(s.level === 'ok' ? h('span', { class: 'dot' }) : icon(s.icon));
  }
  put(line.lastChild, s.title);
  const snap = state.snapshot, hot = (snap.temps?.sensors || []).map((x) => x.value).filter(isNumber), list = snap.guests || [];
  put(more, s.level === 'bad' || s.level === 'am' ? s.line.replace(/ ?·? ?tap for the next steps/, '')
    : [isNumber(snap.system?.cpu) ? `CPU ${percent(snap.system.cpu)}` : '', hot.length ? `hottest ${Math.round(Math.max(...hot))}°` : '',
      list.length ? `${list.filter((g) => g.status === 'running').length} of ${list.length} machines` : ''].filter(Boolean).join('  ·  '));
}

export function startRefresh(length) {
  saver(null);
  care.refresh = { until: Date.now() + length * 60000, step: -1, at: 0 };
  $('refresh').hidden = false; tickRefresh(Date.now());
}
function stopRefresh() { care.refresh = null; $('refresh').hidden = true; touched(); }
function tickRefresh(now) {
  const run = care.refresh, node = $('refresh');
  if (now >= run.until) { stopRefresh(); return; }
  if (now - run.at >= COLOUR_MS) { run.at = now; run.step++; node.style.setProperty('background-color', COLOURS[run.step % COLOURS.length]); node.firstElementChild.style.setProperty('left', `${clamp(20 + Math.random() * 60, 20, 80)}%`); }
  const left = Math.ceil((run.until - now) / 1000);
  put(node.firstElementChild, `Refreshing the screen, ${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')} left. Tap to stop.`);
}

export function bindCare() {
  time = h('b'); line = h('p', null, h('span', { class: 'dot' }), h('span')); more = h('small');
  night = h('p', { class: 'night' }, icon('warn'), h('span'));
  card = h('div', { class: 'cd' }, time, line, more, night);
  $('saver').append(card);
  // The tap that wakes the screen ends here, so nothing below it is pressed.
  $('saver').addEventListener('click', (event) => { event.stopPropagation(); touched(); saver(null); });
  $('refresh').addEventListener('click', (event) => { event.stopPropagation(); stopRefresh(); });
  for (const name of ['pointerdown', 'touchstart', 'keydown', 'wheel']) window.addEventListener(name, touched, { passive: true });
}
