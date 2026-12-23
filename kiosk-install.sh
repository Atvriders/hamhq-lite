#!/bin/bash
# HamHQ Lite — Kiosk Mode Installer
# Displays the dashboard fullscreen on the Pi's own monitor

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Parse mode flag
KIOSK_MODE="pygame"   # default — native client, no browser, <=200ms p99 clicks
PROBE_ONLY=0
for arg in "$@"; do
    case "$arg" in
        --pygame)  KIOSK_MODE="pygame" ;;
        --tkinter) KIOSK_MODE="tkinter" ;;
        --browser) KIOSK_MODE="browser" ;;
        --probe)   PROBE_ONLY=1 ;;
        --help|-h) echo "Usage: $0 [--browser|--pygame|--tkinter] [--probe]"; exit 0 ;;
        *) echo "Unknown arg: $arg (try --help)"; exit 1 ;;
    esac
done

# --probe: run the Phase 0/2 evidence-gathering script and exit without
# touching the system. The operator runs this on a real Pi 1B to produce
# docs/sdl-backend.md and docs/muf-source.md, which then unblocks Phase 5.
if [ "$PROBE_ONLY" = "1" ]; then
    exec "${SCRIPT_DIR}/scripts/gather_pi1_evidence.sh"
fi

echo "Kiosk mode: $KIOSK_MODE"

echo "=== HamHQ Lite Kiosk Mode Installer ==="
echo "This will set up your Pi to boot directly into HamHQ Lite on its monitor."
echo ""

# Check Python 3
if ! command -v python3 &>/dev/null; then
    echo "ERROR: Python 3 is required. Run: sudo apt install python3"
    exit 1
fi

# Check internet connectivity
if ! ping -c 1 -W 3 google.com &>/dev/null && ! ping -c 1 -W 3 8.8.8.8 &>/dev/null; then
    echo "ERROR: No internet connection detected."
    echo "Please connect the Pi to the internet and try again."
    exit 1
fi

# Install minimal X server + lightweight browser
echo "Installing display server and browser (this may take 15-30 minutes on a Pi 1)..."
sudo apt update
sudo apt install -y curl unclutter

# X11 packages needed for browser and tkinter modes, not pygame
if [ "$KIOSK_MODE" != "pygame" ]; then
    sudo apt install -y xserver-xorg xinit x11-xserver-utils matchbox-window-manager xfonts-base dmz-cursor-theme
fi

# Mode-specific dependencies
if [ "$KIOSK_MODE" = "pygame" ]; then
    echo "Installing Pygame + cairosvg + cpulimit for native framebuffer display..."
    # python3-cairosvg: server-side MUF SVG -> PNG rasterize (Phase 2).
    # cpulimit: caps the cairosvg subprocess to 50% of one core so the
    # 10 FPS render loop keeps its frame budget while MUF refreshes.
    sudo apt install -y python3-pygame python3-cairosvg cpulimit

    # librsvg2-bin gets its OWN line, deliberately: apt fails the whole
    # transaction if any one package is unavailable, and this is an
    # optimisation rather than a requirement — losing it must not take
    # python3-pygame down with it. Hence `|| true`.
    #
    # It provides rsvg-convert, which server.py prefers over cairosvg for the
    # MUF map. cairosvg parses the document in Python and spends ~61% of its
    # time in an O(n^2) re-walk triggered once per <use> element (257 of them
    # in this map); librsvg is C and does not. Measured on the real KC2G SVG:
    # 1.204 s -> 0.181 s, a 6.7x speedup, visually identical output.
    #
    # This is not a nicety. Field diagnostics from a Pi 1B showed cairosvg
    # NEVER completing: 0 successes, 3 timeouts, still failing at an 88 s
    # budget, so the MUF panel could only ever read "(map loading)".
    sudo apt install -y librsvg2-bin || true

    # fonts-freefont-ttf by name. The client asks for the bold monospace face,
    # which resolves to FreeMonoBold from this package; until now it arrived
    # only as python3-pygame's dependency, so nothing here said the display
    # depended on it. Own line and `|| true` for the same reason as above.
    sudo apt install -y fonts-freefont-ttf || true

    # Tier 1c: free RAM + boot time on a 512 MB Pi by masking kiosk-irrelevant daemons.
    # All four are non-essential for a wired-Ethernet HDMI kiosk.
    sudo systemctl mask bluetooth hciuart ModemManager avahi-daemon triggerhappy 2>/dev/null || true

    # Tier 1c: config.txt trims — free RAM, disable kiosk-irrelevant subsystems.
    BOOT_CFG="/boot/firmware/config.txt"
    [ -f "$BOOT_CFG" ] || BOOT_CFG="/boot/config.txt"
    if [ -f "$BOOT_CFG" ]; then
        add_cfg() {
            # add_cfg <key>=<value>
            local kv="$1" key="${1%%=*}"
            if ! grep -qE "^${key}=" "$BOOT_CFG"; then
                echo "$kv" | sudo tee -a "$BOOT_CFG" > /dev/null
            fi
        }
        add_cfg "gpu_mem=16"               # min split; pygame is software, frees ~48 MB
        add_cfg "dtparam=audio=off"        # no audio on a kiosk
        add_cfg "camera_auto_detect=0"     # no camera probe
        add_cfg "display_auto_detect=0"    # no extra display probe
        add_cfg "disable_overscan=1"       # full HDMI canvas
        add_cfg "hdmi_blanking=0"          # never DPMS the display
        # framebuffer_width/height are NOT set any more. Under KMS they are
        # silently ignored — they only ever worked with the firmware scaler
        # that KMS removed — which is how a Pi asking for 720x450 ended up at
        # 800x600 on a 1440x900 panel, upscaled by a fractional 1.8x. The
        # client now asks the connector for its real mode instead.
        #
        # Leaving them would be worse than useless: on a legacy or fkms stack
        # they DO take effect, pinning exactly the half-resolution framebuffer
        # whose blur this change exists to remove.
    fi

    # Tier 1c: quieter boot, no fsck at boot, no cursor on the TTY before kiosk paints.
    CMDLINE="/boot/firmware/cmdline.txt"
    [ -f "$CMDLINE" ] || CMDLINE="/boot/cmdline.txt"
    if [ -f "$CMDLINE" ]; then
        for tok in "quiet" "loglevel=3" "logo.nologo" "vt.global_cursor_default=0" "fsck.mode=skip"; do
            grep -q "$tok" "$CMDLINE" || sudo sed -i "s|\$| $tok|" "$CMDLINE"
        done
    fi

    # Tier 1c: journald in RAM + capped to keep SD writes low.
    sudo mkdir -p /etc/systemd/journald.conf.d
    sudo tee /etc/systemd/journald.conf.d/hamclock-kiosk.conf > /dev/null <<'JEOF'
[Journal]
Storage=volatile
RuntimeMaxUse=32M
RuntimeMaxFileSize=8M
JEOF
    sudo systemctl restart systemd-journald 2>/dev/null || true

    # Tier 1c: ext4 mount opts — fewer SD writes on read-heavy workload.
    if grep -qE '^[^#].* / +ext4 +[^ ]+ +' /etc/fstab; then
        if ! grep -qE '^[^#].* / +ext4 +[^ ]*noatime' /etc/fstab; then
            sudo sed -i -E 's|^([^#].* / +ext4 +)([^ ]+)( +)|\1\2,noatime,commit=60\3|' /etc/fstab
        fi
    fi

    # Tier 1c: low-pressure swap + low dirty thresholds for a 512 MB Pi.
    sudo tee /etc/sysctl.d/99-hamclock-kiosk.conf > /dev/null <<'SEOF'
vm.swappiness=10
vm.vfs_cache_pressure=50
vm.dirty_background_ratio=5
vm.dirty_ratio=10
SEOF
    sudo sysctl --system > /dev/null 2>&1 || true
elif [ "$KIOSK_MODE" = "tkinter" ]; then
    echo "Installing Tkinter + PIL for native widget display..."
    sudo apt install -y python3-tk python3-pil python3-pil.imagetk
fi

# Allow any user to start X (needed for systemd service)
sudo mkdir -p /etc/X11
sudo tee /etc/X11/Xwrapper.config > /dev/null <<XEOF
allowed_users=anybody
needs_root_rights=yes
XEOF

BROWSER=""
BROWSER_CMD=""
if [ "$KIOSK_MODE" = "browser" ]; then
    # Try browsers in order of lightness
    for pkg in surf epiphany-browser midori chromium-browser chromium; do
        if sudo apt install -y "$pkg" 2>&1 | tail -1; then
            case "$pkg" in
                surf) BROWSER="surf"; BROWSER_CMD="surf http://localhost:8080" ;;
                epiphany-browser) BROWSER="epiphany"; BROWSER_CMD="epiphany-browser --application-mode http://localhost:8080" ;;
                midori) BROWSER="midori"; BROWSER_CMD="midori -e Fullscreen -a http://localhost:8080" ;;
                chromium-browser|chromium) BROWSER="chromium"; BROWSER_CMD="$pkg --kiosk --noerrdialogs --disable-translate --no-first-run --disable-features=TranslateUI --disk-cache-size=0 http://localhost:8080" ;;
            esac
            break
        fi
    done

    if [ -z "$BROWSER" ]; then
        echo "ERROR: Could not install any browser (tried surf, epiphany, midori, chromium)."
        echo "Please install a browser manually and re-run this script."
        exit 1
    fi
    echo "Browser installed: $BROWSER"
fi

# Install / refresh the HamHQ application files.
#
# This used to be `if [ ! -f "$INSTALL_DIR/server.py" ]`, which meant a
# re-run on an existing Pi NEVER refreshed server.py or index.html — upgraders
# silently kept a months-old server while the native clients were updated
# underneath them, so client/server contract fixes never reached hardware.
# Every shipped file is now refreshed unconditionally on every run.
#
# Nothing here touches user state: settings live in /etc/hamclock-lite
# (settings.json, seeded separately below and never overwritten) and cached
# images live in /var/cache/hamclock-lite. $INSTALL_DIR holds program files only.
INSTALL_DIR="/opt/hamclock-lite"
FIRST_INSTALL=0
[ -f "$INSTALL_DIR/server.py" ] || FIRST_INSTALL=1

# First-run-only: create the program directory.
if [ "$FIRST_INSTALL" = "1" ]; then
    echo "Installing the HamHQ Lite server and native clients..."
    sudo mkdir -p "$INSTALL_DIR"
else
    echo "Refreshing the HamHQ Lite server and native clients (existing install detected)..."
fi
sudo mkdir -p "$INSTALL_DIR"

for _hc_file in server.py index.html hamclock_data.py hamclock_pygame.py hamclock_tkinter.py; do
    if [ -f "$SCRIPT_DIR/$_hc_file" ]; then
        sudo cp "$SCRIPT_DIR/$_hc_file" "$INSTALL_DIR/$_hc_file"
    else
        echo "WARNING: $SCRIPT_DIR/$_hc_file not found — leaving the installed copy alone" >&2
    fi
done
sudo chmod +x "$INSTALL_DIR/server.py" 2>/dev/null || true

# ---- Root-executed helper scripts + the version stamp ----------------------
#
# hamclock-update.sh and hamclock-apply-settings.sh are run BY ROOT, started by
# the systemd units installed near the end of this script. The dashboard runs
# as an unprivileged SERVICE_USER and is granted no sudo whatsoever; the single
# privileged thing it can do is create an empty flag file under
# /run/hamclock-lite, which a root-owned path unit notices. That boundary holds
# only while these two scripts are root-owned and NOT writable by SERVICE_USER
# — a service user who can edit a script that root executes already has root.
#
# So the ownership is asserted after the install rather than inherited from
# whatever umask is in effect, or from whatever ownership $INSTALL_DIR happens
# to carry on a Pi that has been hand-fixed at some point in its life.
assert_root_owned() {
    # assert_root_owned <file> <expected-octal-mode>
    local f="$1" want="$2" owner mode
    owner="$(stat -c '%U:%G' "$f" 2>/dev/null || echo '?')"
    mode="$(stat -c '%a' "$f" 2>/dev/null || echo '?')"
    if [ "$owner" != "root:root" ] || [ "$mode" != "$want" ]; then
        echo "FATAL: $f is owned by $owner with mode $mode; expected root:root $want." >&2
        echo "Refusing to continue: the unprivileged dashboard user must never be" >&2
        echo "able to modify a file that systemd executes as root." >&2
        exit 1
    fi
}

for _hc_root in hamclock-update.sh hamclock-apply-settings.sh; do
    if [ ! -f "$SCRIPT_DIR/scripts/$_hc_root" ]; then
        echo "ERROR: $SCRIPT_DIR/scripts/$_hc_root is missing — it is what the" >&2
        echo "root-side systemd units execute; refusing to install half of the" >&2
        echo "update/settings mechanism." >&2
        exit 1
    fi
    sudo install -o root -g root -m 0755 "$SCRIPT_DIR/scripts/$_hc_root" "$INSTALL_DIR/$_hc_root"
    assert_root_owned "$INSTALL_DIR/$_hc_root" 755
done

# installed_version() in hamclock-update.sh reads this file and nothing else.
# It deliberately never asks git — the single-file installer exists precisely
# for Pis with no checkout — so without the stamp every daily check would read
# 0.0.0 and report an update available forever.
if [ ! -f "$SCRIPT_DIR/VERSION" ]; then
    echo "ERROR: $SCRIPT_DIR/VERSION is missing; the update check has no way to" >&2
    echo "know what is installed." >&2
    exit 1
fi
sudo install -o root -g root -m 0644 "$SCRIPT_DIR/VERSION" "$INSTALL_DIR/VERSION"
assert_root_owned "$INSTALL_DIR/VERSION" 644
echo "Installed version: $(cat "$INSTALL_DIR/VERSION")"

# ---- Remove stale files left by earlier versions ---------------------------
# $INSTALL_DIR is owned exclusively by this installer, so any program file in it
# that we no longer ship is a leftover from an older version.
#
# Bytecode is the case that actually bites. The pygame unit runs
# `python3 -O -m compileall` as an ExecStartPre (Tier 1c), and compileall only
# ever ADDS .pyc files — it never prunes them. A module dropped in a later
# release therefore leaves an importable orphan in __pycache__ forever, which
# can shadow a since-renamed import long after the .py is gone. Wiping the cache
# here costs nothing: the next service start rebuilds it with -O.
#
# User state is deliberately out of reach — settings live in /etc/hamclock-lite
# and cached images in /var/cache/hamclock-lite, both outside $INSTALL_DIR.
# The systemd units are rewritten unconditionally every run, so they cannot go
# stale and are not touched here.
#
# Set HAMCLOCK_SKIP_CLEAN=1 to skip this step.
# hamclock-update.sh and hamclock-apply-settings.sh MUST be listed: the sweep
# below deletes every *.sh in $INSTALL_DIR that is not shipped, so omitting them
# would delete the two root helpers moments after installing them and leave the
# path units pointing at nothing.
HAMCLOCK_SHIPPED_FILES="server.py index.html hamclock_data.py hamclock_pygame.py hamclock_tkinter.py kiosk.sh hamclock-update.sh hamclock-apply-settings.sh VERSION"

cleanup_stale_install() {
    if [ "${HAMCLOCK_SKIP_CLEAN:-0}" = "1" ]; then
        echo "Skipping stale-file cleanup (HAMCLOCK_SKIP_CLEAN=1)"
        return 0
    fi
    [ -d "$INSTALL_DIR" ] || return 0

    _hc_cleaned=0

    if [ -d "$INSTALL_DIR/__pycache__" ]; then
        sudo rm -rf "$INSTALL_DIR/__pycache__"
        echo "  removed stale bytecode cache (__pycache__/)"
        _hc_cleaned=$((_hc_cleaned + 1))
    fi

    # Only file types we have ever shipped, so a file the operator deliberately
    # parked here is left alone rather than silently deleted.
    for _hc_stale in "$INSTALL_DIR"/*.py "$INSTALL_DIR"/*.pyc "$INSTALL_DIR"/*.pyo \
                     "$INSTALL_DIR"/*.html "$INSTALL_DIR"/*.sh "$INSTALL_DIR"/*.bak \
                     "$INSTALL_DIR"/*.orig "$INSTALL_DIR"/*.rej "$INSTALL_DIR"/*.tmp \
                     "$INSTALL_DIR"/*~; do
        [ -f "$_hc_stale" ] || continue
        _hc_base=$(basename "$_hc_stale")
        case " $HAMCLOCK_SHIPPED_FILES " in
            *" $_hc_base "*) continue ;;
        esac
        sudo rm -f "$_hc_stale"
        echo "  removed stale file: $_hc_base"
        _hc_cleaned=$((_hc_cleaned + 1))
    done

    if [ "$_hc_cleaned" -gt 0 ]; then
        echo "Cleaned $_hc_cleaned stale item(s) from $INSTALL_DIR"
    fi
    return 0
}

echo "Checking for stale files from earlier versions..."
cleanup_stale_install

# ---- Pre-compile bytecode as root, here, not at service start --------------
# The hamclock-lite unit runs as User=$SERVICE_USER (non-root) while
# $INSTALL_DIR is root-owned, so the service user cannot CREATE
# $INSTALL_DIR/__pycache__. The unit's `compileall` ExecStartPre only ever
# worked because that directory already happened to exist; once the cleanup
# above removes it, ExecStartPre dies with PermissionError and systemd refuses
# to start the service ("control process exited with error code").
#
# Compiling here, as root, is also simply the right place: the .py files change
# only at install time, so there is nothing for a per-start pass to discover.
# Both variants are produced because PYTHONOPTIMIZE=1 (pygame mode) looks for
# .opt-1.pyc while browser/tkinter mode looks for the plain .pyc.
echo "Pre-compiling bytecode..."
sudo python3 -m compileall -q "$INSTALL_DIR" >/dev/null 2>&1 || true
sudo python3 -O -m compileall -q "$INSTALL_DIR" >/dev/null 2>&1 || true

# Copy X11 monitor config for auto-detect resolution (16-bit saves RAM on Pi 1)
sudo cp "$SCRIPT_DIR/10-monitor.conf" /usr/share/X11/xorg.conf.d/10-monitor.conf 2>/dev/null || true

# Ensure adequate swap — a 512MB Pi 1 running X + a browser has no RAM
# headroom, and an OOM kill is a common cause of the kiosk dropping to the CLI.
CUR_SWAP=$(free -m 2>/dev/null | awk '/Swap:/{print $2}')
if [ "${CUR_SWAP:-0}" -lt 512 ]; then
    echo "Configuring 512MB of swap (current: ${CUR_SWAP:-0}MB)..."
    if [ -f /etc/dphys-swapfile ]; then
        sudo sed -i 's/^#\?CONF_SWAPSIZE=.*/CONF_SWAPSIZE=512/' /etc/dphys-swapfile
        grep -q '^CONF_SWAPSIZE=' /etc/dphys-swapfile || \
            echo 'CONF_SWAPSIZE=512' | sudo tee -a /etc/dphys-swapfile > /dev/null
        sudo dphys-swapfile setup && sudo dphys-swapfile swapon || true
    elif [ ! -f /swapfile ]; then
        sudo fallocate -l 512M /swapfile 2>/dev/null || \
            sudo dd if=/dev/zero of=/swapfile bs=1M count=512
        sudo chmod 600 /swapfile
        sudo mkswap /swapfile && sudo swapon /swapfile || true
        grep -q '/swapfile' /etc/fstab 2>/dev/null || \
            echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab > /dev/null
    fi
fi

# Detect the user
SERVICE_USER="${SUDO_USER:-$USER}"

# ---- Phase 4: settings directory + hamhq-setup command ----
sudo install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0755 /etc/hamclock-lite

# Install the hamhq-setup command. hamclock-setup, its name before, stays.
sudo tee /usr/local/bin/hamclock-setup > /dev/null <<'HSEOF'
#!/bin/sh
# Thin wrapper around the pygame client's --setup-cli mode.
exec python3 /opt/hamclock-lite/hamclock_pygame.py --setup-cli "$@"
HSEOF
sudo chmod 0755 /usr/local/bin/hamclock-setup
sudo ln -sfn hamclock-setup /usr/local/bin/hamhq-setup

# Add user to video and tty groups for X server access
sudo usermod -aG video,tty,input "$SERVICE_USER"

# Write the hamclock-lite unit. This is rewritten on EVERY run (it used to sit
# inside `if ! systemctl is-enabled hamclock-lite`, so an existing box never
# picked up unit changes such as CacheDirectory=). Only enable/start is
# first-run behaviour; a re-run is covered by the explicit restart further down.
# Tier 1c: pygame-mode only — reduce glibc arena fragmentation, strip
# asserts/docstrings, and pre-compile .pyc once at service start so
# subsequent imports skip the bytecode compile path on a 512 MB Pi.
LITE_PYGAME_ENV=""
LITE_PYGAME_PRE=""
if [ "$KIOSK_MODE" = "pygame" ]; then
    LITE_PYGAME_ENV="Environment=MALLOC_ARENA_MAX=1 PYTHONOPTIMIZE=1 PYTHONDONTWRITEBYTECODE=1"
    # Leading '-': failure here must never block startup. The install already
    # compiled this as root; the service user cannot write $INSTALL_DIR, so a
    # non-zero exit is expected whenever anything is genuinely out of date and
    # is not a reason to refuse to run — worst case Python compiles in memory.
    LITE_PYGAME_PRE="ExecStartPre=-/usr/bin/python3 -O -m compileall -q /opt/hamclock-lite"
fi
# CacheDirectory= makes systemd create/chown /var/cache/hamclock-lite for the
# service user, which is where server.py persists the fetched images so a warm
# boot paints immediately instead of waiting on the network. Needs systemd>=235
# (Buster 241, Bullseye 247, Bookworm 252).
sudo tee /etc/systemd/system/hamclock-lite.service > /dev/null <<EOF
[Unit]
Description=HamHQ Lite Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
CacheDirectory=hamclock-lite
# The request directory for the privilege boundary. The dashboard's ONLY
# privileged action is creating an empty flag file in here; the root path units
# watch for it. RuntimeDirectory= makes systemd create /run/hamclock-lite owned
# by this same User=, so the service user can write flag files while the status
# files root drops alongside them stay root-owned.
# It has to be systemd's job rather than a one-time mkdir at install: /run is a
# tmpfs and is empty again after every reboot.
# Preserve=yes keeps the directory across a restart of THIS unit — the updater
# restarts hamclock-lite mid-apply, and without it the directory and the status
# file the dashboard is polling would disappear underneath the update.
RuntimeDirectory=hamclock-lite
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
$LITE_PYGAME_ENV
$LITE_PYGAME_PRE
ExecStart=/usr/bin/python3 $INSTALL_DIR/server.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
if ! systemctl is-enabled hamclock-lite &>/dev/null; then
    sudo systemctl enable hamclock-lite
    sudo systemctl start hamclock-lite
fi

# Create kiosk launch script
if [ "$KIOSK_MODE" = "browser" ]; then
    sudo tee /opt/hamclock-lite/kiosk.sh > /dev/null <<KIOSKEOF
#!/bin/bash
# Wait for HamHQ server to be ready (Pi 1 boots slowly — allow 2 min)
for i in \$(seq 1 120); do
    if curl -s http://localhost:8080/api/health > /dev/null 2>&1; then
        break
    fi
    sleep 1
done

# Disable screen blanking and power management
xset s off
xset -dpms
xset s noblank

# Show a real cursor (fbdev has no HW cursor; without this nothing is drawn)
# then auto-hide it after 3s idle.
xsetroot -cursor_name left_ptr
unclutter -idle 3 -root &

# Start matchbox window manager (auto-maximizes all windows)
matchbox-window-manager -use_titlebar no -use_desktop_mode plain &
sleep 1

# Launch browser (matchbox will maximize it). Relaunch it if it ever exits —
# crashed, OOM-killed, or closed cleanly — so the kiosk never falls back to the
# bare console. This loop keeps the X server alive across browser restarts.
while true; do
    $BROWSER_CMD
    echo "kiosk: browser exited (\$?), relaunching in 2s..." >&2
    sleep 2
done
KIOSKEOF
elif [ "$KIOSK_MODE" = "tkinter" ]; then
    sudo tee /opt/hamclock-lite/kiosk.sh > /dev/null <<'KIOSKEOF'
#!/bin/bash
# Wait for HamHQ server to be ready (Pi 1 boots slowly — allow 2 min)
for i in $(seq 1 120); do
    if curl -s http://localhost:8080/api/health > /dev/null 2>&1; then
        break
    fi
    sleep 1
done
# Disable screen blanking
xset s off
xset -dpms
xset s noblank
# Launch Tkinter native client (replaces browser; still needs X). Relaunch it
# if it ever exits so the kiosk never falls back to the bare console; the loop
# keeps the X server alive across client restarts.
while true; do
    python3 /opt/hamclock-lite/hamclock_tkinter.py
    echo "kiosk: tkinter client exited ($?), relaunching in 2s..." >&2
    sleep 2
done
KIOSKEOF
elif [ "$KIOSK_MODE" = "pygame" ]; then
    sudo tee /opt/hamclock-lite/kiosk.sh > /dev/null <<'KIOSKEOF'
#!/bin/bash
# Wait for HamHQ server to be ready (Pi 1 boots slowly — allow 2 min)
for i in $(seq 1 120); do
    if curl -s http://localhost:8080/api/health > /dev/null 2>&1; then
        break
    fi
    sleep 1
done
# Pygame framebuffer mode: no X server, SDL draws directly to /dev/fb0.
# Driver selection is owned by the Python ladder in hamclock_pygame._init_display
# (fbcon -> kmsdrm -> x11 -> dummy). We keep SDL_FBDEV as a hint for the fbcon
# rung of the ladder.
export SDL_FBDEV=/dev/fb0
# Relaunch the client if it ever exits so the kiosk never falls back to the
# bare console (e.g. an SDL/framebuffer error after an HDMI hotplug).
while true; do
    python3 /opt/hamclock-lite/hamclock_pygame.py
    echo "kiosk: pygame client exited ($?), relaunching in 2s..." >&2
    sleep 2
done
KIOSKEOF
fi
sudo chmod +x /opt/hamclock-lite/kiosk.sh

# --- Phase 5: pygame-mode reinstall detection -----------------------------
# Decide whether to: keep an existing user settings file untouched,
# seed a default settings file for a Pi already running the OLD pygame
# mode (service unit present, settings absent), or treat this as a
# truly fresh install where the wizard will auto-launch on first boot.
if [ "$KIOSK_MODE" = "pygame" ]; then
    SETTINGS_FILE="/etc/hamclock-lite/settings.json"
    SERVICE_UNIT="/etc/systemd/system/hamclock-kiosk.service"
    if [ -f "$SETTINGS_FILE" ]; then
        REINSTALL_DECISION="keep-settings"
    elif [ -f "$SERVICE_UNIT" ]; then
        REINSTALL_DECISION="seed-defaults"
    else
        REINSTALL_DECISION="fresh-install"
    fi
    echo "Pygame reinstall decision: $REINSTALL_DECISION"

    # Detect a pre-existing BROWSER-mode kiosk service so we can warn that
    # localStorage doesn't migrate. We look for the browser-mode ExecStart
    # signature in the existing unit file.
    PRIOR_MODE_HINT=""
    if [ -f "$SERVICE_UNIT" ]; then
        if grep -q "surf\|midori\|chromium" "$SERVICE_UNIT" 2>/dev/null; then
            PRIOR_MODE_HINT="browser"
        elif grep -q "hamclock_pygame.py" "$SERVICE_UNIT" 2>/dev/null; then
            PRIOR_MODE_HINT="pygame"
        fi
    fi

    if [ "$REINSTALL_DECISION" != "fresh-install" ] \
        && [ "$PRIOR_MODE_HINT" = "browser" ]; then
        echo ""
        echo "NOTICE: Browser localStorage (theme, callsign) is not migrated to pygame mode."
        echo "Run 'sudo hamhq-setup' to re-enter your settings."
        echo ""
    fi

    if [ "$REINSTALL_DECISION" = "seed-defaults" ] \
        || [ "$REINSTALL_DECISION" = "fresh-install" ]; then
        # Always seed a default settings.json so the wizard never
        # auto-launches on first boot — a headless Pi 1B has no USB
        # keyboard to drive it. User runs `sudo hamhq-setup` later.
        sudo install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0755 /etc/hamclock-lite
        if [ ! -f "$SETTINGS_FILE" ]; then
            sudo tee "$SETTINGS_FILE" >/dev/null <<'SETTINGSEOF'
{
  "callsign": "N0CALL",
  "timezone": "UTC",
  "theme": "kstate",
  "ntp": ""
}
SETTINGSEOF
            sudo chown $SERVICE_USER:$SERVICE_USER "$SETTINGS_FILE"
            sudo chmod 0644 "$SETTINGS_FILE"
        fi
        echo "Run 'sudo hamhq-setup --callsign W1ABC ...' to personalize your settings."
    fi
    # Keep-settings case: do nothing — wizard will not run.
fi
# --- end Phase 5 reinstall detection -------------------------------------

# Create kiosk systemd service
if [ "$KIOSK_MODE" = "pygame" ]; then
    sudo tee /etc/systemd/system/hamclock-kiosk.service > /dev/null <<EOF
[Unit]
Description=HamHQ Lite display (pygame framebuffer)
After=hamclock-lite.service
Wants=hamclock-lite.service
# Never stop retrying — a fast-failing display must not leave the bare console.
StartLimitIntervalSec=0

[Service]
Type=simple
User=$SERVICE_USER
Environment=HAMCLOCK_SERVICE_USER=$SERVICE_USER
StandardInput=tty
StandardOutput=tty
# stderr would follow stdout to tty7, behind the display. It is the client's
# log (a report that could not be sent, a crash), so keep it readable:
#   journalctl -u hamclock-kiosk
StandardError=journal
TTYPath=/dev/tty7
TTYReset=yes
TTYVHangup=yes
# Force the kernel to switch to tty7 BEFORE the kiosk launches so the
# pygame client can't paint invisibly while tty1 stays foreground.
ExecStartPre=/usr/bin/chvt 7
ExecStart=/opt/hamclock-lite/kiosk.sh
# Restart on ANY exit (including clean exit 0), not just failures.
Restart=always
RestartSec=10
# Prefer to OOM-kill other processes before this display service.
OOMScoreAdjust=-250

[Install]
WantedBy=multi-user.target
EOF
else
    sudo tee /etc/systemd/system/hamclock-kiosk.service > /dev/null <<EOF
[Unit]
Description=HamHQ Lite display
After=hamclock-lite.service
Wants=hamclock-lite.service
# Never stop retrying — this also lets X recover once a flaky HDMI/EDID
# handshake finally succeeds, instead of giving up to the bare console.
StartLimitIntervalSec=0

[Service]
Type=simple
User=$SERVICE_USER
Environment=HAMCLOCK_SERVICE_USER=$SERVICE_USER
Environment=DISPLAY=:0
StandardInput=tty
StandardOutput=tty
TTYPath=/dev/tty7
TTYReset=yes
TTYVHangup=yes
# Force the kernel to switch to tty7 BEFORE the kiosk launches so the
# X server can't paint invisibly while tty1 stays foreground.
ExecStartPre=/usr/bin/chvt 7
ExecStart=/usr/bin/xinit /opt/hamclock-lite/kiosk.sh -- :0 vt7
# Restart on ANY exit (including clean exit 0), not just failures.
Restart=always
RestartSec=10
# Prefer to OOM-kill other processes before this display service.
OOMScoreAdjust=-250

[Install]
WantedBy=multi-user.target
EOF
fi

# ---- Root-owned update / settings units ------------------------------------
# The root half of the privilege model: two path units watching for the flag
# files the dashboard is allowed to create, the services they trigger, the
# daily check timer, and the boot-time NTP applier.
HAMCLOCK_ROOT_UNITS="hamclock-update.path hamclock-update.service hamclock-update-check.timer hamclock-update-check.service hamclock-apply-settings.path hamclock-apply-settings.service hamclock-apply-settings-boot.service"
# Only these four are activated directly. The three left out are *triggered*
# units — a .path or the .timer starts them. Enabling a triggered unit would
# additionally run it unconditionally at every boot, which for
# hamclock-update.service means attempting an update on every reboot.
HAMCLOCK_ENABLE_UNITS="hamclock-update-check.timer hamclock-update.path hamclock-apply-settings.path hamclock-apply-settings-boot.service"

enable_hamclock_root_units() {
    sudo systemctl daemon-reload
    local _u
    for _u in $HAMCLOCK_ENABLE_UNITS; do
        sudo systemctl enable "$_u"
        # A unit that will not start right now (no network yet, no settings
        # file yet) is not a reason to fail the install — it is enabled, and
        # the next boot will run it.
        sudo systemctl start "$_u" \
            || echo "note: $_u did not start now; it is enabled and runs at boot" >&2
    done
}

for _hc_unit in $HAMCLOCK_ROOT_UNITS; do
    if [ ! -f "$SCRIPT_DIR/systemd/$_hc_unit" ]; then
        echo "ERROR: $SCRIPT_DIR/systemd/$_hc_unit is missing; refusing to install" >&2
        echo "a partial update/settings mechanism." >&2
        exit 1
    fi
    sudo install -o root -g root -m 0644 "$SCRIPT_DIR/systemd/$_hc_unit" \
        "/etc/systemd/system/$_hc_unit"
    assert_root_owned "/etc/systemd/system/$_hc_unit" 644
done
enable_hamclock_root_units

sudo systemctl daemon-reload
sudo systemctl enable hamclock-lite hamclock-kiosk
# Always restart to pick up any file changes. This is also what gives
# /run/hamclock-lite its RuntimeDirectory= ownership on an upgrade of a Pi
# whose hamclock-lite unit predates that setting.
sudo systemctl restart hamclock-lite
sudo systemctl restart hamclock-kiosk

# Disable console blanking (must stay on a single line in cmdline.txt)
CMDLINE=""
if [ -f /boot/firmware/cmdline.txt ]; then
    CMDLINE="/boot/firmware/cmdline.txt"
elif [ -f /boot/cmdline.txt ]; then
    CMDLINE="/boot/cmdline.txt"
fi
if [ -n "$CMDLINE" ]; then
    if ! grep -q "consoleblank=0" "$CMDLINE"; then
        sudo sed -i 's/$/ consoleblank=0/' "$CMDLINE"
    fi
fi

# Force HDMI output even if no monitor detected at boot
BOOT_CONFIG=""
if [ -f /boot/firmware/config.txt ]; then
    BOOT_CONFIG="/boot/firmware/config.txt"
elif [ -f /boot/config.txt ]; then
    BOOT_CONFIG="/boot/config.txt"
fi
if [ -n "$BOOT_CONFIG" ]; then
    grep -q "hdmi_force_hotplug" "$BOOT_CONFIG" || sudo sh -c "echo 'hdmi_force_hotplug=1' >> $BOOT_CONFIG"
    grep -q "hdmi_drive" "$BOOT_CONFIG" || sudo sh -c "echo 'hdmi_drive=2' >> $BOOT_CONFIG"
fi

echo ""
echo "=== Kiosk Mode Installed ($KIOSK_MODE) ==="
echo "HamHQ Lite will now display fullscreen on this Pi's monitor."
echo "It will auto-start on every boot."
echo ""
if [ "$KIOSK_MODE" = "browser" ]; then
    echo "Browser: $BROWSER"
elif [ "$KIOSK_MODE" = "pygame" ]; then
    echo "Display: Native Pygame (framebuffer, no X11)"
elif [ "$KIOSK_MODE" = "tkinter" ]; then
    echo "Display: Native Tkinter (xinit + X11)"
fi
echo ""
echo "Commands:"
echo "  sudo systemctl status hamclock-kiosk   — check kiosk status"
echo "  sudo systemctl restart hamclock-kiosk  — restart display"
echo "  sudo systemctl stop hamclock-kiosk     — stop display"
echo "  sudo systemctl disable hamclock-kiosk  — disable auto-start"
echo ""
echo "To go back to normal CLI, run:"
echo "  sudo systemctl disable hamclock-kiosk"
echo "  sudo systemctl stop hamclock-kiosk"
echo ""
PI_IP=$(hostname -I | awk '{print $1}')
echo "Also accessible from any browser at: http://${PI_IP}:8080"
