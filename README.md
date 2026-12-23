# HamHQ Lite — Ham Radio Dashboard for Raspberry Pi 1

A lightweight ham radio dashboard that runs on the oldest Raspberry Pi. The Pi boots directly into the dashboard on its own screen — no desktop, no login, just the dashboard, fullscreen. Shows solar conditions, HF band conditions, and DX cluster spots. It is the small sister of [HamHQ](https://github.com/Atvriders/hamhq), which runs at [hamHQ.app](https://hamhq.app/), designed to run on hardware with just 512MB RAM and a 700MHz processor.

**No build tools. No npm. No Node.js. Just Python 3 and a display.**

Until December 2026 it was called HamClock Pi1. The folders and services on the Pi still are (`hamclock-…`), so that installed Pis can update in place, and the old setup command, `hamclock-setup`, still works. If you cloned the repository before, your folder is called `hamclock-pi1`: use that name in the commands below, or rename the folder.

Versions up to 1.0.13 look for updates at the project's former address. If yours doesn't offer a newer one by itself, run the [one-line install](#alternative-quick-install-no-github-needed) once. Your settings stay.

---

## What You Need

- A **Raspberry Pi** running Raspberry Pi OS (any model — designed for Pi 1, works on all)
- An **internet connection** (Ethernet or Wi-Fi)
- A **monitor/TV** connected to the Pi (HDMI or composite)
- A **keyboard** (for typing the install commands)
- About **10 minutes** of your time

---

## Installation

These steps assume your Pi is already running Raspberry Pi OS and you're logged in (either via SSH or directly on the Pi with a keyboard).

### Step 1: Update the Pi

Type these commands one at a time, pressing Enter after each:

```bash
sudo apt update
```
Wait for it to finish (may take a few minutes).

```bash
sudo apt upgrade -y
```
Wait for it to finish (may take several minutes on Pi 1).

### Step 2: Make Sure Python 3 and Git Are Installed

Type:
```bash
python3 --version
```
You should see something like `Python 3.11.2`. If you get an error, install it:
```bash
sudo apt install python3 -y
```

Type:
```bash
git --version
```
You should see something like `git version 2.39.2`. If you get an error, install it:
```bash
sudo apt install git -y
```

### Step 3: Download HamHQ Lite

Type:
```bash
git clone https://github.com/Atvriders/hamhq-lite.git
```

Then go into the folder:
```bash
cd hamhq-lite
```

### Step 4: Run the Kiosk Installer

Type:
```bash
chmod +x kiosk-install.sh
./kiosk-install.sh
```

The installer will:
- Copy the files to `/opt/hamclock-lite/`
- Create a system service that starts automatically on boot
- Install a minimal display server (no full desktop environment)
- Install the lightest available browser (`surf`, `midori`, or `chromium` as fallback)
- Auto-launch the dashboard fullscreen on boot
- Hide the mouse cursor after 3 seconds
- Disable screen blanking so the display stays on 24/7
- Start the dashboard

### Step 5: Your Dashboard Is Live

The dashboard will appear fullscreen on your Pi's monitor — no desktop, just HamHQ Lite.

It also works from any other device on the same network. Open a browser and go to:

```
http://YOUR_PI_IP_ADDRESS:8080
```

To find your Pi's IP address, type `hostname -I` on the Pi.

**After a reboot, HamHQ Lite starts automatically — no need to log in or type anything.**

---

## What the Dashboard Shows

The dashboard is a 3-column kiosk layout designed for 1440×900 monitors but scales to any resolution.

### Left column

| Panel | Data | Updates |
|-------|------|---------|
| **SOLAR** | Solar Flux Index (SFI), K-index with color bar, Sunspot Number (SSN), A-index, X-Ray flux class, Solar Wind speed, Bz magnetic field, Geomagnetic storm level, Signal-to-Noise, Aurora index, foF2 | Every 5 minutes |
| **BANDS** | 80m–10m HF band conditions, Day and Night, color-coded (Green=Good, Yellow=Fair, Red=Poor) | Every 5 minutes |
| **SDO IMAGE** | Live NASA SDO solar disk (HMI continuum), large enough to spot active regions | Every 15 minutes |
| **GEOMAGNETIC** | Kp index gauge with color bar and storm-level label | Every 5 minutes |
| **X-RAY FLUX** | GOES X-ray class (A/B/C/M/X) with intensity bar | Every 5 minutes |
| **OPEN BANDS** | Which HF bands are OPEN vs CLOSED now: the day forecast from 06:00 to 18:00 local, the night forecast otherwise (the panel title says which) | Every 5 minutes |

### Center column

| Panel | Data | Updates |
|-------|------|---------|
| **MUF MAP** | KC2G real-time global Maximum Usable Frequency map with terminator and propagation contours, labelled with its age once it is over an hour old. With no map, the line under the numbers says why ("map: feed down") | Every 15 minutes |

### Right column

| Panel | Data | Updates |
|-------|------|---------|
| **DX SPOTS** | The latest HF DX spots from HamQTH — as many as the panel holds, 8 at 1440x900 — with frequency, band badge, DX callsign, spotter, and UTC time (HHMM) | Every 2 minutes |
| **BAND ACTIVITY** | HF-only horizontal bar chart of spot counts per band (160m–10m), auto-sized to fit all 10 HF bands | Every 2 minutes |
| **PROPAGATION (tabbed)** | Click **DRAP** / **AURORA** / **ENLIL** to switch between three space-weather images: NOAA D-Region Absorption global map (default), Northern-Hemisphere Aurora forecast, and WSA-Enlil solar wind animation. The pygame dashboard moves on to the next tab every minute by itself | Every 15 minutes |

In the pygame dashboard, every image is decoded and scaled to its panel on a
background thread, so a new picture never holds up the clock. Until it is
ready, the panel keeps showing the previous one. If a refresh brings back
exactly the same image, it isn't decoded again. If a feed starts sending
something that isn't an image, the panel keeps its last good picture, labelled
"image data not readable" (with the picture's age once it is over an hour old),
and retries less and less often until the feed recovers. If the feed then stops
answering altogether, the picture comes down, as it did before: the SDO panel
says the feed is down, the MUF map's panel says so in the line under its
numbers, and the propagation panel leaves that tab out of its rotation until
the feed is back (click the tab to see why). (A feed that stops answering
without sending bad data first keeps its last picture up, labelled with its
age once it is over an hour old.) A source that keeps sending the same picture
instead of a new one gets the same label, counted from when the picture last
changed. Enlil, which NOAA normally runs once a day, is labelled that way only
after a day and a half.

### Header & footer

| Element | Content |
|---------|---------|
| **Header** | HamHQ Lite title, your callsign (click to reopen settings), UTC and local clocks in large type (timezone-aware), heartbeat dot |
| **Status bar** | How old each feed is (Solar / Bands / DX, as the server last fetched it), red once a feed is three fetch intervals old; `server silent` if the dashboard cannot reach its own server; the spot count |

---

## Useful Commands

Check if HamHQ Lite is running:
```bash
sudo systemctl status hamclock-lite
```

Restart HamHQ Lite:
```bash
sudo systemctl restart hamclock-lite
```

Stop HamHQ Lite:
```bash
sudo systemctl stop hamclock-lite
```

View live logs:
```bash
journalctl -u hamclock-lite -f
```

The pygame display keeps its own log (why a diagnostics report was not sent,
for example):
```bash
journalctl -u hamclock-kiosk
```
The kiosk install keeps logs in memory to spare the SD card, so a reboot clears
them.

Run manually (without the service):
```bash
cd /opt/hamclock-lite
python3 server.py
```

Restart the kiosk display:
```bash
sudo systemctl restart hamclock-kiosk
```

Stop the kiosk display:
```bash
sudo systemctl stop hamclock-kiosk
```

Disable kiosk mode (go back to CLI):
```bash
sudo systemctl disable hamclock-kiosk && sudo systemctl stop hamclock-kiosk
```

Re-enable kiosk mode:
```bash
sudo systemctl enable hamclock-kiosk && sudo systemctl start hamclock-kiosk
```

---

## Re-Installing / Updating

To update to the latest version:
```bash
cd ~/hamhq-lite
git pull
./kiosk-install.sh
```

Running the installer again is safe — it will update the files and restart the service.

---

## Troubleshooting

**"Connection refused" when opening the browser:**
- Make sure the Pi is turned on and connected to the network
- Check the service is running: `sudo systemctl status hamclock-lite`
- Make sure you're using port `8080` in the URL

**"No data available" on the dashboard:**
- The Pi needs an internet connection to fetch ham radio data
- Check internet: `ping google.com` (press Ctrl+C to stop)
- Check the logs: `journalctl -u hamclock-lite -f`

**Dashboard loads but shows stale data:**
- The data auto-refreshes every 2-5 minutes
- Try refreshing the page in your browser (Ctrl+R or F5)

**Forgot the Pi's IP address:**
- On the Pi: press Ctrl+Alt+F2 to get a terminal, log in, type `hostname -I`
- On your router's admin page: look for a device named `raspberrypi`
- On another computer: try `ping raspberrypi.local`

---

## Sending a Diagnostics Report (Optional)

The project has no Raspberry Pi 1 hardware to test on. Every Pi speed figure in
this README is an estimate made on a much faster computer, not a measurement.
If you want to help fix that, the pygame client can send one diagnostics report.

**This is entirely optional. If you do nothing, nothing is ever sent.**

### How to send one

1. Press **`T`**, or click the **`REPORT [T]`** chip in the status bar at the
   bottom of the screen. (The chip is hidden on very narrow screens; the `T`
   key always works, including with no mouse attached.)
2. A box appears listing **exactly** what would be sent. Nothing has left the
   Pi at this point.
3. Press **`Y`** or **Enter** to send. Press **`N`** or **Esc** to cancel.

That confirm box appears **every single time**. There is no "remember my
choice", no send at boot, no timer, and no automatic retry if it fails. One
press, one confirm, one report.

The bar at the bottom of the screen then says "report sent — thank you", or
"report NOT sent" and why, for ten seconds. To look it up afterwards:
`journalctl -u hamclock-kiosk | grep report`.

### What it sends

- **A random report ID** — a UUID made up on your Pi, stored in your settings
  file. It is not your callsign, MAC address, or serial number.
- **Hardware** — Pi model, CPU, core count, total RAM.
- **System** — OS, kernel, Python version, how long the Pi has been up, and
  whether its clock is being kept in sync: when systemd-timesyncd (Raspberry Pi
  OS's time service) last corrected it, and how far the clock has jumped while
  the dashboard was running. A Pi that keeps time with chrony or ntpd instead
  reports its sync status as unknown.
- **Display** — the SDL driver, colour depth, resolution, fullscreen or not.
  (This is the big unknown: the shipped X11 config asks for 16-bit colour, and
  parts of pygame refuse to work at that depth.)
- **Versions** — pygame, SDL, cairosvg, and whether `cpulimit` is installed.
- **Speed** — frame render times (median/90th/99th percentile over the last
  60 seconds), the slowest recent frames, time from boot to first paint, and
  how long images took to prepare in the background.
- **This Pi's own `/api/diagnostics`** — the local server's feed and cache
  health, including how long the MUF map actually takes to rasterize.
- **A screenshot** of the dashboard, as a PNG.

### Read this part before you press Y

**The screenshot shows your callsign in the header. A report sent with a
screenshot is therefore NOT anonymous** — it ties that hardware, that location
setting, and that dashboard to your call. The confirm box says so in plain
language, and names your callsign, so you can decide with the facts in front of
you. If that is not OK, press `N`. Cancelling costs nothing and the rest of the
dashboard works exactly the same.

### What it never sends

No passwords, tokens, or API keys. No Wi-Fi network names or passphrases. No
SSH keys. No `/etc/shadow`. No contents of any file on your Pi beyond the
diagnostics listed above. The one block the client does not write itself — your
local server's diagnostics — is filtered for anything credential-shaped before
it is attached.

### Where it goes

`POST https://hamhq.app/api/telemetry`, over HTTPS, one attempt, then
it gives up. The status bar tells you whether it actually went.

Reports land in a log file and a screenshot folder on that server. Be aware
that the **summary list is publicly readable** at
`https://hamhq.app/api/telemetry/reports` — that listing shows the
hardware, display, versions, and timing metadata plus the random report ID.
**Screenshots are not in it**, and neither is your IP address (which is only
ever stored hashed and truncated). Neither is your server diagnostics blob,
apart from two numbers: how long the local server has been running, and how far
the Pi's clock has been stepped since it started.

### How to never use this

Don't press `T`, and don't click the chip. There is nothing to disable, no
setting to change, and no service to mask: no report leaves the Pi without a yes
in that confirm box.

If you sent one and want a different random ID next time, delete the
`device_id` line from your settings file (`sudo nano
/etc/hamclock-lite/settings.json`); a new one is generated on the next report.
Reports already sent cannot be recalled from here — email the project if you
want one removed.

---

## Data Sources

All data comes from free public APIs — no API keys or accounts needed:

- [HamQSL](https://www.hamqsl.com/solarxml.php) — Solar indices and HF band conditions
- [HamQTH](https://www.hamqth.com/) — DX cluster spots
- [hamHQ.app](https://hamhq.app/) — DX spots, only while HamQTH has none. The request carries neither your callsign nor an ID.

---

## How It Works

```
server.py    — Tiny Python 3 stdlib web server (zero pip dependencies)
               Background thread fetches ham radio APIs on staggered intervals
               (solar 5min, DX 2min, images 15min) and caches results in memory.
               Serves JSON + image proxies on port 8080.

index.html   — Single-file dashboard (HTML + CSS + vanilla JS, no build tools)
               Polls /api/* every 60 seconds, fully fluid vw/vh/clamp() layout.
               First-run setup wizard collects callsign + timezone + theme,
               persisted to localStorage. Click your callsign to re-open it.

install.sh       — Sets up the web server service (headless mode, no display)
kiosk-install.sh — Sets up server + fullscreen kiosk on the Pi's monitor
                   (installs minimal X11 + lightest available browser:
                   surf, midori, or chromium as fallback)
offline-install.sh — Self-contained bundle of all the above; safe for
                     `curl ... | bash` (everything runs inside main()).
```

**Tab interaction**: Click **DRAP** / **AURORA** / **ENLIL** in the bottom-right propagation panel to switch between the three space-weather images. All three refresh on the same 15-minute cycle so switching tabs always shows fresh data.

**Themes**: 4 built-in color themes (Classic, Amber, Blue, Red). Each theme paints the header callsign in its own accent color so your callsign stands out from the rest of the UI. Click your callsign in the header to reopen the setup wizard and switch themes anytime.

**NTP auto-detect**: Leave the "Time Server (NTP)" field blank in the setup wizard and the dashboard will auto-detect the Raspberry Pi's actual NTP server via `/api/ntp` (which probes `timedatectl`, `systemd-timesyncd.conf`, `chrony.conf`, and `ntp.conf` in order). The placeholder in the input shows the detected server so you know what you'll get.

**Total memory usage: ~15MB**. Works on Pi 1 (700MHz, 512MB RAM) and up. Designed for 1440×900 monitors but auto-scales to any resolution via EDID.

---

## Alternative: Quick Install (No GitHub Needed)

If GitHub is blocked on your network (common on college/school networks), you can install with one command directly from hamHQ.app:

```bash
curl -sL https://hamhq.app/downloads/pi1-install.sh | bash
```

Or if `curl` isn't installed:
```bash
wget -qO- https://hamhq.app/downloads/pi1-install.sh | bash
```

This downloads and runs a self-contained installer that has everything embedded — no git needed. The Pi still needs internet to fetch ham radio data (solar conditions, DX spots), just not GitHub specifically.

The curl-pipe installer also accepts the same display-mode flags as `kiosk-install.sh` (see [Display Modes](#display-modes) below):

```bash
# Default (pygame native client)
curl -sL https://hamhq.app/downloads/pi1-install.sh | bash

# Tkinter mode
curl -sL https://hamhq.app/downloads/pi1-install.sh | bash -s -- --tkinter

# Browser mode (opt-in)
curl -sL https://hamhq.app/downloads/pi1-install.sh | bash -s -- --browser
```

Note the `bash -s -- --pygame` pattern: `-s` tells bash to read the script from stdin (the curl output), and `--` separates bash's own arguments from the arguments passed through to the script.

---

## Alternative: Headless Mode

If you don't have a monitor connected to the Pi, you can run HamHQ Lite in headless mode instead. In Step 4, use `./install.sh` instead of `./kiosk-install.sh`:

```bash
chmod +x install.sh
./install.sh
```

This skips the display server and kiosk setup. The dashboard runs as a web server only — access it from any browser on the same network at `http://YOUR_PI_IP_ADDRESS:8080`.

---

## Display Modes

**Pygame is the default** on Pi 1: a native fullscreen client at 1440×900 with
~15–20 MB RSS, p99 ≤ 200 ms click-to-photons, and no browser process. Browser
and tkinter modes remain available as opt-in alternatives.

All three modes talk to the same `server.py` (no server changes) — they just swap out the display layer. Pick the mode at install time with a flag:

| Mode | Renderer | RAM | X11 | Notes |
|---|---|---|---|---|
| `--pygame` (default) | Pygame → SDL | ~15–20 MB | No | Native client, themes, first-boot wizard, MUF map |
| `--tkinter` | Python Tkinter | ~25–35 MB | Yes | Alternative — native widget feel |
| `--browser` | surf/midori/chromium | 30–80 MB | Yes | Opt-in — full HTML/CSS feature set |

Whichever mode you pick, the installer sets up the `hamclock-lite` and `hamclock-kiosk` systemd services so the Pi boots straight into the dashboard on its HDMI display — no manual launching after install.

### Option A — Pygame framebuffer client (default)

The lowest-overhead option. Uses Pygame to draw directly to `/dev/fb0` via SDL's `fbcon` driver — skips X11 entirely on the Pi 1. Target footprint: ~15–20 MB RAM, <1 second startup.

Install with the `--pygame` flag:

```bash
cd ~/hamhq-lite
./kiosk-install.sh --pygame
```

This installs `python3-pygame` (instead of the X11 + browser packages), copies the Python clients to `/opt/hamclock-lite/`, sets up the `hamclock-lite` and `hamclock-kiosk` systemd services, and configures the Pi to boot directly into the native Pygame client on the HDMI display. Reboot once and you're live.

**Testing manually** (without systemd, e.g. to debug rendering):

```bash
python3 /opt/hamclock-lite/hamclock_pygame.py
```

Behavior:
- Renders directly to `/dev/fb0` via SDL's `fbcon` driver — no X needed
- If `$DISPLAY` happens to be set, falls back to an X window (1440×900 or fullscreen)
- Press **Esc** or **Q** to quit
- Click the DRAP / AURORA / ENLIL tabs in the bottom-right panel to switch space-weather images
- Ticks at 10 FPS to keep CPU usage low

Known limitations vs the browser version:
- **No MUF map** (it's an SVG, and Pygame doesn't render SVG without extra dependencies). A text-based "MUF STATUS" panel showing FOF2, KP, SFI, SSN, and geomag is rendered in its place.
- Only the K-State color theme is hardcoded. No theme switching.
- No setup wizard — callsign is displayed from saved settings or left blank.

### Option B — Tkinter native client (`--tkinter`)

A stdlib-based alternative using Tkinter widgets. Slightly heavier than Pygame (~25–35 MB RAM) but uses native GUI widgets — tables via `ttk.Treeview`, tab switcher via `ttk.Notebook`, image panels via `PIL.ImageTk`. Boot time is comparable to Pygame.

Install with the `--tkinter` flag:

```bash
cd ~/hamhq-lite
./kiosk-install.sh --tkinter
```

This installs `python3-tk` and `python3-pil.imagetk` (plus the minimal X11 stack — Tkinter needs an X server), sets up the same systemd services as the browser kiosk, and configures the Pi to boot directly into the native Tkinter client at 1440×900 fullscreen on the HDMI display.

**Testing manually** (without systemd):

```bash
python3 /opt/hamclock-lite/hamclock_tkinter.py
```

Behavior:
- Fullscreen at 1440×900 (press **F11** to toggle, **Esc** to quit)
- Three-column layout with SOLAR/BANDS/SDO/GEO/X-Ray/OPEN BANDS on the left, MUF STATUS in the middle, DX SPOTS/BAND ACTIVITY/PROPAGATION on the right
- Tab switching for DRAP/AURORA/ENLIL via `ttk.Notebook`
- BAND ACTIVITY drawn on a Canvas with per-band colored bars proportional to spot count
- If Pillow (`python3-pil`) isn't installed, text panels still work; image panels show "(PIL missing)"

Same MUF-map caveat as the Pygame client.

### Option C — Browser kiosk (`--browser`, opt-in)

The original full-feature mode, in a web browser. It has to be asked for:

```bash
cd ~/hamhq-lite
./kiosk-install.sh --browser
```

Installs the minimal X11 stack (`xserver-xorg`, `xinit`, `matchbox-window-manager`) and the lightest available browser (`surf`, `midori`, or `chromium` as fallback) and boots the Pi straight into HamHQ Lite fullscreen at 1440×900.

### Which one should I use?

| Flag | Mode | Status | Notes |
|---|---|---|---|
| `--pygame` | Pygame client | default | ~15–20 MB RAM, <1 sec start, no X11 (fbcon) |
| `--tkinter` | Tkinter client | alternative | ~25–35 MB RAM, ~1 sec start, X11 required |
| `--browser` | Browser kiosk | opt-in | 30–80 MB RAM, 3–10 sec start, X11 required, full HTML/SVG features |

**If you want the lowest-RAM Pi 1 kiosk**: `./kiosk-install.sh` (pygame default).
**If you want the richest display**: `./kiosk-install.sh --browser`.
**If you want native GUI widgets on a Pi with X11 already running**: `./kiosk-install.sh --tkinter`.

### Switching modes after install

To switch display modes on an already-installed Pi, just re-run the installer with the new flag:

```bash
cd ~/hamhq-lite
./kiosk-install.sh --pygame   # or --tkinter or --browser
```

Re-running the installer is safe — it rewrites the `kiosk.sh` launcher and the `hamclock-kiosk.service` unit with the new mode, restarts the service, and picks up immediately on the next boot (or with `sudo systemctl restart hamclock-kiosk`). All three Python client files are always copied to `/opt/hamclock-lite/` regardless of which mode is active, so switching doesn't require re-pulling the repo or reinstalling anything from `apt` you already have.

The `offline-install.sh` curl-pipe installer accepts the exact same flags — see the [Quick Install](#alternative-quick-install-no-github-needed) section above for the `bash -s -- --pygame` syntax.

### Shared data layer (`hamclock_data.py`)

Both native clients use a shared module `hamclock_data.py` that provides the `HamClockData` class. It polls the server's `/api/*` endpoints on a background thread (60-second data cadence, 15-minute image cadence) and caches results in memory. Third-party tools can use it directly:

```python
from hamclock_data import HamClockData
d = HamClockData('http://localhost:8080')
d.start_background()
# Read from d.solar, d.bands, d.dxspots, d.health, d.images
```

Python 3.9+ stdlib only — no dependencies beyond the standard library for the data layer itself.

---

## Reverting to browser mode

Pygame is the default, but the browser kiosk is still fully supported. To
switch an existing Pi 1 back to the browser kiosk:

```bash
cd ~/hamhq-lite
sudo ./kiosk-install.sh --browser
```

This re-runs the installer in browser mode on the existing box, swapping the
kiosk service unit. Your `/etc/hamclock-lite/settings.json` is left in place
so you can switch back to pygame later without losing your callsign, theme,
and NTP server.

## Migration from browser mode

When switching a previously-browser-mode Pi 1 to pygame mode, **browser
localStorage settings (theme, callsign) are not migrated**. The installer
prints a one-time notice; re-enter the values in the first-boot wizard or
via `sudo hamhq-setup --callsign W1ABC --timezone America/Chicago --theme kstate`.

---

*Part of [HamHQ](https://github.com/Atvriders/hamhq) — the full version for Pi 2 and newer.*
