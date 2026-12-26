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
    await until(() => page.run('Boolean(state.config)'));
    return page;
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
  async show(name) { await this.run(`showPage('${name}'); poll()`); await sleep(250); }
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
  check('the screen is unlocked', Boolean(await until(() => screen.run('poll().then(() => !state.snapshot.access.locked)'))));
  await screen.run("patchUi({ theme: 'nord' })");
  check('a change on it is saved without a question', Boolean(await until(async () =>
    (await (await fetch(`${BASE}/api/config`)).json()).ui.theme === 'nord')));
  await screen.call('Page.reload');
  await until(() => screen.run('Boolean(state.config)'));
  check('it stays unlocked when the page is loaded again',
    await screen.run('poll().then(() => state.snapshot.access.locked)'), false);

  console.log('every page at 1280 x 400');
  await send(`${BASE}/api/config`, 'PUT', { homeassistant: { url: `http://127.0.0.1:${FAN}/api/state` } }, KEY);
  await screen.call('Page.reload');                       // as the page itself does after this change
  await until(() => screen.run('Boolean(state.config && state.config.homeassistant.url)'));
  for (const name of ['overview', 'performance', 'temps', 'vms', 'proxmox', 'settings', 'homeassistant']) {
    await screen.show(name);
    check(`${name}: visible and inside the panel`, await screen.run(`(() => {
      const box = document.getElementById('page-${name}').getBoundingClientRect(), root = document.scrollingElement;
      return [box.width > 1000, box.height > 300, box.right <= 1280 + 3, box.bottom <= 400 + 3,   // pixel shift moves it a little
              root.scrollWidth <= 1280, root.scrollHeight <= 400]; })()`), Array(6).fill(true));
    await screen.shot(name);
  }
  check('the Home Assistant frame is 1204 x 340', await screen.run(`(() => {
    const r = document.getElementById('ha-frame').getBoundingClientRect();
    return [Math.round(r.width), Math.round(r.height)]; })()`), [1204, 340]);
  await screen.show('overview');
  check('all well: green, no message', await screen.run(
    "[document.getElementById('conn-dot').className, document.getElementById('banner').hidden]"), ['dot on', true]);
  check('a two-wire fan is not counted as turning', await screen.has('#overview-strip', '2 turning · 1 2-wire'));

  console.log('old values (R2, R7, R8)');
  await simulate({ fail: ['storage'], cut: ['guests'] },
    (s) => s.sources.storage.stale && s.sources.guests.stale);
  await screen.show('proxmox');
  check('storage shows its age', /^\d+ (s|min) old$/.test(await screen.text('#pve-storage-tag')));
  check('and still its values', (await screen.text('#pve-storage')).includes('local-lvm'));
  check('tasks go on as usual', (await screen.text('#pve-tasks-tag')).includes('old'), false);
  check('the lamp is not green', await screen.run("document.getElementById('conn-dot').className"), 'dot warn');
  check('the message names the cause', await screen.has('#banner', 'cut off'));
  await screen.shot('old-values');
  await screen.show('vms');
  check('a cut-off answer: the guests stay, with their age',
    [(await screen.text('#vm-count')).endsWith('old'), await screen.run("document.querySelectorAll('#vm-grid .vm').length > 5")],
    [true, true]);
  await simulate({}, (s) => s.status.level === 'ok');
  check('and all is well again', Boolean(await until(() => screen.run(
    "poll().then(() => document.getElementById('banner').hidden)"))));

  console.log('fans (R6, R+2, R+7)');
  await simulate({ stopped: [2] }, (s) => s.temps.count.stopped === 1);
  await screen.show('overview');
  check('a stopped fan is named', await screen.has('#overview-strip .stat.bad', 'Rear'));
  check('in red', await screen.run(`getComputedStyle(document.querySelector('.stat.bad .stat-value')).color
    === (() => { const i = document.createElement('i'); i.style.color = 'var(--bad)'; document.body.append(i);
                 const c = getComputedStyle(i).color; i.remove(); return c; })()`));
  check('only one counts as turning', await screen.has('#overview-strip .stat.bad', '1 turning · 1 2-wire'));
  check('the message says it too', await screen.has('#banner', 'Rear has stopped'));
  await screen.shot('stopped-fan');
  await screen.show('temps');
  check('on the Temps page as well', [await screen.has('#temps-fans .fan.bad', 'stopped'),
    await screen.has('#temps-fans .fan:nth-child(3)', '2-wire')], [true, true]);
  await simulate({}, (s) => s.temps.count.stopped === 0);

  await screen.run('openFan(1); poll()');
  check('a manual speed is offered with an end', await screen.run(
    "[...document.querySelectorAll('#fd-mode button')].filter((b) => !b.hidden).map((b) => b.textContent)"),
    ['Curve', '30 min', '1 h', '4 h']);
  await screen.click('#fd-mode button[data-seconds="1800"]');
  check('the end is shown', await screen.has('#fd-reason', 'manual until'));
  const left = await until(async () => {
    const fan = (await (await fetch(`${BASE}/api/state`)).json()).temps.fans[0];
    return fan.manual && fan.until - Date.now() / 1000;
  });
  check('and the fan program has it', left > 1700 && left <= 1801);
  check('everything fits', await screen.run(`(() => { const side = document.querySelector('#fan-detail .detail-side');
    return side.scrollWidth <= side.clientWidth && side.scrollHeight <= side.clientHeight && document.scrollingElement.scrollHeight <= 400; })()`));
  await screen.shot('manual');
  await screen.click('#fd-mode button[data-mode="curve"]');
  check('back to the curve', Boolean(await until(async () =>
    !(await (await fetch(`${BASE}/api/state`)).json()).temps.fans[0].manual)));

  await simulate({ api: 1 }, (s) => s.temps.api === 1);
  await screen.run('state.fanPending = null; openFan(3); poll()');
  check('version 1: no speed signal, and never "turning"', await screen.has('#fd-kv', 'no speed signal'));
  check('version 1: manual is not offered, with the reason', [await screen.run(
    "document.querySelector('#fd-mode button[data-seconds]').hidden"), await screen.has('#fd-manual-note', 'version 2')],
    [true, true]);
  await screen.shot('version-1-fan');
  await simulate({ api: 9 }, (s) => s.temps.api === 9);
  await screen.run('closeFan(); poll()');
  check('an unknown version is shown with a notice', await screen.has('#banner', 'newer'));
  await simulate({}, (s) => s.temps.api === 2);
  check('no errors in the page', screen.errors, []);

  console.log('another device');
  const other = join(directory, 'other');
  mkdirSync(other);
  start(chrome, [...headless(other), `${BASE}/`]);
  const laptop = await Page.open(await profilePort(other), BASE);
  const theme = () => fetch(`${BASE}/api/config`).then((r) => r.json()).then((c) => c.ui.theme);
  await laptop.run("void patchUi({ theme: 'ember' })");
  check('a change asks for the key', await laptop.has('.ask h2', 'needs the key'));
  check('nothing is saved yet', await theme(), 'nord');
  await laptop.shot('key');
  await laptop.run("document.querySelector('.ask input').value = 'wrong'");
  await laptop.click('.ask-buttons button:last-child');
  check('a wrong key is said', await laptop.has('.ask p', 'not correct'));
  await laptop.run(`document.querySelector('.ask input').value = '${KEY}'`);
  await laptop.click('.ask-buttons button:last-child');
  check('the right one saves the change', Boolean(await until(async () => await theme() === 'ember')));

  await laptop.run("state.config.revision = 'older'; void patchUi({ theme: 'ice' })");
  check('settings changed elsewhere: it asks', await laptop.has('.ask h2', 'changed elsewhere'));
  check('and does not save', await theme(), 'ember');
  await laptop.click('.ask-buttons button:last-child');
  check('unless told to', Boolean(await until(async () => await theme() === 'ice')));
  check('no errors in the page', laptop.errors, []);

  simulator.kill('SIGTERM');
  await simulator.ended;
  await laptop.run('poll()');
  check('without the service the page says so', [await laptop.has('#banner', 'Cannot reach'),
    await laptop.run("document.getElementById('conn-dot').className")], [true, 'dot off']);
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
