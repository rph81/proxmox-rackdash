# proxmox-rackdash

[![tests](https://github.com/rph81/proxmox-rackdash/actions/workflows/test.yml/badge.svg)](https://github.com/rph81/proxmox-rackdash/actions/workflows/test.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python: 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)

*Package and service name: `rackdash`*

A Proxmox VE dashboard for a rack-mounted touchscreen, built for a **GeeekPi
7.84" 1280x400** panel in a DeskPi RackMate on a **Raspberry Pi 5**.

It shows CPU, memory, disk and network for the host, drills into any VM or
container, and displays **exactly the temperature sensors you assigned to a fan
curve** in [corsair-fanctl](https://github.com/rph81/corsair-fanctl) — tick a
new sensor there and it appears here on the next poll.

- Six pages, switched from a vertical touch strip: **Overview**, **Usage**,
  **Temps**, **VMs**, **Node**, **Settings** — plus an optional **Home
  Assistant** page that shows a Home Assistant dashboard. The strip scrolls with a finger drag
  when the buttons no longer fit.
- Animated **arc dials** (a 288° sweep, not a full circle) whose colour moves
  smoothly from green through amber and orange to red as a value climbs.
- **Twelve global themes**, including a black-and-yellow *Bambu* to match a
  3D-printed rack and a *Flight Deck* built from the cv.hadife.com palette. A
  theme repaints every page, dial ramp and chart series at once.
- **Fifteen backdrops** — dot matrix, blueprint, circuit traces, topographic
  and more — with a strength slider and a colour picker for the corner glow.
- Tap any VM or container for its own CPU, memory, disk and network dials plus
  hour/day/week history.
- No pip packages. The Pi needs `python3` and nothing else.

## How it fits together

The Pi is only a display. Nothing is installed on the Proxmox host.

```
Raspberry Pi 5                          Proxmox host
┌──────────────────────────┐            ┌─────────────────────────┐
│ rackdash daemon          │──── API ──▶│ pvedaemon :8006         │
│  polls, caches, serves   │            │  (read-only API token)  │
│                          │──── API ──▶│ corsair-fanctl :8899    │
│ chromium --kiosk ────────┤            │  (fans, curves, temps)  │
│  → 127.0.0.1:8080        │            └─────────────────────────┘
└──────────────────────────┘
   1280x400 touchscreen
```

The daemon holds the API token and serves the page on loopback; the browser
never talks to Proxmox directly, so the token never reaches the screen.

## Install

### 1. Make a read-only key on the Proxmox host

A user of its own, a role that can only look, and a key with *privilege
separation*: the key then has only the rights it is given itself.

```bash
pveum user add rackdash@pve
pveum acl modify / --users rackdash@pve --roles PVEAuditor
pveum user token add rackdash@pve dash --privsep 1
pveum acl modify / --tokens 'rackdash@pve!dash' --roles PVEAuditor
```

The third command prints a `value`. It is shown once; keep it for the next step.
Please do not use a key of `root`: the dashboard never needs one.

### 2. Install on the Pi

```bash
sudo apt install -y cage chromium-browser
git clone https://github.com/rph81/proxmox-rackdash && cd proxmox-rackdash
sudo ./install.sh \
  --pve https://192.0.2.10:8006 \
  --token-id 'rackdash@pve!dash' \
  --fanctl http://192.0.2.10:8899 \
  --kiosk
```

The installer asks for the value of the key; what you type is not shown. In a
script, use `--token-file FILE`. There is deliberately no option that takes the
key itself, because every user of a device can read its command lines.

It then shows the **fingerprint of the certificate** of your Proxmox server and
asks whether it is the right one. Compare it with *server → System →
Certificates* in the Proxmox web page. From then on the key is sent only to a
server with this certificate, and that is checked on every connection.

`--kiosk` installs a full-screen browser on tty1 that starts at boot. It runs
`cage`, a Wayland compositor that shows exactly one program full screen: no
desktop, no taskbar, no way to switch apps. Set the Pi to boot to a console
rather than a desktop:

```bash
sudo raspi-config nonint do_boot_behaviour B2    # console, autologin
```

The kiosk claims tty1 from the login prompt and restarts the browser if it
ever exits. SSH and the other text consoles (Ctrl+Alt+F2) are unaffected. To
go back to a desktop: `sudo systemctl disable --now rackdash-kiosk` and
`sudo raspi-config nonint do_boot_behaviour B4`.

Without `--kiosk`, open `http://127.0.0.1:8080/` in any browser on the Pi.

### 3. Check it

```bash
sudo rackdash --check
```

That asks every source once and prints what came back, including which
temperature sensors were picked up from the fan controller.

## Update, trial and return

**Update.** Run the installer of the new version, without any option:

```bash
git pull && sudo ./install.sh
```

Settings, port and keys are kept. Each version has its own folder below
`/opt/rackdash/releases`. The new one is checked, started and asked whether it
works; if it does not, the version before is started again by itself.

**Return.** One command goes back to the version before, also from version 2 to
version 1, with the settings version 1 had:

```bash
sudo ./install.sh --rollback
```

**Trial.** A new version can run next to the installed one, on port 8081, with
a copy of the settings. The installed version and the touchscreen are not
touched:

```bash
sudo ./install.sh --trial
ssh -L 8081:127.0.0.1:8081 <your-pi>     # then open http://127.0.0.1:8081/
sudo ./uninstall.sh --trial              # and away again
```

The trial has its own commands, for example `sudo rackdash-trial key --new`. It
reads the same servers, and a manual fan speed set there is real.

**Coming from version 1:**

- The installer shows and stores the certificate of your Proxmox server.
- Changes now need a key, see [Access control](#access-control). An installed
  touchscreen gets its own by itself.
- If your Proxmox key belongs to `root@pam`, make a read-only one as shown above
  and run the installer with `--token-id`.
- A manual fan speed needs corsair-fanctl 2. Version 1 is still read.

**Remove:** `sudo ./uninstall.sh`, with `--purge` also the settings and keys.

## The pages

| Page | What it shows |
|---|---|
| **Overview** | One dial per metric: CPU, memory, root disk, network, then one per selected temperature sensor. Below: load average, guest count, fullest pool, hottest sensor and the fans; a fan that has stopped is named in red. |
| **Header** | The Pi's own SoC temperature, CPU load and GPU load, badged `PI` to keep them apart from the hypervisor's numbers. |
| **Usage** | Processor, memory and network, each charted over the same last hour. Tap any of the three to open it full page. |
| **Temps** | Large dials for the selected sensors, a history chart with a 5 minute to 10 hour range picker, and every fan channel. Tap a fan to open it. |
| **VMs** | Every VM and container as a tile with live CPU and memory bars. Tap one for its own dials and hour/day/week history. |
| **Node** | Proxmox and kernel versions, CPU model, uptime, storage pools and recent tasks. |
| **Home Assistant** | A Home Assistant dashboard, full-page. Only shown once a URL is set; see below. |
| **Settings** | Themes, accent, dial colour ramps, screen behaviour and source status. |

### Current, old and wrong

Every source is asked on its own: node, guests, storage, tasks, drives and so
on. One that fails or hangs does not hold up the others. Its last values stay on
the screen together with their age ("3 min old"), and it is asked again within
15 seconds.

The lamp next to the name of the server is green only when every value is
current and nothing is reported as wrong. Yellow means old values or a warning,
red a fault. The line below the header names the worst fault: a source that does
not answer, damaged settings, or an alarm of the fan program.

### Screen care

LCD panels develop image retention when one high-contrast picture sits on the
same pixels for weeks, which is exactly what a rack dashboard does. Settings →
Screen care has:

- **Pixel shift** (on by default) — the layout moves a few pixels every two
  minutes.
- **Screensaver** after 10 minutes idle — a drifting clock and one-line health
  status on black, red when something is wrong. The waking tap is not passed on.
- **Sleep hours** — plain black between two times; a tap shows the dashboard
  for two minutes.
- **Screen refresh** — slow full-screen colour cycling for 10-60 minutes to
  fade retention that is already there.

These work on the picture only: a black LCD still has its backlight on.

### Home Assistant page

Set the dashboard URL in Settings → Home Assistant, in the config file
(`"homeassistant": {"url": "http://192.0.2.20/home/overview"}`), or with
`install.sh --homeassistant <url>`. The page frames Home Assistant as-is, so two
things are needed on the Home Assistant side:

- **Allow framing.** Home Assistant sends `X-Frame-Options: SAMEORIGIN` by
  default, which leaves the page blank. Turn off *use X-Frame-Options* in its
  HTTP settings (`http: use_x_frame_options: false` on YAML-configured setups).
- **Sign in once on the Pi.** The login is remembered by the kiosk browser. A
  kiosk has no keyboard, so either sign in with a USB keyboard attached, or add
  the Pi to a `trusted_networks` auth provider so it signs in without a
  password.

Touches inside Home Assistant go to Home Assistant, not to rackdash, so
auto-cycle never moves to or from this page, and the dimmer only sees the first
tap into it.

## Detail views

Anything with a `›` opens to fill its page, and **‹ Back** returns. Leaving the
page closes it, so coming back always lands on the overview.

| Tap | You get |
|---|---|
| **Processor** | Model, clock, load averages and load per thread, I/O wait, average and peak; CPU and I/O wait charted with an average line; the busiest guests ranked |
| **Memory** | Used, free, how much has been given to guests, swap, average and peak; memory and swap charted; the largest guests ranked |
| **Network** | Live rates, peaks, total received and sent over the period, peak link use; throughput charted; the top talkers ranked from live per-guest counters |
| **A fan** | Duty and control temperature dials, the fan's curve with where it is running right now, and its duty, control temperature and speed history |

The Usage views switch between the last hour, day and week. A fan's view
follows the Temps range picker.

All three Usage charts on the overview read the same source, Proxmox's
one-minute RRD, over exactly the same last hour, so their time axes line up.
The last point on each is the live reading, so a line ends at the value its
dial shows. Charts are positioned by time rather than by sample, which is what
lets series with different resolutions share an axis.

### A manual fan speed

With corsair-fanctl 2, a fan's view offers a manual speed for **30 min**, **1 h**
or **4 h**. It starts at the speed the fan has at that moment, so it never
lurches, and a slider changes it within the fan's own limits. When the time is
over the fan follows its curve again by itself; **Curve** ends it earlier.

This needs the key of the fan program, stored with RackDash:
`sudo ./install.sh --fan-key-file FILE`. The key belongs to one address: when the
address of the fan program is changed, it is dropped and has to be entered again.

With a version 1 of the fan program a manual speed is not offered, because it
would have no end. A fan that was left at a fixed speed there can be returned to
its curve. A fan program newer than this version knows is read, but not changed.

### Fans without a speed

| Shown | Meaning |
|---|---|
| **stopped**, in red | The fan program says that this fan stands still although it should turn. |
| **2-wire** | Set as a two-wire fan in the fan program. It cannot report a speed and is not counted as turning. |
| **no signal** | 0 rpm, and nobody knows why. This is all that version 1 of the fan program can tell. |
| **off** | It gets no power, as intended. |

### Temperature history

The Temps chart and each fan's history come from corsair-fanctl's own recorded
history, which it keeps on disk across restarts, so nothing is stored on the
Pi. Tap the range next to **History** for 5, 15 or 30 minutes, or 1, 5 or
10 hours; the choice is saved.

corsair-fanctl keeps 7 hours by default. For the 10 hour range to fill, raise
**History retained** in its Settings to `36000`. When less history exists than
the range asks for, the chart says how much there is rather than leaving an
unexplained gap.

## Temperatures follow your fan curves

This is the part that ties the two projects together. `corsair-fanctl` already
knows which sensors matter: each fan carries a list of sensor ids, a catalog of
id to human label, and the live readings. rackdash reads its `/api/state` and
shows exactly what the fan app graphs: every sensor any fan is assigned, in fan
order, plus anything ticked under **Graph** in the fan app's Sensors dialog.

So if fan 1 follows the hottest drive, fan 2 follows the CPU package and fan 3
follows probe 1, the dashboard shows those three. Assign another sensor, or tick
one for the graph, and a dial appears within two seconds. A fan's mode does not
matter: a fan set to *fixed* still reads its sensors, so its temperatures stay
on the dashboard.

The Overview is a summary, so it is choosier. By default it shows CPU, memory,
root disk and network plus only the sensors that drive a fan; sensors graphed
purely for interest stay on the Temps page. Under **Settings → Overview dials**
tap any dial to show or hide it there, or press **Automatic** to go back to the
default. Once you have picked, new sensors added in the fan app appear on the
Temps page only, until you pick them for the Overview too.

Under **Settings → Temperature sensors** you can switch to **All** to show
every sensor the fan controller knows about instead.

## Themes

A theme is a whole look, not a tint: background, panels, lines, text, the dial
colour ramp and the chart series palette all change together, across every
page.

| Theme | Look |
|---|---|
| **Midnight** | Default slate blue |
| **Flight Deck** | The cv.hadife.com navy, cyan and violet |
| **Bambu** | Black and yellow, like the printed rack |
| **Ice** | Deep navy and pale cyan |
| **Synthwave** | Purple and magenta |
| **Terminal** | Phosphor green on black |
| **Nord** | Cool arctic blue-grey |
| **Carbon** | Neutral graphite |
| **Ember** | Warm dark and orange |
| **Slate** | Soft neutral dark |
| **Daylight** | Light, high contrast |
| **Paper** | Warm light |

Picking one sets the accent, both colour ramps and the chart palette. Anything
can then be adjusted individually: the accent has eight presets, a full picker
and ten favourite slots, and each colour ramp is an editable list of stops.

## This Pi's own vitals

The header carries three readouts for the machine the screen is bolted to,
badged `PI` so they are never confused with the hypervisor's figures:

| Readout | Where it comes from |
|---|---|
| Temperature | The SoC thermal zone, matched by type rather than assuming zone 0 |
| CPU | `/proc/stat`, as busy percentage between polls |
| GPU / V3D | Real utilisation if the kernel exposes it, otherwise the V3D clock |

**About the GPU figure.** It comes from the V3D driver's own counters at
`/sys/devices/platform/axi/*.v3d/gpu_stats`, which is the same source the
Raspberry Pi desktop's GPU widget uses. That file publishes accumulated busy
nanoseconds for each of the V3D scheduling queues (bin, render, tfu, csd,
cache_clean) alongside the clock they are measured against, so differencing
two reads gives true utilisation. Because it is a ratio of two values from the
same clock, the units cancel and nothing has to be assumed.

The queues run concurrently, so summing them could exceed the wall clock. The
readout shows the busiest queue, which is the honest answer to "how hard is
the GPU working" and is naturally bounded at 100%.

The file is world-readable, so no privileges are needed. On a kernel too old
to have it the reader falls back to debugfs, then devfreq, then the V3D clock
via `vcgencmd` — and if only a clock is available it says `V3D 960 MHz` rather
than dressing a clock up as a percentage. Hover the readout to see which
source answered.

Turn the whole group off under **Settings → Screen**, where **Header text**
also scales the whole top bar between 100% and 200%. The default is 130%,
because at ~170 dpi a bar sized for a laptop is half the physical size in a
rack.

## Backdrops

The pages sit on a flat ground by default. **Settings → Backdrop** offers
fifteen patterns, each one CSS declaration with no image files, on a single
layer behind the content:

| Quiet | Medium | Strong |
|---|---|---|
| Dots, Grid, Plate, Vignette | Blueprint, Hatch, Crosshairs, Carbon, Corner glow | Hex, Circuit, Topo, Scanlines, Grain |

Every tile is seamless: each trace or contour that leaves one edge re-enters
the opposite edge at the same coordinate, so a pattern reads as one continuous
surface rather than a grid of repeated blocks. Circuit is modelled on a board
fanning out from a connector, with radiused jogs and round pads.

A **strength** slider scales any of them from off to double, which matters
because this panel is about 170 dpi — roughly twice a desktop monitor — so a
pattern renders at half the size it looks on a laptop. The busier ones read
best at 60% or below.

Every pattern is drawn in one neutral slate at low alpha rather than a fixed
light or dark colour. Over a dark ground it lightens, over a light ground it
darkens, so a single value carries all twelve themes with no per-theme
variants. **Corner glow** is the exception: it takes its own colour, chosen
from eight presets or a full picker, and follows the accent until you pin it.

A backdrop is independent of the theme, so switching theme keeps whichever one
you picked.

### Dial colours

The arc colour is interpolated between stops rather than snapped, so a value
sweeps through the ramp as it climbs. Usage stops are percentages; temperature
stops are degrees, because that is how you think about a drive.

Set **Arc colour** to *Accent* for a single flat colour instead.

## Settings file

`/etc/rackdash/config.json`, owned by the `rackdash` user and mode 0600
because it holds the Proxmox key.

```jsonc
{
  "http": {
    "bind": "127.0.0.1", "port": 8080,
    "allowed_names": []         // further names this page may be opened with
  },
  "proxmox": {
    "host": "https://192.0.2.10:8006",
    "node": "",                 // blank = the first node the API reports
    "token_id": "rackdash@pve!dash",
    "token_secret": "…",
    "verify_tls": false,        // false: the stored fingerprint decides
                                // true: a public authority decides instead
    "interval": 2.0,
    "link_mbit": 1000,          // fallback NIC speed for the network dials
    "link_auto": true           // use the host's connected NICs (fanctl 1.7+)
  },
  "fanctl": {
    "enabled": true,
    "url": "http://192.0.2.10:8899",
    "token": "",                // the key of corsair-fanctl, for changes
    "source": "fanctl-selected" // fanctl-selected | all | list
  },
  "ui": {
    "theme": "midnight",
    "accent": "#4aa3ff",
    "pattern": "none",          // backdrop; see Settings → Backdrop
    "pattern_strength": 100,    // percent, 0-200
    "glow_color": "",           // corner glow; blank follows the accent
    "dial_color": "threshold",  // threshold | accent
    "temp_min": 20, "temp_max": 90,
    "rotate_seconds": 0,        // >0 cycles pages automatically
    "dim_after": 0,             // >0 dims the screen after N idle seconds
    "wake_on_fault": true       // a fault may wake the screen (not used by the page yet)
  }
}
```

The file is replaced in one step, so a power cut or a full disk leaves the old
one. "Saved" is said only after it is on the disk. Next to it:

| File | What it is |
|---|---|
| `config.json.bak` | The last good copy. It takes over when the file is damaged or missing. |
| `config.json.damaged-<time>` | A file that could not be read, kept as it was. The screen says so. |
| `access.json` | Hashes of the RackDash keys and the fingerprint of the Proxmox server. Written only by the command line. |

After an edit by hand: `sudo systemctl restart rackdash`.

### Network dial scale

The Proxmox API reports traffic but not link speeds. corsair-fanctl 1.7 and
later runs on the host and reports each physical NIC's speed and whether it
is connected, and rackdash scales the network dials to the total of the
connected NICs. Proxmox's node traffic counts every physical interface, so a
10 Gbit/s NIC plus an unplugged 1 Gbit/s NIC scales to 10 Gbit/s, and to 11
when the second is plugged in. Settings → Sources shows which NICs are used.
With an older fan app, or with the checkbox off, `link_mbit` is used instead.
Every network dial reads in MB/s, like the tables.

## Access control

**Reading** is open to everyone who can reach the port. By default that is only
the Pi itself (`127.0.0.1`). To see the page from a phone, set `http.bind` to
`0.0.0.0` and restart. Do that only in a network you trust, because the page
shows the names and the load of your guests. Do not make it reachable from the
internet.

**Changes** need a key, whichever device they come from:

```bash
sudo rackdash key --new        # shown once; only a hash is stored
```

Enter it when the page asks for it. *Remember this device* keeps the browser
unlocked for 180 days. A new key ends every session of the old one.

**The touchscreen** has its own key, so nobody ever types one there. The
installer makes it, and its launcher passes it to the page at each start. To
withdraw it: `sudo rackdash key --revoke-kiosk`. To make a new one: run the
installer again. If the screen says that it is locked, restart it with
`sudo systemctl restart rackdash-kiosk`.

These can only be changed on the Pi, never over the network, even with the key:
the address and port of RackDash, the address, key and certificate of the Proxmox
server, and the RackDash keys. Stored keys are never shown.

**The certificate of the Proxmox server.** When it was renewed, the screen says
that the server shows a different certificate, and no key is sent:

```bash
sudo rackdash pin --show       # stored and present
sudo rackdash pin --renew      # store the present one, after confirmation
```

If you did not renew it, find out why it is different first.

The page is found under the IP addresses of the Pi, `localhost` and its host name.
Another name, for example behind a reverse proxy, belongs in
`http.allowed_names`.

## HTTP API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/state` | Everything the pages draw, settings included, keys excluded |
| `GET` | `/api/live` | Short high-resolution series for the sparklines |
| `GET` | `/api/rrd?timeframe=hour` | The node's Proxmox RRD series; `hour`, `day`, `week` or `month` |
| `GET` | `/api/fan-history?range=3600&points=400` | corsair-fanctl's recorded sensor, rpm and duty history, proxied |
| `GET` | `/api/guest/{qemu,lxc}/<vmid>?timeframe=hour` | One guest's status and history |
| `GET` | `/api/config` | The settings with their `revision` |
| `GET` | `/healthz` | 200 while the program itself works, otherwise 503 with the reason |
| `PUT` | `/api/config` 🔑 | Change settings. With `revision`, an older one is answered with 409 |
| `POST` | `/api/fan/<n>` 🔑 | `{"duty": 60, "seconds": 1800}` for a manual speed, `{"mode": "curve"}` to end it |
| `POST` | `/api/refresh` 🔑 | Ask every source now |
| `POST` | `/api/unlock`, `/api/lock` | Exchange the key for a session, and end it |

🔑 needs `Authorization: Bearer <key>` or a session. Changes must be JSON.

In `/api/state`:

- `status`: `level` (`ok`, `old`, `fault`, or `starting` before the first
  answers) and `text`.
- `sources`: for each source `ok`, `updated`, `age`, `stale` and `error`.
- `faults`: everything that is wrong now, the worst first: `id`, `level` (`warn`
  or `bad`), `text`, `since` and for a fan its number. A single failed question
  is not listed; it is when the next attempt fails too.

## Polling

Different things change at different rates, and a dashboard that hammers a
hypervisor makes a bad day worse:

| What | Every |
|---|---|
| Node status, CPU, memory | 2 s |
| Fan controller temperatures | 2 s |
| Guests, storage, tasks, per-guest network | 15 s |
| Proxmox RRD history | 60 s (it only advances that often) |
| Physical disks | 5 min |
| One guest's detail, while its page is open | 3 s |

Each source has a reader of its own. A question that failed is repeated after at
most 15 seconds. If a reader hangs, the program stops reporting to systemd's
watchdog and is restarted.

Node network throughput comes from the RRD, because Proxmox exposes no live
per-node byte counter. It is a one-minute average and the Usage page says so.
Per-guest rates are differenced from cumulative counters and are live.

## Troubleshooting

**"Proxmox did not accept the key".** The name of the key must include the user,
like `rackdash@pve!dash`. Check that both the user and the key have the role:

```bash
pveum acl list
```

**"The identity of the Proxmox server has not been confirmed yet", or "a different
certificate".** See
[Access control](#access-control).

**The settings were damaged.** The screen says so and names the file that was
kept. The last good copy is in use.

**The Temps page is empty.** Either the fan controller is unreachable, or no
fan has a sensor assigned. The banner says which. Confirm
with:

```bash
curl -s http://<pve-ip>:8899/api/state | head -c 400
```

**A VM shows a dash for disk.** QEMU guests report disk usage only with the
guest agent installed. The dial is labelled `DISK (NO AGENT)` rather than
showing a misleading 0%. Containers always report it.

**The screen is blank or the browser did not start.**

```bash
journalctl -u rackdash-kiosk -n 40 --no-pager
```

**Logs:** `journalctl -u rackdash -f`

## Development

`tools/devsim.py` runs the whole dashboard against a simulated Proxmox host and
fan controller — nine guests, wandering load, drive temperatures that respond
to fan duty. No hardware needed:

```bash
python3 tools/devsim.py --port 8080    # then open http://127.0.0.1:8080/
python3 tools/selftest.py              # config, shaping, selection and API tests
```

Size a browser window to 1280x400 to see what the panel will show. Faults can be
switched on: `--fail storage`, `--cut guests`, `--stop-fan 2`, `--two-wire 3`,
`--fan-api 1`; see the head of the file.

`node tools/pagetest.mjs` checks the page in Chrome or Chromium at the size of the
panel. It needs Node 22 and no packages, and is skipped when there is no browser.

The tests run on any computer. The installer is tested for real, but below a
temporary folder and with a stand-in for `systemctl`. What only a Pi can prove:
the real systemd with its watchdog and hardening, the separate users, the
touchscreen itself (cage, Wayland, touch) and the sensors of the Pi.

## Layout

```
bin/             start scripts of the service and of the touchscreen
rackdash/
  config.py      defaults, checks of every value, what a request may change
  settings.py    the settings file: copy, damaged files, revisions
  files.py       private files, written and read without following links
  access.py      hashes of the keys, fingerprint of the Proxmox server
  transport.py   one HTTP request: certificate, redirects, complete answers
  proxmox.py     Proxmox VE API client and response shaping
  fanctl.py      corsair-fanctl client, versions 1 and 2
  sources.py     one source: when to ask, age, error; the overall status
  collector.py   the sources, the snapshot, per-guest fetch
  history.py     short ring buffers for the live sparklines
  guard.py       the front door, the same file as in corsair-fanctl
  httpd.py       what is answered: JSON API, static files
  watchdog.py    reports to systemd
  kiosk.py       launcher of the touchscreen
web/             single page: no framework, no build step
tools/           devsim.py (simulator), selftest.py, pagetest.mjs
systemd/         templates of the service and kiosk units
```

## Licence

MIT.
