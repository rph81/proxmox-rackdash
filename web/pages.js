/* The pages, except the settings. Each function builds its page once and
 * returns { node, update(), remove() }; update() is called with every new
 * answer and only changes what is different. */

import { ago, bar, button, chart, chartGroup, clamp, clock, column, curveEditor, day, degrees, dial, dialog, facts, gauge, h,
  icon, isNumber, segment, toast, valueColour, whole } from './neu.js';
import { amount, app, bytes, figures, lasting, latest, link, linkSpeed, loadText, old, pairs, percent, put, rate, share,
  state, withNow } from './core.js';

const HOUR = 3600, SPANS = { hour: 3600, day: 86400, week: 604800 };
const TIMEFRAMES = [['hour', 'Hour'], ['day', 'Day'], ['week', 'Week']];
const PERIOD = { hour: 'last hour', day: 'last 24 hours', week: 'last 7 days' };
const now = () => Date.now() / 1000;
const system = () => state.snapshot.system || {};
const temps = () => state.snapshot.temps || {};
const guests = () => state.snapshot.guests || [];
const is24 = () => state.config.ui.clock_24h;

/** The age of a value when it is not current, otherwise the usual line. */
function note(node, source, text) {
  const age = old(source);
  put(node, age || text);
  node.classList.toggle('ca', Boolean(age));
}

const back = (page) => button(icon('back'), () => app.go(page), { class: 'rnd', 'aria-label': 'Back' });

/** History that a detail view asks for itself, with the last answer kept. */
function fetcher(path, seconds, done) {
  let key = '', at = 0, busy = false;
  const self = {
    data: null, error: null,
    async run(force = false) {
      const wanted = path();
      if (!wanted || (busy && wanted === key) || (!force && wanted === key && Date.now() - at < seconds() * 1000)) return;
      if (wanted !== key) self.data = null;
      key = wanted; at = Date.now(); busy = true;
      try {
        const data = await link.get(wanted);
        if (wanted === key) { self.data = data; self.error = null; }
      } catch (error) {
        if (wanted === key) self.error = error.message;
      } finally { busy = false; }
      if (wanted === key) done(self.data);
    },
  };
  return self;
}

// ---------------------------------------------------------------- the names

/** Sensor names come as "CPU (Intel) · Package id 0". The place below a dial
 *  is narrow, so the most telling part is kept. Own names stay as they are. */
export function sensorName(label, limit = 18) {
  let text = String(label || '');
  if (/· Hottest drive$/.test(text)) text = 'Hottest drive';
  else if (/^CPU .*· Package id \d+$/.test(text)) text = 'Processor';
  else if (/^NVMe · Composite$/.test(text)) text = 'NVMe drive';
  else if (text.includes('·')) {
    const parts = text.split('·').map((part) => part.trim());
    text = parts.join(' ');
    if (text.length > limit) text = parts[parts.length - 1];
  }
  return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
}

export const SYSTEM_DIALS = [['cpu', 'CPU'], ['memory', 'Memory'], ['disk', 'Root disk'], ['net', 'Network']];
export const PLACES = 6;

/** What the start page shows: chosen by the user, or the four of the server
 *  and the first sensors that a fan follows. */
export function startDials() {
  const sensors = temps().sensors || [], picked = state.config.ui.overview_dials;
  if (Array.isArray(picked)) {
    return [...SYSTEM_DIALS.map(([id]) => id), ...sensors.map((s) => s.id)].filter((id) => picked.includes(id)).slice(0, PLACES);
  }
  const driving = sensors.filter((s) => s.fans.length).sort((a, b) => (b.limit !== null) - (a.limit !== null));
  return [...SYSTEM_DIALS.map(([id]) => id), ...driving.slice(0, 2).map((s) => s.id)];
}

const MB = 1024 * 1024;
function systemDial(id) {
  const s = system();
  if (id === 'cpu') return { name: 'CPU', value: s.cpu, text: percent(s.cpu), note: s.cpus ? `${s.cpus} threads` : '' };
  if (id === 'memory' || id === 'disk') {
    const part = s[id] || {};
    return { name: id === 'disk' ? 'Root disk' : 'Memory', value: part.percent, text: percent(part.percent), note: share(part.used, part.total) };
  }
  const net = s.net || {}, known = isNumber(net.in) || isNumber(net.out), total = (net.in || 0) + (net.out || 0);
  return { name: 'Network', value: known ? total / ((net.link_mbit || 1000) * 125000) * 100 : null,
    text: known ? (total / MB).toFixed(total < 100 * MB ? 1 : 0) : '–', note: `MB/s of ${linkSpeed(net.link_mbit)}` };
}

function sensorDial(id) {
  const sensor = (temps().sensors || []).find((s) => s.id === id), ui = state.config.ui;
  if (!sensor) return { name: '–', value: null, text: '–', note: '' };
  const { value } = sensor;
  return { name: sensorName(sensor.label, 16), text: degrees(value), colour: isNumber(value) ? valueColour(value, 'temp') : undefined,
    value: isNumber(value) ? (value - ui.temp_min) / (ui.temp_max - ui.temp_min) * 100 : null,
    note: isNumber(sensor.limit) ? `limit ${Math.round(sensor.limit)}°` : sensor.fans.join(', ') };
}

/** A row of dials that is rebuilt only when other dials are wanted. */
function dialRow(node, size) {
  let ids = null, dials = [];
  return (wanted) => {
    if (JSON.stringify(wanted) !== ids) {
      ids = JSON.stringify(wanted);
      dials = wanted.map((id) => gauge({ size, label: '' }));
      node.replaceChildren(...dials.map((d) => d.node));
    }
    wanted.forEach((id, i) => {
      const known = SYSTEM_DIALS.some(([k]) => k === id), values = known ? systemDial(id) : sensorDial(id);
      const age = old(known ? 'node' : 'fan');
      dials[i].update({ ...values, note: age || values.note });
      dials[i].node.classList.toggle('old', Boolean(age));
    });
  };
}

// --------------------------------------------------------------------- fans

// A change is shown at once and held for a few seconds, so that an answer
// that was already on its way cannot flick the dial back.
let pending = null;
const HOLD_MS = 6000;
export function shownFans() {
  return (temps().fans || []).map((fan) => (pending && pending.index === fan.index && Date.now() < pending.until
    ? { ...fan, ...pending.changes } : fan));
}

function fanLine(fan, short) {
  if (fan.state === 'stopped') return 'stopped';
  if (fan.reason === 'emergency') return 'full speed';
  if (fan.reason === 'raised') return 'raised';
  if (fan.manual) return 'manual';
  if (fan.state === 'two_wire') return '2-wire fan';
  if (fan.state === 'no_signal') return 'no signal';
  if (fan.state === 'off') return 'off';
  return short ? whole(fan.rpm) : `${whole(fan.rpm)} rpm`;
}

function fanColumns(node) {
  let known = null, columns = [];
  return () => {
    const fans = shownFans().filter((f) => f.state !== 'absent'), ids = fans.map((f) => f.index).join();
    if (ids !== known) {
      known = ids;
      columns = fans.map((f) => column({ onpress: () => app.go('temps', { fan: f.index }) }));
      node.replaceChildren(...(columns.length ? columns.map((c) => c.node)
        : [h('div', { class: 'empty' }, temps().enabled ? (temps().api === null ? 'Waiting for the fan program' : 'No fan is connected') : 'The fan program is not set up')]));
    }
    fans.forEach((f, i) => columns[i].update({ value: f.duty, fault: f.state === 'stopped', name: f.name, note: old('fan') || fanLine(f, fans.length > 4) }));
  };
}

// --------------------------------------------------------------- start page

export function overview() {
  const left = h('div', { class: 'd4' }), right = h('div', { class: 'cool' }), fans = h('div', { class: 'fd3' });
  const heat = h('div', { class: 'd4' });
  const drawLeft = dialRow(left, 118), drawHeat = dialRow(heat, 118), drawFans = fanColumns(fans);
  right.append(heat, fans);

  const mark = h('span'), title = h('b'), line = h('small');
  const status = h('button', { class: 'tl st', type: 'button', onclick: () => showFaults() }, mark, h('div', null, title, line));
  const tile = (onclick) => {
    const value = h('b'), a = h('span'), b = h('span'), small = h('small', null, a, b);
    return { node: h('button', { class: 'tl', type: 'button', onclick }, value, small), value, a, b, small };
  };
  const machines = tile(() => app.go('vms')), pool = tile(() => app.go('proxmox')), load = tile(() => app.go('performance', { usage: 'cpu' }));
  const node = h('div', { class: 'bd ov' }, h('div', { class: 'pn' }, left), h('div', { class: 'pn' }, right),
    h('div', { class: 'row' }, status, machines.node, pool.node, load.node));
  const fill = (t, source, value, a, b) => {
    const age = old(source);
    put(t.value, value); put(t.a, a); put(t.b, age || b); t.b.classList.toggle('ca', Boolean(age));
  };
  let shown = '';

  return { node, update() {
    const ids = startDials(), isSensor = (id) => !SYSTEM_DIALS.some(([k]) => k === id);
    const cooling = ids.filter(isSensor).slice(0, 2);
    drawLeft(ids.filter((id) => !cooling.includes(id)));
    drawHeat(cooling);
    heat.hidden = !cooling.length;
    right.style.setProperty('--k', cooling.length || 1);
    drawFans();

    const list = guests(), pools = (state.snapshot.storage || []).filter((p) => p.total > 0).sort((a, b) => b.percent - a.percent);
    fill(machines, 'guests', list.length ? `${list.filter((g) => g.status === 'running').length} / ${list.length}` : '–', 'machines', 'running');
    fill(pool, 'storage', pools[0] ? percent(pools[0].percent) : '–', 'fullest storage', pools[0] ? `${pools[0].name}, ${bytes(pools[0].total - pools[0].used)} free` : 'none');
    const l = system().load || [];
    fill(load, 'node', l.length ? l[0].toFixed(2) : '–', 'load, 1 min', l.length ? `${l[1].toFixed(2)} · ${l[2].toFixed(2)}` : '');

    const s = summary();
    if (s.icon + s.cls !== shown) { shown = s.icon + s.cls; mark.className = s.cls; mark.replaceChildren(icon(s.icon, 27)); }
    put(title, s.title); title.className = s.level === 'ok' ? '' : s.cls;
    put(line, s.line);
  } };
}

/** The state of everything in two lines. Also used by the screensaver. */
export function summary() {
  const faults = allFaults(), status = state.snapshot?.status || {};
  if (faults.length) {
    const worst = faults[0], bad = worst.level === 'bad';
    return { level: bad ? 'bad' : 'am', cls: bad ? 'cb' : 'ca', icon: 'warn', title: firstSentence(worst.text),
      line: `${worst.since ? `since ${moment(worst.since)} · ` : ''}${faults.length > 1 ? `${faults.length - 1} more · ` : ''}tap for the next steps` };
  }
  if (!state.snapshot || status.level === 'starting') return { level: 'wait', cls: '', icon: 'clock', title: 'Starting', line: 'waiting for the first answers' };
  if (status.level !== 'ok') return { level: 'am', cls: 'ca', icon: 'clock', title: 'Some values are old', line: status.problems.map((p) => p.label).join(', ') };
  const { node, fan } = state.snapshot.sources;
  return { level: 'ok', cls: 'cok', icon: 'ok', title: 'All in order',
    line: `server ${ago(node.age)}${fan.enabled ? ` · fans ${ago(fan.age)}` : ''}` };
}

export function allFaults() {
  if (state.lost) return [{ id: 'lost', level: 'bad', since: state.lost.since, text: `RackDash cannot be reached. ${state.lost.text}` }];
  const faults = state.snapshot?.faults || [], notice = temps0().notice;
  return notice ? [...faults, { id: 'notice', level: 'warn', since: null, text: notice }] : faults;
}
const temps0 = () => state.snapshot?.temps || {};
const firstSentence = (text) => text.split(/\.\s/)[0].replace(/\.$/, '');
function moment(t) {
  const date = new Date(t * 1000), time = clock(date, is24());
  return Date.now() / 1000 - t > 72000 ? `${day(date)}, ${time}` : time;
}

const ADVICE = [
  [/stopped/, 'Look whether the fan turns and whether something blocks it. Then check its cable.'],
  [/temperature/, 'Check that the fans turn and that the air can flow freely.'],
  [/sensor|storage/, 'The fan keeps at least its last speed. Restart the fan program if the reading does not return.'],
  [/alarm:device/, 'Check the USB cable of the fan controller, then restart the fan program.'],
  [/^settings/, 'The last good settings are in use. Saving any setting here writes a new file.'],
  [/^lost/, 'It is restarted by itself. If that does not help: sudo systemctl restart rackdash'],
];

export function showFaults() {
  const faults = allFaults(), s = summary();
  if (!faults.length) { app.go('settings', { tab: 'connections' }); return; }
  dialog((close) => [h('div', { class: 'hd big' }, faults.length > 1 ? `${faults.length} messages` : s.level === 'bad' ? 'One fault' : 'One message'),
    h('div', { class: 'flts', 'data-scroll': true }, faults.map((f) => {
      const advice = (ADVICE.find(([test]) => test.test(f.id)) || [])[1];
      return h('div', null, h('span', { class: f.level === 'bad' ? 'cb' : 'ca' }, icon('warn', 24)), h('b', null, f.text),
        h('small', null, [f.since ? `Since ${moment(f.since)}.` : '', advice || ''].filter(Boolean).join(' ')));
    })),
    h('div', { class: 'chs end' }, faults[0].fan ? button('Open the fan', () => { close(); app.go('temps', { fan: faults[0].fan }); }) : null,
      button('Close', () => close(), { class: 'go' }))], 'Messages').then(() => {});
  document.querySelector('.dlg:last-of-type')?.classList.add('wide');
}

// -------------------------------------------------------------------- usage

const two = (a, b) => h('span', { class: 'nb' }, a, b);
const scaleMB = (points) => points.map(([t, v]) => [t, isNumber(v) ? v / MB : v]);
const mb = (v) => `${v.toFixed(v < 10 ? 2 : 1)} MB/s`;
const FULL = { low: 0, high: 100, format: (v) => percent(v), axis: String };
const span = (seconds) => ({ from: now() - seconds, to: now() });

export function usage() {
  const card = (kind, title, chartProps) => {
    const d = dial({ size: 112, label: title }), sub = h('small'), v1 = h('b'), n1 = h('small'), v2 = h('b'), n2 = h('small');
    const c = chart({ label: `${title}, last hour`, names: false, ...chartProps });
    return { d, sub, v1, n1, v2, n2, c, node: h('button', { class: 'pn uc', type: 'button', onclick: () => app.go('performance', { usage: kind }) },
      h('span', { class: 'hd' }, title, sub),
      h('span', { class: 'ur' }, d.node, h('span', { class: 'uk' }, two(v1, n1), two(v2, n2))),
      h('span', { class: 'hol' }, c.node)) };
  };
  const cpu = card('cpu', 'Processor', { ...FULL, marks: [0, 50, 100] }), mem = card('mem', 'Memory', { ...FULL, marks: [0, 50, 100] });
  const net = card('net', 'Network', { low: 0, format: mb, axis: (v) => String(+v.toFixed(2)) });
  const down = h('span'), up = h('span');
  net.v1.append(h('i', { class: 'ky', style: { '--c': 'var(--c1)' } }), down);
  net.v2.append(h('i', { class: 'ky', style: { '--c': 'var(--c2)' } }), up);
  const node = h('div', { class: 'bd us' }, cpu.node, mem.node, net.node);
  let drawn = null;
  return { node, remove() { for (const x of [cpu, mem, net]) x.c.remove(); }, update() {
    const s = system(), r = state.rrd || {}, since = now() - HOUR, m = s.memory || {}, n = s.net || {};
    cpu.d.update({ value: s.cpu, text: percent(s.cpu) });
    note(cpu.sub, 'node', s.cpus ? `${s.cpus} threads` : '');
    put(cpu.v1, s.load?.length ? s.load[0].toFixed(2) : '–'); put(cpu.n1, 'load, 1 min');
    put(cpu.v2, percent(figures(pairs(r.time, r.cpu), since).high)); put(cpu.n2, 'highest this hour');
    mem.d.update({ value: m.percent, text: percent(m.percent) });
    note(mem.sub, 'node', bytes(m.total));
    put(mem.v1, m.total ? bytes(m.total - m.used) : '–'); put(mem.n1, 'free');
    put(mem.v2, s.swap?.total ? bytes(s.swap.used) : 'none'); put(mem.n2, 'swap in use');
    const nd = systemDial('net');
    net.d.update({ value: nd.value, text: nd.text, sub: 'MB/s' });
    note(net.sub, 'network', linkSpeed(n.link_mbit));
    put(down, rate(n.in)); put(net.n1, 'receiving'); put(up, rate(n.out)); put(net.n2, 'sending');
    // The history advances once a minute; drawing it every two seconds would be wasted work.
    if (drawn && drawn[0] === state.rrd && Date.now() - drawn[1] < 20000) return;
    drawn = [state.rrd, Date.now()];
    cpu.c.update({ ...span(HOUR), series: [{ name: 'Processor', colour: 'var(--c1)', points: withNow(pairs(r.time, r.cpu), s.cpu) }] });
    mem.c.update({ ...span(HOUR), series: [{ name: 'Memory', colour: 'var(--c1)', points: withNow(pairs(r.time, r.memory), m.percent) }] });
    net.c.update({ ...span(HOUR), series: [{ name: 'Receiving', colour: 'var(--c1)', points: scaleMB(pairs(r.time, r.netin)) },
      { name: 'Sending', colour: 'var(--c2)', points: scaleMB(pairs(r.time, r.netout)) }] });
  } };
}

/** The common frame of the detail views: dial and facts, graph, list. */
function detail({ page, title, right, chartProps, onframe }) {
  let timeframe = 'hour';
  const sub = h('small'), side = h('div', { class: 'pn sd' }), list = h('div', { class: 'pn bz', 'data-scroll': true }), c = chart(chartProps);
  const frames = segment(TIMEFRAMES, timeframe, (v) => { timeframe = v; onframe(); }, 'Time');
  const node = h('div', { class: 'bd dt' }, h('div', { class: 'hx' }, back(page), h('b', null, title), sub, h('span', { class: 'sp' }), right, frames.node),
    side, h('div', { class: 'hol' }, c.node), list);
  return { node, sub, side, list, c, get timeframe() { return timeframe; } };
}

function rows(list, title, sub, items, empty) {
  list.replaceChildren(h('div', { class: 'hd' }, title, h('small', null, sub)),
    ...(items.length ? items.map(([name, text, value, colour]) => h('div', null, h('div', { class: 'kv' }, h('b', null, name), h('small', null, text)), bar(value, colour).node))
      : [h('small', null, empty)]));
}

export function usageDetail(kind) {
  const title = { cpu: 'Processor', mem: 'Memory', net: 'Network' }[kind];
  const wide = kind === 'net' ? { low: 0, format: mb, axis: (v) => String(+v.toFixed(2)) } : { ...FULL, marks: [0, 25, 50, 75, 100] };
  const history = fetcher(() => (view.timeframe === 'hour' ? '' : `/api/rrd?timeframe=${view.timeframe}`), () => 60, () => draw(true));
  const view = detail({ page: 'performance', title, chartProps: { label: `${title} over time`, ...wide }, onframe: () => { history.run(); draw(true); } });
  const d = dial({ size: kind === 'cpu' ? 128 : 106, label: title }), info = h('div', { class: 'fx' });
  view.side.append(d.node, info);
  let drawn = null;

  function draw(force) {
    const s = system(), hour = view.timeframe === 'hour', r = (hour ? state.rrd : history.data) || {}, since = now() - SPANS[view.timeframe];
    const running = guests().filter((g) => g.status === 'running'), line = (key, value) => (hour ? withNow(pairs(r.time, r[key]), value) : pairs(r.time, r[key]));
    const high = (f, text) => (isNumber(f.high) ? `${text(f.high)} ${hour ? 'at' : 'on'} ${hour ? clock(new Date(f.at * 1000), is24()) : day(new Date(f.at * 1000)).slice(0, 6)}` : '–');
    let series;
    if (kind === 'cpu') {
      const cpu = pairs(r.time, r.cpu), f = figures(cpu, since);
      d.update({ value: s.cpu, text: percent(s.cpu) });
      note(view.sub, 'node', [s.cpus ? `${s.cpus} threads` : '', isNumber(s.cpu_mhz) ? `${(s.cpu_mhz / 1000).toFixed(1)} GHz` : ''].filter(Boolean).join(', '));
      info.replaceChildren(...facts([['Load', loadText(s.load)], ['Waiting for disks', percent(latest(pairs(state.rrd?.time, state.rrd?.iowait)))],
        ['Average', percent(f.average)], ['Highest', high(f, percent)]]));
      series = [{ name: 'Processor', colour: 'var(--c1)', points: line('cpu', s.cpu) }, { name: 'Disk wait', colour: 'var(--c2)', points: pairs(r.time, r.iowait) }];
      rows(view.list, 'Busiest machines', '', running.sort((a, b) => (b.cpu || 0) - (a.cpu || 0)).slice(0, 5)
        .map((g) => [g.name, `${percent(g.cpu)} of ${g.cpus || '?'} ${g.cpus === 1 ? 'core' : 'cores'}`, g.cpu]), 'No machine is running.');
    } else if (kind === 'mem') {
      const m = s.memory || {}, swap = s.swap || {}, f = figures(pairs(r.time, r.memory), since), given = running.reduce((sum, g) => sum + (g.maxmem || 0), 0);
      d.update({ value: m.percent, text: percent(m.percent) });
      note(view.sub, 'node', bytes(m.total));
      info.replaceChildren(...facts([['Free', m.total ? bytes(m.total - m.used) : '–'], ['Given to machines', given ? bytes(given) : '–'],
        ['Swap', swap.total ? share(swap.used, swap.total) : 'none'], ['Average', percent(f.average)], ['Highest', high(f, percent)]]));
      series = [{ name: 'Memory', colour: 'var(--c1)', points: line('memory', m.percent) }, { name: 'Swap', colour: 'var(--c2)', points: pairs(r.time, r.swap) }];
      rows(view.list, 'Largest machines', '', running.sort((a, b) => (b.mem || 0) - (a.mem || 0)).slice(0, 5)
        .map((g) => [g.name, share(g.mem, g.maxmem), g.mem_percent]), 'No machine is running.');
    } else {
      const n = s.net || {}, nd = systemDial('net'), received = pairs(r.time, r.netin), sent = pairs(r.time, r.netout), nics = n.nics || [];
      d.update({ value: nd.value, text: nd.text, sub: 'MB/s' });
      note(view.sub, 'network', `${linkSpeed(n.link_mbit)}${nics.length > 1 ? `, ${nics.filter((x) => x.up).length} of ${nics.length} connections in use` : ''}`);
      info.replaceChildren(...facts([['Receiving', rate(n.in)], ['Sending', rate(n.out)], ['Highest', `${rate(figures(received, since).high)}`],
        ['Received', bytes(amount(received, since))], ['Sent', bytes(amount(sent, since))]]));
      series = [{ name: 'Receiving', colour: 'var(--c1)', points: scaleMB(received) }, { name: 'Sending', colour: 'var(--c2)', points: scaleMB(sent) }];
      const talkers = (state.snapshot.talkers || []).slice(0, 5), top = Math.max(1, ...talkers.map((t) => (t.in || 0) + (t.out || 0)));
      rows(view.list, 'Most traffic', 'now', talkers.map((t) => [t.name, rate((t.in || 0) + (t.out || 0)), ((t.in || 0) + (t.out || 0)) / top * 100, 'var(--c1)']), 'Nothing is being sent.');
    }
    const source = hour ? state.rrd : history.data;
    if (!force && drawn && drawn[0] === source && Date.now() - drawn[1] < 20000) return;
    drawn = [source, Date.now()];
    view.c.update({ ...span(SPANS[view.timeframe]), series });
  }
  return { node: view.node, update() { history.run(); draw(false); }, remove() { view.c.remove(); } };
}

// ------------------------------------------------------------- temperatures

export const RANGES = [[300, '5 min'], [900, '15 min'], [1800, '30 min'], [3600, '1 hour'], [18000, '5 hours'], [36000, '10 hours']];
const rangeName = () => (RANGES.find(([s]) => s === state.config.ui.temps_range) || [0, ''])[1];
function rangeButton() {
  const node = button('', () => dialog((close) => [h('div', { class: 'hd big' }, 'Time shown'),
    h('div', { class: 'chs' }, RANGES.map(([seconds, name]) => button(name, () => close(seconds), { class: seconds === state.config.ui.temps_range ? 'cur' : '' })))], 'Time shown')
    .then((seconds) => { if (seconds) app.patchUi({ temps_range: seconds }); }));
  return { node, update() { put(node, rangeName()); } };
}
const fanHistory = (done) => fetcher(() => `/api/fan-history?range=${state.config.ui.temps_range}&points=360`,
  () => (state.config.ui.temps_range > 3600 ? 30 : 5), done);

export function heat() {
  const dials = h('div', { class: 'd5', 'data-scroll': true }), draw = dialRow(dials, 88), fans = h('div', { class: 'fd3' }), drawFans = fanColumns(fans);
  const range = rangeButton(), info = h('small'), sub = h('small');
  const c = chart({ label: 'Temperatures over time', format: (v) => degrees(v), axis: (v) => `${v}°` });
  const history = fanHistory(() => graph());
  const node = h('div', { class: 'bd tmp' }, dials, h('div', { class: 'hol' }, c.node, range.node),
    h('div', { class: 'pn' }, h('div', { class: 'hd' }, 'Fans', sub), fans, info));
  function graph() {
    const all = temps().sensors || [], data = history.data;
    // The sensors that drive a fan come first; more than six lines nobody can tell apart.
    const chosen = [...all.filter((s) => s.fans.length), ...all.filter((s) => !s.fans.length)].slice(0, all.some((s) => s.fans.length) ? Math.max(3, all.filter((s) => s.fans.length).length) : 3).slice(0, 6);
    c.update({ ...span(state.config.ui.temps_range), series: chosen.map((s, i) => ({ name: sensorName(s.label, 14), colour: `var(--c${i + 1})`,
      points: withNow(pairs(data?.time, data?.temps?.[s.id]), s.value) })) });
  }
  return { node, remove() { c.remove(); }, update() {
    const t = temps(), fansNow = t.fans || [], absent = fansNow.filter((f) => f.state === 'absent').map((f) => f.index);
    draw((t.sensors || []).map((s) => s.id)); drawFans(); range.update(); history.run();
    if (!history.data) graph();
    note(sub, 'fan', fansNow.length > absent.length ? 'tap a fan to change it' : '');
    put(info, history.error ? `The history cannot be read. ${history.error}` : absent.length === 0 ? '' : absent.length === 1 ? `Fan ${absent[0]} is not connected.`
      : `Fans ${absent.slice(0, -1).join(', ')} and ${absent[absent.length - 1]} are not connected.`);
    info.hidden = !info.textContent;
  } };
}

const REASONS = {
  curve: 'follows', fixed: 'at a fixed speed', off: 'switched off', stopped: 'off, because it is cool', disabled: 'not controlled', test: 'being tested',
  starting: 'starting', 'no-sensors': 'no sensor chosen, so it runs faster', 'sensors-unavailable': 'a sensor is missing, so it does not slow down',
  emergency: 'too hot, so it runs at full speed', stalled: 'stands still although it has power', raised: 'faster, because another fan stands still',
};
const MIX = { max: 'the hottest of', avg: 'the average of', min: 'the coolest of' };
const LASTS = [[1800, '30 min'], [3600, '1 h'], [14400, '4 h'], [0, 'No limit']];
const lasts = new Map();                       // fan: the time chosen last for it

async function changeFan(fan, request, changes) {
  pending = { index: fan.index, changes, until: Date.now() + HOLD_MS };
  app.render();
  try {
    await link.change('POST', `/api/fan/${fan.index}`, request);
    if (pending?.index === fan.index) pending.until = Date.now() + HOLD_MS;
  } catch (error) {
    pending = null; app.render();
    toast(`The fan was not changed. ${error.message}`, true);
  }
}

export function fanDetail(index) {
  const find = () => shownFans().find((f) => f.index === index), first = find();
  if (!first) return null;
  const low = isNumber(first.min_duty) ? first.min_duty : 0;
  let timer = null, held = 0;
  const bound = (duty) => { const f = find() || first; return clamp(Math.round(duty), low, isNumber(f.max_duty) ? Math.max(low, f.max_duty) : 100); };
  const time = () => lasts.get(index) || 3600;
  /** For `seconds`, or without a time limit when that is 0. */
  const manual = (duty, seconds, f = find()) => changeFan(f, { duty: bound(duty), ...(seconds ? { seconds } : { permanent: true }) },
    { manual: true, duty: bound(duty), until: seconds ? now() + seconds : null, permanent: !seconds, manual_seconds: seconds || null });
  /** Another speed; the end stays what it is. A fan program before 2.1 is told the time that is left. */
  const turn = (duty, f) => changeFan(f, { duty: bound(duty), ...(temps().manual?.no_limit ? { keep: true } : { seconds: clamp(Math.round((f.until || now() + time()) - now()), 60, 14400) }) },
    { manual: true, duty: bound(duty), until: f.until, permanent: f.permanent, manual_seconds: f.manual_seconds });
  const d = dial({ size: 158, label: `Speed of ${first.name} in per cent`, low, onturn(value, done) {
    // Sent while turning, but not for every pixel. The end stays what it is.
    held = Date.now(); clearTimeout(timer);
    const send = () => { const f = find(); if (f?.manual) turn(value, f); };
    if (done) send(); else timer = setTimeout(send, 250);
  } });
  const mode = segment([['curve', 'Curve'], ['manual', 'Manual']], 'curve', (v) => {
    const f = find();
    if (v === 'curve') changeFan(f, { mode: 'curve' }, { manual: false, until: null, permanent: false, manual_seconds: null, mode: 'curve', reason: 'curve' });
    // From the present speed, so that the fan never lurches.
    else manual(isNumber(f.duty) ? f.duty : 50, time(), f);
  }, 'Mode');
  const curve = curveEditor({ label: `Curve of ${first.name}` }), title = h('span'), why = h('small'), foot = h('div', { class: 'chs' });
  const range = rangeButton(), tNow = h('small'), sNow = h('small'), sName = h('span'), group = chartGroup();
  const heatChart = chart({ label: 'Temperature', group, names: false, format: (v) => degrees(v), axis: (v) => `${v}°` });
  const twoWire = first.state === 'two_wire';
  const speedChart = chart({ label: twoWire ? 'Power' : 'Speed', group, names: false, low: 0, format: (v) => (twoWire ? percent(v) : `${whole(v)} rpm`), axis: (v) => String(v) });
  const history = fanHistory(() => graph());
  const node = h('div', { class: 'bd fan' },
    h('div', { class: 'pn l' }, h('div', { class: 'hd' }, back('temps'), h('span', null, first.name)), d.node, mode.node),
    h('div', { class: 'pn m' }, h('div', { class: 'hd' }, title, why), h('div', { class: 'hol' }, curve.node), foot),
    h('div', { class: 'pn r' }, h('div', { class: 'hd' }, 'Temperature', tNow, range.node), h('div', { class: 'hol' }, heatChart.node),
      h('div', { class: 'hd' }, sName, sNow), h('div', { class: 'hol' }, speedChart.node)));
  let footer = '';

  /** The temperature the fan followed, from its sensors and how they are combined. */
  function followed(fan, data) {
    const lines = fan.sensors.map((id) => data.temps?.[id]).filter(Boolean);
    return data.time.map((t, i) => {
      const values = lines.map((l) => l[i]).filter(isNumber);
      if (!values.length) return [t, null];
      return [t, fan.mix === 'avg' ? values.reduce((a, b) => a + b, 0) / values.length : fan.mix === 'min' ? Math.min(...values) : Math.max(...values)];
    });
  }
  function graph() {
    const f = find(), data = history.data;
    if (!f) return;
    const time = span(state.config.ui.temps_range), speed = data ? pairs(data.time, (twoWire ? data.duty : data.rpm)?.[String(index)]) : [];
    heatChart.update({ ...time, series: [{ name: 'Temperature', colour: 'var(--c1)', points: data ? withNow(followed(f, data), f.control_temp) : [] }] });
    speedChart.update({ ...time, series: [{ name: twoWire ? 'Power' : 'Speed', colour: 'var(--c2)', points: speed }] });
    const average = figures(speed).average;
    put(sNow, isNumber(average) ? `average ${twoWire ? percent(average) : `${whole(average)} rpm`}` : '');
  }
  return { node, remove() { clearTimeout(timer); heatChart.remove(); speedChart.remove(); curve.destroy(); }, update() {
    const f = find(), offered = temps().manual || {};
    if (!f || f.state === 'absent') { app.go('temps'); return; }
    const stopped = f.state === 'stopped';
    if (!d.turning && Date.now() - held > 1500) {
      d.update({ value: f.duty, text: undefined, sub: old('fan') || { stopped: 'stopped', two_wire: '2-wire fan', no_signal: 'no speed signal', off: 'off' }[f.state] || `${whole(f.rpm)} rpm`,
        fault: stopped, turn: f.manual && offered.offered });
    }
    mode.set(f.manual ? 'manual' : f.mode === 'curve' ? 'curve' : null);
    mode.node.lastChild.disabled = !offered.offered;
    curve.update({ points: f.curve || [], now: [f.control_temp, f.duty], limit: f.full_from, editable: false });
    put(title, f.manual ? 'Manual speed' : f.mode === 'curve' ? 'Curve' : f.mode === 'fixed' ? 'Fixed speed' : 'Not controlled');
    const names = f.sensor_labels.map((l) => sensorName(l, 20)), follows = names.length > 1 ? `follows ${MIX[f.mix] || ''} ${names.length} sensors` : names[0] ? `follows ${names[0]}` : '';
    put(why, f.manual && f.permanent ? 'until you press Curve' : f.manual && f.until ? `until ${clock(new Date(f.until * 1000), is24())}` : stopped ? REASONS.stalled : f.missing.length ? `${f.missing.join(', ')} is missing` : f.reason === 'curve' ? follows : REASONS[f.reason] || '');
    why.classList.toggle('cb', stopped || f.missing.length > 0 || f.reason === 'emergency');
    const chosen = f.permanent ? 0 : f.manual_seconds ?? time();
    const want = f.manual ? `manual ${chosen} ${offered.no_limit}` : `curve ${offered.reason} ${f.full_from} ${f.min_duty}`;
    if (want !== footer) {
      footer = want;
      foot.replaceChildren(...(f.manual ? [h('small', null, 'Manual for'), ...LASTS.filter(([seconds]) => seconds || offered.no_limit).map(([seconds, name]) => button(name, () => {
        if (seconds) lasts.set(index, seconds);  // "No limit" is never the start of the next manual speed
        manual(find().duty, seconds);
      }, { class: seconds === chosen ? 'cur' : '', 'aria-pressed': String(seconds === chosen) }))]
        : [h('small', null, offered.offered ? [isNumber(f.full_from) ? `Full speed from ${Math.round(f.full_from)}°` : '', low ? `never below ${Math.round(low)} %` : ''].filter(Boolean).join(' · ')
          : `${offered.reason || 'A manual speed is not possible now'}.`)]));
    }
    put(tNow, isNumber(f.control_temp) ? `${degrees(f.control_temp)} now` : '');
    put(sName, twoWire ? 'Power' : 'Speed');
    range.update(); history.run();
    if (!history.data) graph();
  } };
}

// ----------------------------------------------------------------- machines

export function machines() {
  let filter = 'all', shape = '';
  const count = h('small'), grid = h('div', { class: 'g', 'data-scroll': true }), cards = new Map();
  const pick = segment([['all', 'All'], ['on', 'Running'], ['off', 'Stopped']], filter, (v) => { filter = v; update(); }, 'Show');
  const node = h('div', { class: 'bd vms' }, h('div', { class: 'hx' }, h('b', null, 'Machines'), count, h('span', { class: 'sp' }), pick.node), grid);
  function card(g) {
    const on = g.status === 'running', cpu = bar(0), mem = bar(0), a = h('span'), b = h('span'), up = h('small');
    return { on, node: h('button', { class: `vm ${on ? '' : 'off'}`, type: 'button', onclick: () => app.go('vms', { type: g.type === 'VM' ? 'qemu' : 'lxc', id: g.id, name: g.name }) },
      h('div', { class: 'hd' }, h('span', { class: `dot ${on ? '' : 'off'}` }), h('span', null, g.name), h('small', null, `${g.type} ${g.id}`)),
      on ? [h('div', { class: 'q' }, h('span', null, 'CPU'), cpu.node, a), h('div', { class: 'q' }, h('span', null, 'RAM'), mem.node, b)] : null, up),
    update(next) {
      cpu.update(next.cpu); mem.update(next.mem_percent); put(a, percent(next.cpu)); put(b, percent(next.mem_percent));
      put(up, on ? `up ${lasting(next.uptime)}` : next.status);
    } };
  }
  function update() {
    const all = guests(), list = all.filter((g) => filter === 'all' || (g.status === 'running') === (filter === 'on'));
    const running = all.filter((g) => g.status === 'running').length;
    note(count, 'guests', `${running} of ${all.length} running`);
    if (old('guests')) put(count, `${running} of ${all.length} running, ${old('guests')}`);
    const next = JSON.stringify(list.map((g) => [g.id, g.name, g.status === 'running']));
    if (next !== shape) {
      shape = next; cards.clear();
      for (const g of list) cards.set(g.id, card(g));
      grid.replaceChildren(...(list.length ? [...cards.values()].map((c) => c.node)
        : [h('small', null, all.length ? 'No machine is in this state.' : old('guests') || 'There are no machines yet.')]));
    }
    for (const g of list) cards.get(g.id).update(g);
  }
  return { node, update };
}

export function machine({ type, id, name }) {
  const light = h('span', { class: 'dot' }), word = h('span'), group = chartGroup();
  const view = detail({ page: 'vms', title: name, right: h('span', { class: 'w' }, light, word),
    chartProps: { label: `Processor and memory use of ${name}`, ...FULL, marks: [0, 25, 50, 75, 100] }, onframe: () => { source.run(); draw(); } });
  const source = fetcher(() => `/api/guest/${type}/${id}?timeframe=${view.timeframe}`, () => 3, () => { measure(); draw(); });
  const one = (title) => {
    const d = dial({ size: 96, label: title }), sub = h('small');
    return { d, sub, node: h('div', { class: 'hd' }, d.node, h('span', null, h('b', null, title), sub)) };
  };
  const cpu = one('Processor'), mem = one('Memory');
  view.side.append(cpu.node, mem.node);
  const net = chart({ label: `Network of ${name}`, names: false, group, low: 0, format: mb, axis: (v) => String(+v.toFixed(2)) });
  const period = h('small'), info = h('div', { class: 'fx' });
  view.list.append(h('div', { class: 'hd' }, 'Network', period), h('div', { class: 'hol' }, net.node), info);
  let before = null, speed = null;

  /** The counters only ever grow, so the speed is the difference of two answers. */
  function measure() {
    const s = source.data?.status, t = now();
    if (!s || !isNumber(s.netin)) return;
    if (before && t - before.t >= 1.5 && s.netin >= before.in && s.netout >= before.out) {
      speed = { in: (s.netin - before.in) / (t - before.t), out: (s.netout - before.out) / (t - before.t) };
    }
    if (!before || t - before.t >= 1.5) before = { t, in: s.netin, out: s.netout };
  }
  function draw() {
    const s = source.data?.status || guests().find((g) => g.id === id) || {}, r = source.data?.history || {}, on = s.status === 'running', hour = view.timeframe === 'hour';
    light.classList.toggle('off', !on);
    put(word, source.error ? 'no answer' : on ? `Running, ${lasting(s.uptime)}` : s.status || '');
    word.parentNode.className = `w ${source.error ? 'ca' : on ? 'cok' : ''}`;
    put(view.sub, `${type === 'qemu' ? 'VM' : 'LXC'} ${id}`);
    cpu.d.update({ value: on ? s.cpu : null, text: on ? percent(s.cpu) : '–' }); put(cpu.sub, s.cpus ? `${s.cpus} ${s.cpus === 1 ? 'core' : 'cores'}` : '');
    mem.d.update({ value: on ? s.mem_percent : null, text: on ? percent(s.mem_percent) : '–' }); put(mem.sub, share(s.mem, s.maxmem));
    const line = (key, value) => (hour && on ? withNow(pairs(r.time, r[key]), value) : pairs(r.time, r[key]));
    view.c.update({ ...span(SPANS[view.timeframe]), series: [{ name: 'Memory', colour: 'var(--c3)', points: line('memory', s.mem_percent) }, { name: 'Processor', colour: 'var(--c1)', points: line('cpu', s.cpu) }] });
    net.update({ ...span(SPANS[view.timeframe]), series: [{ name: 'Receiving', colour: 'var(--c1)', points: scaleMB(pairs(r.time, r.netin)) }, { name: 'Sending', colour: 'var(--c2)', points: scaleMB(pairs(r.time, r.netout)) }] });
    put(period, PERIOD[view.timeframe]);
    const key = (colour, text) => [h('i', { class: 'ky', style: { '--c': colour } }), text], disk = s.maxdisk || s.disk_total;
    info.replaceChildren(...facts([[key('var(--c1)', 'Receiving'), on ? rate(speed ? speed.in : latest(pairs(r.time, r.netin))) : '–'],
      [key('var(--c2)', 'Sending'), on ? rate(speed ? speed.out : latest(pairs(r.time, r.netout))) : '–'], ...(disk ? [['Disk', bytes(disk)]] : [])]));
  }
  return { node: view.node, update() { source.run(); if (!source.data) draw(); }, remove() { view.c.remove(); net.remove(); } };
}

// --------------------------------------------------------------- the server

const TASKS = { vzdump: 'Backup of', qmstart: 'Start of', vzstart: 'Start of', qmstop: 'Stop of', vzstop: 'Stop of', qmshutdown: 'Shutdown of', vzshutdown: 'Shutdown of',
  qmreboot: 'Restart of', vzreboot: 'Restart of', qmigrate: 'Move of', vzmigrate: 'Move of', qmsnapshot: 'Snapshot of', vzsnapshot: 'Snapshot of', qmrestore: 'Restore of',
  vzrestore: 'Restore of', qmcreate: 'Creation of', vzcreate: 'Creation of', qmdestroy: 'Removal of', vzdestroy: 'Removal of', aptupdate: 'Update check', pveupdate: 'Update check',
  vncproxy: 'Console of', vncshell: 'Console', termproxy: 'Console', startall: 'Start of all machines', stopall: 'Stop of all machines', imgcopy: 'Copy of a file', download: 'Download',
  zfscrub: 'Storage check', srvreload: 'Service reload', srvrestart: 'Service restart', prune: 'Backup clean-up', prunebackups: 'Backup clean-up' };
function taskName(task) {
  const name = TASKS[task.type] || task.type;
  if (!task.id || !(name.endsWith(' of') || !TASKS[task.type])) return name.replace(/ of$/, '') === 'Backup' ? 'Backup' : name.replace(/ of$/, '');
  return `${name} ${guests().find((g) => String(g.id) === String(task.id))?.name || task.id}`;
}

export function server() {
  const mk = (title) => { const sub = h('small'), body = h('div', { class: 'fx' }), node = h('div', { class: 'pn', 'data-scroll': true }, h('div', { class: 'hd' }, title, sub), body); return { sub, body, node }; };
  const machineBox = mk('Server'), store = mk('Storage'), tasks = mk('Recent tasks');
  for (const box of [machineBox, store, tasks]) box.body.style.setProperty('display', 'contents');
  tasks.node.classList.add('tk');
  let shown = '';
  return { node: h('div', { class: 'bd nod' }, machineBox.node, store.node, tasks.node), update() {
    const snap = state.snapshot, s = system(), age = (source) => ago(snap.sources[source].age), disks = snap.disks || [];
    note(machineBox.sub, 'node', age('node')); note(store.sub, 'storage', age('storage')); note(tasks.sub, 'tasks', age('tasks'));
    const ill = disks.filter((d) => d.health && !/^(PASSED|OK|UNKNOWN)$/i.test(d.health));
    const cpu = (s.cpu_model || '–').replace(/\((R|TM)\)/gi, '').replace(/ CPU| Processor|@.*$/g, '').replace(/^Intel |^AMD /, '').trim();
    const info = [['Proxmox', snap.proxmox.release ? `VE ${snap.proxmox.release}` : '–'], ['Kernel', (s.kversion || '–').replace(/^Linux /, '').split(' ')[0]],
      ['Processor', cpu], ['Threads', s.cpus ? String(s.cpus) : '–'], ['Uptime', lasting(s.uptime)], ['Load', loadText(s.load)],
      ['Drives', disks.length ? `${disks.length}, ${ill.length ? `check ${ill.map((d) => d.path.replace('/dev/', '')).join(', ')}` : 'all healthy'}` : '–'], ['RackDash', snap.version]];
    const pools = snap.storage || [], jobs = (snap.tasks || []).slice(0, 8), next = JSON.stringify([info, pools, jobs, old('storage'), state.config.ui]);
    if (next === shown) return;
    shown = next;
    machineBox.body.replaceChildren(...facts(info));
    if (ill.length) machineBox.body.children[6].lastChild.className = 'cb';
    const waiting = old('storage');
    store.body.replaceChildren(waiting ? h('div', { class: 'stl' }, icon('clock'), waiting === 'no answer' ? 'No answer yet.' : 'The storage does not answer. Values may be old.') : '',
      ...pools.slice().sort((a, b) => b.percent - a.percent).map((p) => h('div', null, h('div', { class: 'kv' }, h('b', null, p.name), h('small', null, share(p.used, p.total))), bar(p.percent).node)));
    if (!pools.length && !waiting) store.body.append(h('small', null, 'No storage is reported.'));
    const today = day(new Date());
    tasks.body.replaceChildren(...(jobs.length ? jobs.map((t) => {
      const date = new Date(t.start * 1000), running = !t.end, failed = !running && !t.ok;
      return h('div', { class: 'kv', title: failed ? t.status : '' }, h('b', { class: failed ? 'cb' : '' }, icon(failed ? 'warn' : running ? 'clock' : 'ok'), `${taskName(t)}${failed ? ' failed' : running ? ' is running' : ''}`),
        h('small', null, day(date) === today ? clock(date, is24()) : day(date).slice(0, 6)));
    }) : [h('small', null, 'No task has run lately.')]));
  } };
}
