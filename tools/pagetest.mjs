#!/usr/bin/env node
/* Tests of the page in a real browser at the size of the panel, 1280 x 400.
 *
 *   node tools/pagetest.mjs                 all of them
 *   node tools/pagetest.mjs --shots DIR     and keep a picture of each page
 *
 * It needs Node 22 and Chrome or Chromium, and nothing from npm: the browser
 * is driven through its DevTools protocol. Without a browser the tests are
 * skipped and say so; with REQUIRE_CHROME=1, as in CI, that is a failure.
 * CHROME and PYTHON name other programs, PAGETEST_PORT another first port.
 */

import { spawn, execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { LAYOUT, TOUCH, DIALS } from './browser.mjs';

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const PORT = Number(process.env.PAGETEST_PORT || 8407);
const PVE = 18006, FAN = 18899;
const PYTHON = process.env.PYTHON || 'python3';
const KEY = 'devsim-key', SCREEN_KEY = 'abcde-fghjk-mnpqr-stvwx-23456';
const BASE = `http://127.0.0.1:${PORT}`;
const shots = process.argv.includes('--shots') ? process.argv[process.argv.indexOf('--shots') + 1] : null;

function findChrome() {
  const names = ['google-chrome-stable', 'google-chrome', 'chromium', 'chromium-browser'];
  const places = [process.env.CHROME, '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    ...(process.env.PATH || '').split(':').flatMap((dir) => names.map((name) => join(dir, name)))];
  return places.find((place) => place && existsSync(place));
}

const chrome = findChrome();
if (!chrome) {
  const required = process.env.REQUIRE_CHROME === '1';
  console.log(`page tests ${required ? 'FAILED' : 'SKIPPED'}: no Chrome or Chromium was found`);
  process.exit(required ? 1 : 0);
}

const version = execFileSync(PYTHON, ['-c', 'import sys; print(*sys.version_info[:2])'], { encoding: 'utf8' }).split(' ').map(Number);
if (version[0] < 3 || version[1] < 11) {
  console.log(`page tests FAILED: they need Python 3.11 or newer; ${PYTHON} is ${version.join('.')}. Name another one with PYTHON=...`);
  process.exit(1);
}

const failures = [];
let checks = 0;
function check(name, actual, expected = true) {
  checks += 1;
  const good = JSON.stringify(actual) === JSON.stringify(expected);
  console.log(good ? `  ok   ${name}`
    : `  FAIL ${name}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
  if (!good) failures.push(name);
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(test, seconds = 10) {
  const end = Date.now() + seconds * 1000;
  for (;;) {
    try { const value = await test(); if (value) return value; } catch (_) { /* not yet */ }
    if (Date.now() > end) return null;
    await sleep(100);
  }
}

const send = (url, method, body, key) => fetch(url, { method, body: JSON.stringify(body),
  headers: { 'Content-Type': 'application/json', ...(key ? { Authorization: `Bearer ${key}` } : {}) } })
  .then((response) => response.json());
/** Switch the faults of the simulator and wait until the dashboard sees them. */
async function simulate(switches, seen) {
  await send(`http://127.0.0.1:${PVE}/devsim`, 'PUT',
    { fail: [], cut: [], stopped: [], two_wire: [3], api: 2, ...switches });
  await send(`${BASE}/api/refresh`, 'POST', {}, KEY);
  const reached = await until(async () => seen(await (await fetch(`${BASE}/api/state`)).json()), 25);
  if (!reached) check(`the simulator reached ${JSON.stringify(switches)}`, false);
}

/** One browser window. */
class Page {
  static async open(port, match) {
    const target = await until(async () => (await (await fetch(`http://127.0.0.1:${port}/json`)).json())
      .find((item) => item.type === 'page' && item.url.startsWith(match)), 20);
    if (!target) throw new Error(`no window at ${match}`);
    const page = new Page();
    page.errors = []; page.waiting = new Map(); page.last = 0;
    page.socket = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { page.socket.onopen = resolve; page.socket.onerror = reject; });
    page.socket.onmessage = ({ data }) => {
      const message = JSON.parse(data);
      if (message.id) { page.waiting.get(message.id)(message); page.waiting.delete(message.id); }
      if (message.method === 'Runtime.exceptionThrown') {
        const detail = message.params.exceptionDetails;
        page.errors.push((detail.exception && detail.exception.description) || detail.text);
      }
      if (message.method === 'Log.entryAdded' && message.params.entry.source === 'security') {
        page.errors.push(message.params.entry.text);
      }
    };
    await page.call('Runtime.enable');
    await page.call('Log.enable');
    await page.call('Emulation.setDeviceMetricsOverride',
      { width: 1280, height: 400, deviceScaleFactor: 1, mobile: false });
    await page.ready();
    return page;
  }

  /** After each loading: `T` is the core of the page, the same one the page uses. */
  async ready(test = 'true') {
    const good = await until(() => this.run(`import('/core.js').then((core) => { window.T = core;
      return Boolean(core.state.config && document.querySelector('.bd') && (${test})); })`));
    if (!good) throw new Error(`the page did not get ready: ${test}\n${this.errors.join('\n')}`);
  }

  async call(method, params = {}) {
    const id = ++this.last;
    const answer = new Promise((resolve) => this.waiting.set(id, resolve));
    this.socket.send(JSON.stringify({ id, method, params }));
    const message = await answer;
    if (message.error) throw new Error(`${method}: ${message.error.message}`);
    return message.result;
  }

  async run(expression) {
    const { result, exceptionDetails } = await this.call('Runtime.evaluate',
      { expression, awaitPromise: true, returnByValue: true });
    if (exceptionDetails) throw new Error(exceptionDetails.exception.description);
    return result.value;
  }

  text(selector) { return this.run(`(document.querySelector(${JSON.stringify(selector)}) || {}).textContent`); }
  has(selector, words, seconds) {
    return until(async () => (await this.text(selector) || '').includes(words), seconds).then(Boolean);
  }
  /** Click with the mouse, at the middle of what is visible there. */
  async click(selector) {
    const at = await this.run(`(() => { const node = document.querySelector(${JSON.stringify(selector)});
      node.scrollIntoView({ block: 'nearest' }); const r = node.getBoundingClientRect();
      return { x: r.x + r.width / 2, y: r.y + r.height / 2 }; })()`);
    for (const type of ['mousePressed', 'mouseReleased']) {
      await this.call('Input.dispatchMouseEvent', { type, ...at, button: 'left', clickCount: 1 });
    }
  }
  async show(name, sub = null) {
    await this.run(`T.app.go('${name}', ${JSON.stringify(sub)}); T.app.poll()`); await sleep(450);
  }
  /** Nothing cut off, nothing outside, nothing too small for a finger. */
  async fits(name) {
    check(`${name}: nothing is cut off, every button is large enough`,
      [await this.run(LAYOUT), await this.run(TOUCH), await this.run('document.scrollingElement.scrollHeight - innerHeight')], [[], [], 0]);
  }
  async shot(name) {
    if (!shots) return;
    mkdirSync(shots, { recursive: true });
    const { data } = await this.call('Page.captureScreenshot');
    writeFileSync(join(shots, `${name}.png`), Buffer.from(data, 'base64'));
  }
}

const directory = mkdtempSync(join(tmpdir(), 'rackdash-page-'));
const children = [];
function start(command, args, options = {}) {
  // A group of its own, so that the helpers of the browser can be ended with it.
  const child = spawn(command, args, { stdio: ['ignore', 'pipe', 'pipe'], detached: true, ...options });
  child.output = '';
  for (const stream of [child.stdout, child.stderr]) stream.on('data', (data) => { child.output += data; });
  child.ended = new Promise((resolve) => child.on('exit', resolve));
  children.push(child);
  return child;
}
const profilePort = (profile) => until(() => Number(readFileSync(join(profile, 'DevToolsActivePort'), 'utf8')
  .split('\n')[0]), 20);
const headless = (profile) => ['--headless=new', '--remote-debugging-port=0', `--user-data-dir=${profile}`,
  '--no-first-run', '--no-default-browser-check', '--window-size=1280,400',
  // GitHub's runners do not allow Chrome's own sandbox.
  ...(process.env.CI ? ['--no-sandbox'] : [])];

async function main() {
  const simulator = start(PYTHON, [join(ROOT, 'tools/devsim.py'), '--port', String(PORT),
    '--pve-port', String(PVE), '--fan-port', String(FAN), '--config', join(directory, 'config.json')]);
  const ready = await until(async () => (await (await fetch(`${BASE}/api/state`)).json()).status.level === 'ok', 20);
  if (!ready) throw new Error(`the simulator did not start:\n${simulator.output}`);

  console.log('the touchscreen, started by its launcher');
  const access = JSON.parse(readFileSync(join(directory, 'access.json'), 'utf8'));
  access.kiosk_hash = execFileSync(PYTHON, ['-c',
    'import sys; sys.path.insert(0, sys.argv[1]); from rackdash.guard import hash_key; print(hash_key(sys.stdin.read()))',
    ROOT], { input: SCREEN_KEY, encoding: 'utf8' }).trim();
  writeFileSync(join(directory, 'access.json'), JSON.stringify(access));
  writeFileSync(join(directory, 'screen.key'), SCREEN_KEY);
  const profile = join(directory, 'screen');
  mkdirSync(profile);
  const unit = readFileSync(join(ROOT, 'systemd/rackdash-kiosk.service'), 'utf8').replaceAll('\\\n', ' ');
  // The options of the unit, without those that need the panel's own display.
  const options = /__BROWSER__(.*)/.exec(unit)[1].trim().split(/\s+/)
    .filter((option) => !/ozone|user-data-dir/.test(option));
  start(PYTHON, ['-m', 'rackdash.kiosk', '--key', join(directory, 'screen.key'), '--port', String(PORT), '--',
    chrome, ...options, ...headless(profile)], { cwd: ROOT, env: { ...process.env, XDG_RUNTIME_DIR: directory } });
  const screen = await Page.open(await profilePort(profile), BASE);
  check('the local start page led to the dashboard, and the key is gone from the address',
    await screen.run('location.href'), `${BASE}/?kiosk=1`);
  check('also from the history of the window', await screen.run('history.length'), 1);
  const processes = execFileSync('ps', ['-Ao', 'args'], { encoding: 'utf8', maxBuffer: 1 << 26 });
  check('the key is not in the list of processes', processes.includes(SCREEN_KEY), false);
  check('and not in the log', simulator.output.includes(SCREEN_KEY), false);
  const ui = () => fetch(`${BASE}/api/config`).then((answer) => answer.json()).then((config) => config.ui);
  check('the screen is unlocked', Boolean(await until(() => screen.run('T.app.poll().then(() => !T.state.snapshot.access.locked)'))));
  await screen.run("T.app.patchUi({ accent: '#ff8800' })");
  check('a change on it is saved without a question', Boolean(await until(async () => (await ui()).accent === '#ff8800')));
  check('and is in use', await screen.run("document.documentElement.style.getPropertyValue('--acc')"), '#ff8800');
  await screen.call('Page.reload');
  await screen.ready();
  check('it stays unlocked when the page is loaded again',
    await screen.run('T.app.poll().then(() => T.state.snapshot.access.locked)'), false);

  console.log('before a key for other devices exists');
  const file = join(directory, 'access.json'), complete = readFileSync(file, 'utf8'), { key_hash: _, ...reduced } = JSON.parse(complete);
  writeFileSync(file, JSON.stringify(reduced));
  // The session is gone, and this page was opened with the key of the screen.
  await screen.call('Page.navigate', { url: 'about:blank' });
  await screen.call('Page.navigate', { url: `${BASE}/?kiosk=1#k=${SCREEN_KEY}` });
  await screen.ready();
  await screen.run("fetch('/api/lock', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })");
  await screen.run("T.app.patchUi({ accent: '#00cc50' })");
  check('the screen unlocks itself again', Boolean(await until(async () => (await ui()).accent === '#00cc50')));
  check('without a message', await screen.run("document.querySelectorAll('dialog').length"), 0);
  // Any other browser is refused, and does not go on showing what was not saved.
  await screen.call('Page.navigate', { url: `${BASE}/?kiosk=1` });
  await screen.ready();
  await screen.run("fetch('/api/lock', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })");
  await screen.run("T.app.go('settings', { tab: 'theme' }); T.app.patchUi({ accent: '#ff1f1f' })");
  check('a screen without its key is told how to get one', await screen.has('.dlg .cmd', 'rackdash key --new'));
  check('and shows what is really stored', [await screen.run('T.state.config.ui.accent'), await screen.run("document.documentElement.style.getPropertyValue('--acc')")], ['#00cc50', '#00cc50']);
  await screen.click('.dlg .go');
  writeFileSync(file, complete);
  await screen.call('Page.navigate', { url: 'about:blank' });
  await screen.call('Page.navigate', { url: `${BASE}/?kiosk=1#k=${SCREEN_KEY}` });
  await screen.ready();
  await until(() => screen.run('T.app.poll().then(() => !T.state.snapshot.access.locked)'));

  console.log('every page at 1280 x 400, in black and in white');
  check('without an address there is no Home page', await screen.run("[...document.querySelectorAll('.rail button')].filter((b) => !b.hidden).length"), 6);
  await send(`${BASE}/api/config`, 'PUT', { homeassistant: { url: `http://127.0.0.1:${FAN}/api/state` } }, KEY);
  await screen.call('Page.reload');                       // as the page itself does after this change
  await screen.ready('core.state.config.homeassistant.url');
  const every = [['overview'], ['performance'], ['performance', { usage: 'cpu' }], ['performance', { usage: 'mem' }], ['performance', { usage: 'net' }],
    ['temps'], ['temps', { fan: 1 }], ['temps', { fan: 3 }], ['vms'], ['vms', { type: 'qemu', id: 102, name: 'docker-host' }], ['proxmox'],
    ...['theme', 'screen', 'care', 'connections', 'about'].map((tab) => ['settings', { tab }])];
  for (const surface of ['light', 'dark']) {
    await screen.run(`T.app.patchUi({ surface: '${surface}' })`);
    for (const [name, sub] of every) {
      await screen.show(name, sub);
      const title = `${surface}-${name}${sub ? `-${Object.values(sub)[0]}` : ''}`;
      await screen.fits(title);
      await screen.shot(title);
    }
  }
  check('the settings need no scrolling', await screen.run(`(async () => { const long = [];
    for (const tab of ['theme', 'screen', 'care', 'connections', 'about']) { T.app.go('settings', { tab });
      for (const box of document.querySelectorAll('.thm .pn')) if (box.scrollHeight > box.clientHeight + 1) long.push(tab); }
    return long; })()`), []);
  await screen.show('homeassistant');
  check('the Home Assistant frame is 1204 x 340', await screen.run(`(() => {
    const r = document.querySelector('.ha').getBoundingClientRect();
    return [Math.round(r.width), Math.round(r.height)]; })()`), [1204, 340]);
  await screen.show('overview');
  check('it stays loaded in the background', await screen.run("[document.querySelectorAll('.ha').length, document.querySelector('.ha').hidden]"), [1, true]);
  check('all well: green, in words', [await screen.run("document.querySelector('.top .dot').className"), await screen.text('.st b')], ['dot ', 'All in order']);
  check('a two-wire fan is shown as one', await screen.has('.fd3 .f:nth-child(3) small', '2-wire fan'));
  check('a long value stays within the middle of a dial', await screen.run(DIALS), []);
  check('six dials', await screen.run("document.querySelectorAll('.ov .gd').length"), 6);

  console.log('settings by hand');
  await screen.show('settings', { tab: 'theme' });
  await screen.click('.sws button[aria-label="Purple"]');
  check('an accent colour is used at once and stored', [await screen.run("document.documentElement.style.getPropertyValue('--acc')"),
    Boolean(await until(async () => (await ui()).accent === '#a033ff'))], ['#a033ff', true]);
  await screen.click('.svd .e');
  check('and kept as a favourite', Boolean(await until(async () => (await ui()).favorites.includes('#a033ff'))));
  await screen.show('settings', { tab: 'screen' });
  await screen.click('.pick button:nth-child(2)');         // the processor is taken off the start page
  check('a dial can be taken off the start page', Boolean(await until(async () => {
    const list = (await ui()).overview_dials; return list && !list.includes('cpu') && list.length === 5; })));
  await screen.show('overview');
  check('and is gone there', await screen.run("[...document.querySelectorAll('.ov .gd p')].map((p) => p.textContent).includes('CPU')"), false);
  await screen.run('T.app.patchUi({ overview_dials: null })');
  await screen.show('settings', { tab: 'care' });
  await screen.click('.thm .pn:nth-child(3) .swt');
  check('dark hours are switched on with usual times', Boolean(await until(async () => {
    const now = await ui(); return now.sleep_from === '23:00' && now.sleep_to === '07:00'; })));
  await screen.fits('dark hours');
  await screen.run("T.app.patchUi({ sleep_from: '', sleep_to: '' })");

  console.log('old values (R2, R7, R8)');
  await simulate({ fail: ['storage'], cut: ['guests'] },
    (s) => s.sources.storage.stale && s.sources.guests.stale);
  await screen.show('proxmox');
  check('storage shows its age', /^\d+ (s|min) old$/.test(await screen.text('.nod .pn:nth-child(2) .hd small')));
  check('and still its values', (await screen.text('.nod .pn:nth-child(2)')).includes('local-lvm'));
  check('tasks go on as usual', (await screen.text('.nod .pn:nth-child(3) .hd small')).includes('old'), false);
  check('the lamp is not green', await screen.run("document.querySelector('.top .dot').className"), 'dot am');
  await screen.shot('old-values');
  await screen.show('vms');
  check('a cut-off answer: the machines stay, with their age',
    [(await screen.text('.vms .hx small')).endsWith('old'), await screen.run("document.querySelectorAll('.vm').length > 5")], [true, true]);
  check('after a second attempt the message names the cause', await screen.has('.flt', 'cut off', 30));
  await screen.fits('old values');
  await simulate({}, (s) => s.status.level === 'ok');
  check('and all is well again', Boolean(await until(() => screen.run(
    "T.app.poll().then(() => document.querySelector('.flt').hidden)"))));

  console.log('fans (R6, R+2, R+7)');
  await simulate({ stopped: [2] }, (s) => s.temps.count.stopped === 1);
  await screen.show('overview');
  check('a stopped fan is named', await screen.has('.st b', 'Rear has stopped'));
  check('in red, with a sign', await screen.run(`(() => { const i = document.createElement('i'); i.style.color = 'var(--bad)'; document.body.append(i);
    const red = getComputedStyle(i).color; i.remove();
    return [getComputedStyle(document.querySelector('.st b')).color === red, document.querySelectorAll('.fdr.bad svg').length]; })()`), [true, 1]);
  check('the other fans are not marked', await screen.run("document.querySelectorAll('.fdr').length"), 3);
  await screen.shot('stopped-fan');
  await screen.click('.st');
  check('a tap gives the next steps', await screen.has('.dlg', 'whether something blocks it'));
  await screen.fits('next steps');
  await screen.click('.dlg .bt');
  check('and leads to the fan', await screen.has('.fan .l .hd', 'Rear'));
  check('which says it as well', await screen.has('.fan .m .hd small', 'stands still'));
  check('the message is on every page', await screen.has('.flt', 'Rear has stopped'));
  await simulate({}, (s) => s.temps.count.stopped === 0);

  await screen.show('temps', { fan: 1 });
  await screen.click('.fan .l .sgm button:last-child');
  check('a manual speed has an end at first', [await screen.has('.fan .m .hd small', 'until'), await screen.run(
    "[...document.querySelectorAll('.fan .m .chs .bt')].map((b) => b.textContent)")], [true, ['30 min', '1 h', '4 h', 'No limit']]);
  const fan = async () => (await (await fetch(`${BASE}/api/state`)).json()).temps.fans[0];
  await screen.click('.fan .m .chs .bt');
  const left = await until(async () => { const f = await fan(), rest = f.manual && f.until - Date.now() / 1000; return rest < 1801 && rest; });
  check('and the fan program has it', left > 1700 && left <= 1801);
  await screen.run("document.querySelector('.fan .dl').focus()");
  const before = Math.round((await fan()).duty);
  for (let i = 0; i < 5; i++) await screen.call('Input.dispatchKeyEvent', { type: 'keyDown', key: 'ArrowUp', code: 'ArrowUp', windowsVirtualKeyCode: 38 });
  check('the dial changes it', Boolean(await until(async () => Math.abs((await fan()).duty - before - 5) <= 1)));
  check('and the end stays', (await fan()).until - Date.now() / 1000 <= left);
  await screen.fits('manual speed');
  await screen.shot('manual');
  // Every fan has its own time.
  const lit = (word) => until(() => screen.run(`document.querySelector('.fan .m .chs .cur')?.textContent === '${word}'`));
  await screen.show('temps', { fan: 2 });
  await screen.click('.fan .l .sgm button:last-child');
  await until(async () => (await (await fetch(`${BASE}/api/state`)).json()).temps.fans[1].manual);
  await screen.click('.fan .m .chs .bt:last-child');
  const both = async () => (await (await fetch(`${BASE}/api/state`)).json()).temps.fans.slice(0, 2).map((f) => [f.manual_seconds, f.permanent]);
  check('two fans have two times', [Boolean(await until(async () => (await both())[1][1])), (await both())[0]], [true, [1800, false]]);
  check('no limit is shown', [Boolean(await lit('No limit')), await screen.has('.fan .m .hd small', 'until you press Curve')], [true, true]);
  await screen.fits('manual speed without a limit');
  await screen.shot('manual-no-limit');
  await screen.click('.fan .l .sgm button:first-child');
  await until(async () => !(await both())[1][1]);
  await screen.show('temps', { fan: 1 });
  check('the first fan still shows its own', Boolean(await lit('30 min')));
  await screen.click('.fan .l .sgm button:first-child');
  check('back to the curve', Boolean(await until(async () => !(await fan()).manual)));

  await simulate({ no_limit: false }, (s) => s.temps.manual.no_limit === false);
  await sleep(6200);
  await screen.click('.fan .l .sgm button:last-child');
  check('a fan program before 2.1: no choice without a limit', Boolean(await until(() => screen.run(
    "[...document.querySelectorAll('.fan .m .chs .bt')].map((b) => b.textContent).join() === '30 min,1 h,4 h'"))));
  await screen.click('.fan .l .sgm button:first-child');
  await until(async () => !(await fan()).manual);

  await simulate({ api: 1 }, (s) => s.temps.api === 1);
  await sleep(6200);                                      // a change is held for six seconds
  await screen.show('temps', { fan: 3 });
  check('version 1: no speed signal, and never "turning"', await screen.has('.fan .dl small', 'no speed signal'));
  check('version 1: manual is not offered, with the reason', [await screen.run(
    "document.querySelector('.fan .l .sgm button:last-child').disabled"), await screen.has('.fan .m .chs', 'version 2')], [true, true]);
  await screen.fits('version 1 of the fan program');
  await simulate({ api: 9 }, (s) => s.temps.api === 9);
  await screen.show('temps');
  check('an unknown version is shown with a notice', await screen.has('.flt', 'newer'));
  await simulate({}, (s) => s.temps.api === 2);

  console.log('care of the screen');
  const idle = (seconds, changes = {}) => screen.run(`T.app.patchUi(${JSON.stringify(changes)}); T.state.lastTouch = Date.now() - ${seconds * 1000}`);
  const saver = (kind) => until(() => screen.run(kind ? `!document.getElementById('saver').hidden && document.getElementById('saver').dataset.kind === '${kind}'`
    : "document.getElementById('saver').hidden"));
  await screen.show('overview');
  await idle(90, { saver_after: 60 });
  check('the screensaver starts', Boolean(await saver('idle')));
  check('with clock and status', [await screen.has('.sv p', 'All in order'), await screen.has('.sv small', 'CPU')], [true, true]);
  await screen.shot('screensaver');
  await screen.click('.rail button:nth-child(4)');
  check('the tap that wakes it does nothing else', [Boolean(await saver(null)), await screen.run('T.state.page')], [true, 'overview']);
  await idle(90); await saver('idle');
  await simulate({ stopped: [2] }, (s) => s.temps.count.stopped === 1);
  check('a fault wakes the screen', Boolean(await saver(null)));
  await idle(90);
  check('it rests again, and the fault stays readable', [Boolean(await saver('idle')), await screen.has('.sv p.bad', 'Rear has stopped')], [true, true]);
  await idle(200, { sleep_from: '00:00', sleep_to: '23:59' });
  check('in the dark hours only a red line is left', [Boolean(await saver('night')), await screen.run(
    "[...document.querySelectorAll('.sv .cd > *')].filter((n) => !n.hidden).map((n) => n.className)")], [true, ['night']]);
  await screen.shot('dark-hours');
  await idle(200, { wake_on_fault: false });
  check('or nothing, when a fault is not to wake it', Boolean(await until(() => screen.run("document.querySelector('.sv .night').hidden"))));
  await simulate({}, (s) => s.temps.count.stopped === 0);
  await idle(0, { sleep_from: '', sleep_to: '', wake_on_fault: true, saver_after: 0, rotate_seconds: 10 });
  await saver(null);
  await screen.run('T.state.rotateAt = 0');
  check('the page changes by itself', Boolean(await until(() => screen.run("T.state.page === 'performance'"))));
  await screen.show('performance', { usage: 'cpu' });
  await screen.run('T.state.rotateAt = 0'); await sleep(1500);
  check('but not away from something that was opened', await screen.run("document.querySelectorAll('.dt').length"), 1);
  await screen.run('T.app.patchUi({ rotate_seconds: 0, saver_after: 600 })');
  check('no errors in the page', screen.errors, []);

  console.log('another device');
  const other = join(directory, 'other');
  mkdirSync(other);
  start(chrome, [...headless(other), `${BASE}/`]);
  const laptop = await Page.open(await profilePort(other), BASE);
  const accent = async () => (await ui()).accent;
  await laptop.run("void T.app.patchUi({ accent: '#111111' })");
  check('a change asks for the key', await laptop.has('.dlg .big', 'Unlock changes'));
  check('nothing is saved yet', await accent(), '#a033ff');
  await laptop.shot('key');
  await laptop.run("document.querySelector('.dlg input').value = 'wrong'");
  await laptop.click('.dlg .go');
  check('a wrong key is said', await laptop.has('.dlg [role=alert]', 'not correct'));
  await laptop.run(`document.querySelector('.dlg input').value = '${KEY}'`);
  await laptop.click('.dlg .go');
  check('the right one saves the change', Boolean(await until(async () => await accent() === '#111111')));
  check('the touchscreen follows', Boolean(await until(() => screen.run("T.state.config.ui.accent === '#111111'"))));

  await laptop.run("T.state.config.revision = 'older'; void T.app.patchUi({ accent: '#222222' })");
  check('settings changed elsewhere: it asks', await laptop.has('.dlg .big', 'changed elsewhere'));
  check('and does not save', await accent(), '#111111');
  await laptop.click('.dlg .go');
  check('unless told to', Boolean(await until(async () => await accent() === '#222222')));

  console.log('a phone');
  await laptop.call('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
  await laptop.call('Emulation.setTouchEmulationEnabled', { enabled: true });
  for (const [name, sub] of every) {
    await laptop.show(name, sub);
    const title = `phone-${name}${sub ? `-${Object.values(sub)[0]}` : ''}`;
    check(`${title}: nothing is cut off, every button is large enough`, [await laptop.run(LAYOUT), await laptop.run(TOUCH)], [[], []]);
    await laptop.shot(title);
  }
  check('no errors in the page', laptop.errors, []);

  simulator.kill('SIGTERM');
  await simulator.ended;
  await laptop.run('T.app.poll()');
  check('without the service the page says so', [await laptop.has('.flt', 'cannot be reached'),
    await laptop.run("document.querySelector('.top .dot').className")], [true, 'dot bad']);
}

const end = (child, signal) => { try { process.kill(-child.pid, signal); } catch (_) { /* gone */ } };
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => {
    for (const child of children) end(child, 'SIGKILL');
    rmSync(directory, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
    process.exit(1);
  });
}

let status = 0;
try {
  await main();
} catch (error) {
  failures.push(String(error.stack || error));
} finally {
  for (const child of children) end(child, 'SIGTERM');
  await Promise.race([Promise.all(children.map((child) => child.ended)), sleep(5000)]);
  for (const child of children) end(child, 'SIGKILL');
  rmSync(directory, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
}
if (failures.length) {
  console.log(`\n${failures.length} failure(s):\n${failures.map((text) => `  - ${text}`).join('\n')}`);
  status = 1;
} else {
  console.log(`\nall page tests passed: ${checks} checks`);
}
process.exit(status);
