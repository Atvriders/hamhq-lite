"""Native Pygame client for HamClock Lite.

Replaces the browser on a Raspberry Pi 1 Model B, fetching data from
the same /api/* endpoints as the web UI but rendering directly with
Pygame/SDL for a ~50 MB RAM and ~10% CPU win over the browser stack.
"""

import argparse
import collections
import gc
import io
import json
import math
import os
import sys
import threading
import time
import urllib.error

import pygame

from hamclock_data import HamClockData

import pwd
import grp
import re
import tempfile

# Re-exported so tests can monkeypatch hamclock_pygame._urlopen / _Request and
# the diagnostics sender picks up the fake — same patch-site convention
# hamclock_data uses. urllib.request is already resident (hamclock_data imports
# it at module scope), so this costs no extra RAM on the Pi.
from urllib.request import Request as _Request, urlopen as _urlopen


def _log(msg):
    """One line to stderr, flushed, for things an operator has to be able to
    find afterwards.

    Newlines are folded out because the only variable part of these lines is
    an exception string, and a report failure that spreads over three journal
    entries is a report failure that greps as one line and two orphans.

    The kiosk runs under systemd, so stderr is the journal. A report used to
    leave no trace there at all — the only evidence a send had happened was a
    status-bar line that aged out after 10 s, which is no help to anyone
    reading `journalctl -u hamclock-lite` an hour later. Flushed because the
    interesting lines are the ones written just before something wedges."""
    try:
        print(str(msg).replace('\n', ' ').replace('\r', ' '),
              file=sys.stderr, flush=True)
    except Exception:
        pass


# ---- Settings layer (Phase 4) ----
SETTINGS_PATH = "/etc/hamclock-lite/settings.json"
SETTINGS_DIR = "/etc/hamclock-lite"

DEFAULT_SETTINGS = {
    "callsign": "",
    "timezone": "UTC",
    "theme": "kstate",
    "ntp": "",
}

# Opt-in diagnostics: the random per-Pi report id lives in the same
# settings.json as the four keys above, but deliberately NOT in
# DEFAULT_SETTINGS. There is no sensible default for it — a Pi that has never
# opened the report dialog has no id at all — and load_settings() must keep
# returning exactly the four keys above for a fresh install (an installed
# base, the wizard, --setup-cli and the settings tests all round-trip that
# exact shape). It is created on first use by _get_or_create_device_id() and
# carried through load_settings/--setup-cli once it exists.
DEVICE_ID_KEY = "device_id"


def _resolve_service_ids():
    """Return (uid, gid) for the SERVICE_USER, or (None, None) if unknown.

    Used only when running as root (CLI under sudo). The wizard runs as
    SERVICE_USER already and skips this path."""
    name = os.environ.get("HAMCLOCK_SERVICE_USER") or os.environ.get("SUDO_USER")
    if not name:
        return (None, None)
    try:
        pw = pwd.getpwnam(name)
        return (pw.pw_uid, pw.pw_gid)
    except KeyError:
        return (None, None)


SERVICE_UID, SERVICE_GID = _resolve_service_ids()


def load_settings(path: str = SETTINGS_PATH) -> dict:
    """Return settings dict, falling back to DEFAULT_SETTINGS on any error.

    Tolerates a transient JSONDecodeError (mid-replace race) by retrying
    once after 200 ms before treating the file as missing."""
    for attempt in (0, 1):
        try:
            with open(path, "r") as f:
                data = json.load(f)
            merged = dict(DEFAULT_SETTINGS)
            if isinstance(data, dict):
                for k in DEFAULT_SETTINGS:
                    if k in data and isinstance(data[k], str):
                        merged[k] = data[k]
                # Carry an already-assigned diagnostics report id through, so
                # repeat reports from this Pi correlate across reboots. Absent
                # (the common case) the key simply is not in the result.
                did = data.get(DEVICE_ID_KEY)
                if isinstance(did, str) and did:
                    merged[DEVICE_ID_KEY] = did
            return merged
        except FileNotFoundError:
            return dict(DEFAULT_SETTINGS)
        except json.JSONDecodeError:
            if attempt == 0:
                time.sleep(0.2)
                continue
            print("[settings] malformed %s; using defaults" % path,
                  file=sys.stderr)
            return dict(DEFAULT_SETTINGS)
        except OSError as e:
            print("[settings] cannot read %s: %s" % (path, e),
                  file=sys.stderr)
            return dict(DEFAULT_SETTINGS)
    return dict(DEFAULT_SETTINGS)


def write_settings(d: dict, path: str = SETTINGS_PATH) -> None:
    """Atomic write: tempfile in same dir + fsync + os.replace + chmod 0644.

    When running as root, attempts to chown to SERVICE_UID/SERVICE_GID so the
    file is owned by the service user regardless of who invoked the CLI.
    PermissionError on chown is expected (wizard already runs as SERVICE_USER)
    and is suppressed."""
    dirpath = os.path.dirname(path) or "."
    os.makedirs(dirpath, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="settings.json.tmp.", dir=dirpath)
    os.close(fd)
    try:
        with open(tmp, "w") as f:
            json.dump(d, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if SERVICE_UID is not None and SERVICE_GID is not None:
        try:
            os.chown(path, SERVICE_UID, SERVICE_GID)
        except PermissionError:
            pass
        except OSError as e:
            print("[settings] chown failed: %s" % e, file=sys.stderr)


_CALLSIGN_RE = re.compile(r"^[A-Z0-9/]{3,10}$")


def validate_callsign(s: str) -> tuple:
    """Validate amateur callsign per Phase 4 spec rules.

    Required:
      - regex ^[A-Z0-9/]{3,10}$ after uppercasing
      - stripped of '/', length 3-9
      - at least one letter and at least one digit (in stripped form)
    Returns (ok, error_msg). On success error_msg is ''."""
    if s is None:
        return (False, "callsign required")
    up = s.upper()
    if not up:
        return (False, "callsign required")
    if not _CALLSIGN_RE.match(up):
        return (False, "use A-Z, 0-9, / (3-10 chars)")
    stripped = up.replace("/", "")
    if not (3 <= len(stripped) <= 9):
        return (False, "must be 3-9 letters/digits (excluding /)")
    has_letter = any("A" <= c <= "Z" for c in stripped)
    has_digit = any("0" <= c <= "9" for c in stripped)
    if not has_letter:
        return (False, "must contain at least one letter")
    if not has_digit:
        return (False, "must contain at least one digit")
    return (True, "")


def validate_timezone(s: str) -> tuple:
    """Validate IANA timezone name.

    ok iff s is a member of zoneinfo.available_timezones().
    Returns (ok, error_msg)."""
    if not s:
        return (False, "timezone required")
    try:
        from zoneinfo import available_timezones
    except ImportError:
        # zoneinfo is stdlib on Python 3.9+; if unavailable, accept anything
        # to avoid blocking the wizard on a non-Pi dev box.
        return (True, "")
    if s in available_timezones():
        return (True, "")
    return (False, "unknown timezone (use IANA name like America/Chicago)")


# ---- NTP server validation ----
#
# This mirrors valid_one()/valid_ntp_list() in
# scripts/hamclock-apply-settings.sh, and must keep mirroring them: the shell
# is what actually writes the root-owned timesyncd drop-in, so a value this
# side accepts but the root side refuses becomes a setting that silently never
# applies, with the operator's only clue an hour of wrong clock.
#
# THIS COPY IS NOT THE SECURITY BOUNDARY. settings.json is writable by the
# unprivileged service user, so the root applier re-validates from scratch and
# never trusts that the wizard checked. This exists purely to put the error
# under the operator's cursor while they can still fix it.
#
# Deliberately NOT a DNS check. The box may be pointed at an internal time
# server on a network that is not up yet, and a Pi 1 has no RTC, so at setup
# time the clock is routinely wrong and the LAN routinely absent. Format is
# the only thing that can honestly be decided here; reachability is the root
# side's business, after saving.
NTP_MAX_LEN = 512        # whole list; matches the shell's `[ ${#v} -le 512 ]`
NTP_MAX_HOST_LEN = 253   # one element; matches the shell's `[ ${#s} -le 253 ]`

# A hostname or an IPv4/IPv6 literal, and nothing else. No spaces, no '#', no
# '=', no quotes, no shell metacharacters: this string is written into a
# systemd config as root, so anything that could open a second directive is
# refused outright.
_NTP_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.:-]*[A-Za-z0-9])?$")
_NTP_DIGITS_DOTS_RE = re.compile(r"^[0-9.]+$")


def _valid_ntp_host(s: str) -> bool:
    """One element of an NTP= list. Parity with the shell's valid_one()."""
    if not s or len(s) > NTP_MAX_HOST_LEN:
        return False
    if not _NTP_HOST_RE.match(s):
        return False
    if _NTP_DIGITS_DOTS_RE.match(s):
        # A bare run of digits and dots that is not a valid dotted quad is a
        # typo ('192.168.1'), not a hostname. Catching it here beats a
        # silently broken time source.
        octets = s.split(".")
        if len(octets) != 4:
            return False
        for o in octets:
            if not (1 <= len(o) <= 3) or int(o) > 255:
                return False
    return True


def normalize_ntp(s) -> str:
    """Collapse whitespace to single spaces; '' when there is nothing to set.

    Applied before the value is written to settings.json so the root side
    never sees the whitespace-only string, which its word-splitting loop reads
    as an empty list but its `[ -z ]` guard does not."""
    if not isinstance(s, str):
        return ""
    return " ".join(s.split())


def validate_ntp_list(s) -> tuple:
    """Strict parity with `hamclock-apply-settings.sh --validate`.

    Empty is INVALID here, exactly as it is there. The wizard wants the
    optional-field semantics instead — use validate_ntp() for that.
    Returns (ok, error_msg)."""
    if not isinstance(s, str) or not s.strip():
        return (False, "NTP server required")
    if len(s) > NTP_MAX_LEN:
        return (False, "too long (max %d characters)" % NTP_MAX_LEN)
    for one in s.split():
        if not _valid_ntp_host(one):
            return (False, "invalid server: %s" % one[:28])
    return (True, "")


def validate_ntp(s) -> tuple:
    """Wizard-facing NTP validator. The field is OPTIONAL.

    Empty means "use the distro's default time servers", which is a perfectly
    good answer and the one most operators want. A non-empty value may be a
    space-separated list — systemd's NTP= takes several, and that is how
    fallbacks are specified. Returns (ok, error_msg)."""
    if s is None:
        return (True, "")
    if not isinstance(s, str):
        return (False, "invalid value")
    if not s.strip():
        return (True, "")
    return validate_ntp_list(s)


# ---- The unprivileged half of the privilege boundary ----
#
# THIS PROCESS RUNS AS AN UNPRIVILEGED SERVICE USER WITH NO SUDO AT ALL. The
# only privileged thing it can cause to happen is the creation of an empty
# flag file under /run/hamclock-lite. A root-owned systemd .path unit notices
# that file and starts the matching root service, which then re-reads and
# re-validates everything itself and decides what to do.
#
# So this side never downloads, never verifies, never installs and never
# writes a root-owned path. It asks. What gets installed, and whether the
# request is honoured at all, is not ours to say — which is the point: a
# compromised dashboard can ask for an update it cannot choose the contents
# of, and can suggest an NTP value that root will re-check character by
# character before writing.
RUN_DIR = "/run/hamclock-lite"
UPDATE_REQUEST_NAME = "update.request"
SETTINGS_REQUEST_NAME = "settings.request"
UPDATE_STATUS_NAME = "update-status.json"

# Read cap for the status file. It is ~150 bytes; anything vastly larger is
# not a status file and is not worth parsing.
UPDATE_STATUS_MAX_BYTES = 16 * 1024


def _run_path(name, run_dir=None):
    return os.path.join(RUN_DIR if run_dir is None else run_dir, name)


def _touch_request(path):
    """Create the empty request flag. Returns True/False; never raises.

    Failure is ordinary, not exceptional: a dev box has no /run/hamclock-lite
    at all. The caller tells the operator; nothing crashes the render loop
    over it."""
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # O_APPEND rather than truncate: the file's existence is the entire
        # message, and PathExists= is what the unit watches.
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o644)
        os.close(fd)
        return True
    except OSError as e:
        print("[request] could not create %s: %s" % (path, e),
              file=sys.stderr)
        return False


def request_settings_apply(run_dir=None):
    """Ask root to apply the NTP server recorded in settings.json.

    Root re-reads the file and re-validates the value; nothing about it is
    passed through this call."""
    return _touch_request(_run_path(SETTINGS_REQUEST_NAME, run_dir))


def request_update(run_dir=None):
    """Ask root to install the available update.

    This is the whole of the client's involvement in updating. It does not
    fetch the manifest, check the SHA-256, unpack, install or restart
    anything — hamclock-update.sh does all of that as root and verifies the
    download itself."""
    return _touch_request(_run_path(UPDATE_REQUEST_NAME, run_dir))


def read_update_status(run_dir=None):
    """Parse /run/hamclock-lite/update-status.json, or return None.

    A missing file is the NORMAL state — the check runs once a day and a Pi
    that has not reached 07:00 yet has never written one. So this never logs
    and never raises: no file, an unparseable file, a truncated file mid-write
    and a file that is not a JSON object all read as "nothing to say"."""
    try:
        with open(_run_path(UPDATE_STATUS_NAME, run_dir), "r") as f:
            raw = f.read(UPDATE_STATUS_MAX_BYTES)
        d = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    return d


class TextField:
    """Single-line text input widget for the setup wizard.

    handle_event returns one of:
      'submit' (Enter), 'next' (Tab / Down), 'cancel' (Esc), or None.
    Shift+Tab and Up are returned by the wizard via handle_event as 'prev'
    handled at the panel level — TextField itself returns 'next' on Tab/Down
    and 'submit'/'cancel' on Enter/Esc; the panel inspects modifiers.
    """

    def __init__(self, rect, initial="", max_len=32,
                 validator=None, label=""):
        self.rect = rect
        self.text = initial
        self.cursor = len(initial)
        self.max_len = max_len
        self.validator = validator
        self.label = label
        self.error = ""

    def _validate(self):
        if self.validator is None:
            self.error = ""
            return True
        ok, err = self.validator(self.text)
        self.error = "" if ok else err
        return ok

    def handle_event(self, ev):
        if ev.type != pygame.KEYDOWN:
            return None
        key = ev.key
        if key == pygame.K_RETURN or key == pygame.K_KP_ENTER:
            self._validate()
            return "submit"
        if key == pygame.K_TAB or key == pygame.K_DOWN:
            self._validate()
            return "next"
        if key == pygame.K_UP:
            self._validate()
            return "prev"
        if key == pygame.K_ESCAPE:
            return "cancel"
        if key == pygame.K_BACKSPACE:
            if self.cursor > 0:
                self.text = (self.text[:self.cursor - 1]
                             + self.text[self.cursor:])
                self.cursor -= 1
                self._validate()
            return None
        if key == pygame.K_DELETE:
            if self.cursor < len(self.text):
                self.text = (self.text[:self.cursor]
                             + self.text[self.cursor + 1:])
                self._validate()
            return None
        if key == pygame.K_LEFT:
            self.cursor = max(0, self.cursor - 1)
            return None
        if key == pygame.K_RIGHT:
            self.cursor = min(len(self.text), self.cursor + 1)
            return None
        if key == pygame.K_HOME:
            self.cursor = 0
            return None
        if key == pygame.K_END:
            self.cursor = len(self.text)
            return None
        ch = ev.unicode or ""
        if ch and ch.isprintable():
            if len(self.text) >= self.max_len:
                return None
            self.text = (self.text[:self.cursor] + ch
                         + self.text[self.cursor:])
            self.cursor += len(ch)
            self._validate()
        return None

    def draw(self, surface, theme, focused):
        # Label on the left, box on the right (or no label).
        box_rect = self.rect.copy()
        if self.label:
            font = pygame.font.Font(None, 28)
            lbl = font.render(self.label, True, theme["label"])
            surface.blit(lbl, (self.rect.x - lbl.get_width() - 14,
                               self.rect.y + (self.rect.h - lbl.get_height()) // 2))
        border = theme["poor"] if self.error else (
            theme["accent"] if focused else theme["muted"])
        pygame.draw.rect(surface, theme["card"], box_rect)
        pygame.draw.rect(surface, border, box_rect, 2)
        font = pygame.font.Font(None, 28)
        txt = font.render(self.text, True, theme["fg"])
        # A space-separated NTP list is the first value that can outrun the
        # box, so scroll it horizontally to keep the caret in view and clip to
        # the box instead of painting over the neighbouring row's label.
        inner_w = max(1, box_rect.w - 16)
        caret_w = font.size(self.text[:self.cursor])[0]
        scroll = max(0, caret_w - inner_w)
        prev_clip = surface.get_clip()
        surface.set_clip(box_rect.clip(prev_clip) if prev_clip else box_rect)
        surface.blit(txt, (box_rect.x + 8 - scroll,
                           box_rect.y + (box_rect.h - txt.get_height()) // 2))
        if focused:
            # Blinking caret driven by time; always drawn here for tests.
            cx = box_rect.x + 8 + caret_w - scroll
            cy = box_rect.y + 6
            pygame.draw.line(surface, theme["fg"],
                             (cx, cy), (cx, cy + box_rect.h - 12), 2)
        surface.set_clip(prev_clip)
        if self.error:
            ef = pygame.font.Font(None, 20)
            er = ef.render(self.error, True, theme["poor"])
            surface.blit(er, (box_rect.x, box_rect.y + box_rect.h + 4))


WIZARD_THEMES = ["kstate", "classic", "amber", "blue"]


def _inject_events_from_file(path):
    """Read a JSON list of pygame events and post them.

    Each entry: {"type": "KEYDOWN", "key": "K_a", "unicode": "a"}
    or {"type": "MOUSEBUTTONDOWN", "pos": [x, y], "button": 1}.
    """
    with open(path, "r") as f:
        seq = json.load(f)
    out = []
    for e in seq:
        if e["type"] == "KEYDOWN":
            key_name = e.get("key", "K_UNKNOWN")
            key = getattr(pygame, key_name, pygame.K_UNKNOWN)
            out.append(pygame.event.Event(
                pygame.KEYDOWN,
                {"key": key, "unicode": e.get("unicode", ""),
                 "mod": e.get("mod", 0)}))
        elif e["type"] == "MOUSEBUTTONDOWN":
            out.append(pygame.event.Event(
                pygame.MOUSEBUTTONDOWN,
                {"pos": tuple(e.get("pos", (0, 0))),
                 "button": e.get("button", 1)}))
    return out


def _wait_for_ntp_sync(deadline_s: float = 10.0) -> bool:
    """Block up to deadline_s for `timedatectl show -p NTPSynchronized`
    to report `yes`. Returns True on success, False on timeout (with a
    stderr warning). Avoids saving settings.json mtime with a wrong
    clock right after boot."""
    import subprocess, time
    end = time.time() + deadline_s
    while time.time() < end:
        try:
            r = subprocess.run(
                ["timedatectl", "show", "-p", "NTPSynchronized",
                 "--value"],
                capture_output=True, text=True, timeout=2)
            if r.stdout.strip() == "yes":
                return True
        except Exception:
            pass
        time.sleep(0.5)
    print("wizard: NTP not yet synced after %.0fs — saving anyway; "
          "mtime may be wrong" % deadline_s, file=sys.stderr)
    return False


def setup_screen(screen, fonts, theme, initial=None, allow_cancel=False,
                 wait_ntp=True):
    """Render the setup wizard. Block until Save, return a settings dict.

    Reads events from pygame.event.get() unless HAMCLOCK_DEBUG=1 and
    HAMCLOCK_INJECT_EVENTS is set, in which case events are read from
    the named JSON file and dispatched one per frame.

    `initial`      pre-fills the fields from an existing settings dict. This
                   is what makes the wizard re-openable from the dashboard
                   ('S'): before it existed, the wizard ran only when
                   settings.json was absent, so an operator could never change
                   their NTP server or timezone from the device again.
    `allow_cancel` ESC returns None ("leave everything as it was") instead of
                   exiting the process. First boot leaves this False — there
                   is nothing to fall back to and the kiosk wrapper should
                   restart us — but killing a running dashboard because
                   someone pressed S by accident would be absurd.
    `wait_ntp`     block briefly for a clock sync before saving. Worth 10 s at
                   first boot on a Pi with no RTC, pointless once the
                   dashboard has been up and running."""
    sw, sh = screen.get_size()
    init = initial if isinstance(initial, dict) else {}

    # Resolve fonts defensively: the kiosk passes {title, panel, small, ...}
    # but tests use {tiny, small, med, lg}. Fall back to any available font.
    def _font(*names):
        for n in names:
            f = fonts.get(n)
            if f is not None:
                return f
        return next(iter(fonts.values()))
    title_font = _font("title", "lg", "med")
    panel_font = _font("panel", "med", "small")
    small_font = _font("small", "tiny")
    if title_font.get_height() < 26:
        # The kiosk's font set is sized for the 720x450 dashboard, where
        # 'title' is 15 px — smaller than the 28 px face TextField draws its
        # own labels in, so the heading would come out dwarfed by "Callsign".
        # Built once here, outside the frame loop.
        try:
            title_font = pygame.font.Font(None, 34)
        except Exception:
            pass

    # Set key repeat once (skip on x11 where the WM already handles it).
    try:
        if pygame.display.get_driver() != "x11":
            pygame.key.set_repeat(400, 40)
    except pygame.error:
        pass
    pygame.mouse.set_visible(False)

    # Panel layout. Everything below is derived from the screen size: the
    # kiosk renders at 720x450 (Tier 2a), where the old hard-coded 700x500
    # panel with its Save button pinned at y=540 fell off the bottom of the
    # display entirely — and a fourth row makes that worse, not better.
    panel_w = min(700, max(240, sw - 20))
    panel_h = min(500, max(180, sh - 20))
    px = (sw - panel_w) // 2
    py = (sh - panel_h) // 2

    label_col = min(170, max(70, panel_w // 4))
    field_x = px + label_col
    field_w = max(80, panel_w - label_col - 16)

    title_h = title_font.get_height()
    hint_h = small_font.get_height()
    content_top = py + 10 + title_h + 10
    # Two short hint lines rather than one long one: at 720x450 a single line
    # carrying both the key bindings and the "blank means distro default" note
    # is wider than the display, and centring it would clip both ends.
    hint2_y = py + panel_h - 6 - hint_h
    hint1_y = hint2_y - hint_h - 2
    save_h = min(44, max(24, panel_h // 12))
    save_y = hint1_y - 8 - save_h
    # 4 rows: callsign, timezone, ntp, theme.
    row_pitch = max(26, (save_y - content_top) // 4)
    # Leave room under each box for its inline error, which TextField draws at
    # box bottom + 4 in an ~16 px face.
    field_h = max(18, min(44, row_pitch - 18))

    def _row(i):
        return pygame.Rect(field_x, content_top + i * row_pitch,
                           field_w, field_h)

    call_field = TextField(
        _row(0),
        initial=str(init.get("callsign") or ""), max_len=10,
        validator=lambda s: validate_callsign(s.upper()),
        label="Callsign")
    tz_field = TextField(
        _row(1),
        initial=str(init.get("timezone") or ""), max_len=64,
        validator=validate_timezone, label="Timezone")
    # Optional. 128 is well past the two or three servers an operator
    # realistically lists, and far short of the 512-char cap the root applier
    # enforces, so the field can never produce a value the shell calls
    # over-long.
    ntp_field = TextField(
        _row(2),
        initial=normalize_ntp(init.get("ntp") or ""), max_len=128,
        validator=validate_ntp, label="NTP server")
    theme_row = _row(3)
    try:
        theme_idx = WIZARD_THEMES.index(init.get("theme"))
    except ValueError:
        theme_idx = 0
    # The theme row is not a TextField but sits on the same grid, so it is
    # lettered in the same face TextField.draw uses for its labels — built
    # once here rather than per frame.
    try:
        form_font = pygame.font.Font(None, 28)
    except Exception:
        form_font = panel_font
    focus = 0  # 0=call, 1=tz, 2=ntp, 3=theme, 4=save
    fields = [call_field, tz_field, ntp_field]
    n_focus = len(fields) + 2
    save_focus = n_focus - 1
    theme_focus = len(fields)

    # Inject-event source (debug only).
    inject_path = None
    if os.environ.get("HAMCLOCK_DEBUG") == "1":
        inject_path = os.environ.get("HAMCLOCK_INJECT_EVENTS")
    injected_events = None
    inject_idx = 0
    if inject_path:
        injected_events = _inject_events_from_file(inject_path)

    clock = pygame.time.Clock()
    running = True
    result = None
    max_frames = 5000  # debug safety net so injected runs always terminate

    frame = 0
    while running and frame < max_frames:
        frame += 1
        if injected_events is not None:
            if inject_idx >= len(injected_events):
                events = [pygame.event.Event(pygame.QUIT, {})]
            else:
                events = [injected_events[inject_idx]]
                inject_idx += 1
        else:
            events = pygame.event.get()

        for ev in events:
            if ev.type == pygame.QUIT:
                running = False
                break
            if ev.type == pygame.KEYDOWN and ev.key == pygame.K_ESCAPE:
                if allow_cancel:
                    return None
                sys.exit(1)

            if focus < len(fields):
                res = fields[focus].handle_event(ev)
                if res == "next":
                    focus = (focus + 1) % n_focus
                elif res == "prev":
                    focus = (focus - 1) % n_focus
                elif res == "submit":
                    focus = save_focus
                elif res == "cancel":
                    if allow_cancel:
                        return None
                    sys.exit(1)
            elif focus == theme_focus:  # theme cycler
                if ev.type == pygame.KEYDOWN:
                    if ev.key in (pygame.K_LEFT,):
                        theme_idx = (theme_idx - 1) % len(WIZARD_THEMES)
                    elif ev.key in (pygame.K_RIGHT,):
                        theme_idx = (theme_idx + 1) % len(WIZARD_THEMES)
                    elif ev.key in (pygame.K_TAB, pygame.K_DOWN, pygame.K_RETURN):
                        focus = save_focus
                    elif ev.key == pygame.K_UP:
                        focus = theme_focus - 1
            elif focus == save_focus:  # Save button
                if ev.type == pygame.KEYDOWN:
                    if ev.key in (pygame.K_TAB, pygame.K_DOWN):
                        focus = 0
                    elif ev.key == pygame.K_UP:
                        focus = theme_focus
                    elif ev.key in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_SPACE):
                        # Re-validate every field.
                        oks = [f._validate() for f in fields]
                        if all(oks):
                            if wait_ntp:
                                _wait_for_ntp_sync(deadline_s=10.0)
                            result = {
                                "callsign": call_field.text.upper(),
                                "timezone": tz_field.text,
                                "theme": WIZARD_THEMES[theme_idx],
                                # Normalised here so the root applier never
                                # sees ragged whitespace — its own guard reads
                                # a whitespace-only string as non-empty but
                                # word-splits it to nothing.
                                "ntp": normalize_ntp(ntp_field.text),
                            }
                            running = False
                        else:
                            focus = oks.index(False)

        # Draw.
        screen.fill(theme["bg"])
        pygame.draw.rect(screen, theme["card"],
                         pygame.Rect(px, py, panel_w, panel_h))
        heading = "HAMCLOCK SETTINGS" if initial is not None else "HAMCLOCK SETUP"
        title = title_font.render(heading, True, theme["fg"])
        screen.blit(title, (sw // 2 - title.get_width() // 2, py + 10))

        for i, fld in enumerate(fields):
            fld.draw(screen, theme, focused=(focus == i))

        # Theme cycler row, on the same grid as the fields above it.
        lbl = form_font.render("Theme", True, theme["label"])
        screen.blit(lbl, (field_x - lbl.get_width() - 14,
                          theme_row.y + (field_h - lbl.get_height()) // 2))
        cur = WIZARD_THEMES[theme_idx]
        arrows = "< %s >" % cur if focus == theme_focus else "  %s  " % cur
        col = theme["accent"] if focus == theme_focus else theme["fg"]
        arr = form_font.render(arrows, True, col)
        screen.blit(arr, (field_x + 8,
                          theme_row.y + (field_h - arr.get_height()) // 2))

        # Save button.
        save_w = min(200, max(90, panel_w // 4))
        save_rect = pygame.Rect(sw // 2 - save_w // 2, save_y, save_w, save_h)
        save_col = theme["accent"] if focus == save_focus else theme["muted"]
        pygame.draw.rect(screen, theme["card"], save_rect)
        pygame.draw.rect(screen, save_col, save_rect, 3)
        sv = form_font.render("Save", True, theme["fg"])
        screen.blit(sv, (save_rect.centerx - sv.get_width() // 2,
                         save_rect.centery - sv.get_height() // 2))

        for _hy, _ht in (
                (hint1_y, "NTP server is optional - leave it blank to use "
                          "the distro defaults"),
                (hint2_y, "Tab to move, Enter to save"
                          + (", Esc to leave it as it was"
                             if allow_cancel else ""))):
            _hs = small_font.render(_fit_text(small_font, _ht, panel_w - 16),
                                    True, theme["muted"])
            screen.blit(_hs, (sw // 2 - _hs.get_width() // 2, _hy))

        pygame.display.flip()
        if injected_events is None:
            clock.tick(30)
        else:
            clock.tick(0)  # no throttle in tests

    if result is None:
        if allow_cancel:
            # Re-opened from a running dashboard: QUIT or the frame cap means
            # "the operator walked away", and the settings they already have
            # are a better answer than half-typed ones.
            return None
        # QUIT/timeout at first boot: return current values with fallbacks.
        result = {
            "callsign": call_field.text.upper(),
            "timezone": tz_field.text if validate_timezone(tz_field.text)[0] else "UTC",
            "theme": WIZARD_THEMES[theme_idx],
            "ntp": (normalize_ntp(ntp_field.text)
                    if validate_ntp(ntp_field.text)[0] else ""),
        }
    return result


# ---- THEMES (Phase 3) ----
# Palettes are extracted from the browser dashboard at index.html L387-392
# (the `var themes={...}` literal). kstate values match the existing pygame
# constants the kiosk has been shipping. Every draw function takes a
# `theme: dict` and indexes by the keys below.
#
# Required keys per palette:
#   bg, card, border, fg, bright, muted, label, accent, callsign,
#   good, fair, poor, na, band_palette (list of 10), sdo_accent.

THEMES = {
    'kstate': {
        'bg':       (42, 20, 80),
        'card':     (58, 29, 101),
        'border':   (81, 40, 136),
        'fg':       (232, 221, 245),
        'bright':   (255, 255, 255),
        'muted':    (146, 126, 180),
        'label':    (184, 160, 216),
        'accent':   (244, 197, 92),
        'callsign': (244, 114, 182),
        'good':     (34, 197, 94),
        'fair':     (234, 179, 8),
        'poor':     (239, 68, 68),
        'na':       (74, 85, 104),
        'band_palette': [
            (255, 107, 107), (240, 101, 149), (204, 93, 232),
            (132, 94, 247),  (92, 124, 250),  (51, 154, 240),
            (34, 184, 207),  (32, 201, 151),  (81, 207, 102),
            (148, 216, 45),
        ],
        'sdo_accent': (244, 197, 92),
    },
    'classic': {
        'bg':       (10, 14, 20),
        'card':     (17, 24, 32),
        'border':   (26, 37, 48),
        'fg':       (200, 208, 216),
        'bright':   (232, 240, 240),
        'muted':    (96, 112, 128),
        'label':    (136, 153, 170),
        'accent':   (6, 182, 212),
        'callsign': (244, 114, 182),
        'good':     (34, 197, 94),
        'fair':     (234, 179, 8),
        'poor':     (239, 68, 68),
        'na':       (74, 85, 104),
        'band_palette': [
            (255, 107, 107), (240, 101, 149), (204, 93, 232),
            (132, 94, 247),  (92, 124, 250),  (51, 154, 240),
            (34, 184, 207),  (32, 201, 151),  (81, 207, 102),
            (148, 216, 45),
        ],
        'sdo_accent': (6, 182, 212),
    },
    'amber': {
        'bg':       (26, 16, 0),
        'card':     (31, 24, 0),
        'border':   (51, 40, 0),
        'fg':       (220, 180, 130),
        'bright':   (255, 220, 160),
        'muted':    (138, 104, 64),
        'label':    (184, 128, 96),
        'accent':   (245, 158, 11),
        'callsign': (59, 130, 246),
        'good':     (245, 158, 11),
        'fair':     (251, 191, 36),
        'poor':     (239, 68, 68),
        'na':       (90, 70, 40),
        'band_palette': [
            (255, 99, 71),  (255, 140, 70),  (255, 170, 70),
            (255, 200, 80), (245, 220, 90),  (245, 158, 11),
            (220, 140, 50), (200, 120, 40),  (180, 100, 30),
            (160, 90, 20),
        ],
        'sdo_accent': (245, 158, 11),
    },
    'blue': {
        'bg':       (10, 15, 30),
        'card':     (15, 22, 40),
        'border':   (26, 37, 64),
        'fg':       (200, 215, 235),
        'bright':   (232, 240, 248),
        'muted':    (80, 104, 136),
        'label':    (112, 144, 176),
        'accent':   (59, 130, 246),
        'callsign': (245, 158, 11),
        'good':     (96, 165, 250),
        'fair':     (234, 179, 8),
        'poor':     (239, 68, 68),
        'na':       (60, 80, 110),
        'band_palette': [
            (255, 107, 107), (240, 101, 149), (204, 93, 232),
            (132, 94, 247),  (92, 124, 250),  (51, 154, 240),
            (34, 184, 207),  (32, 201, 151),  (81, 207, 102),
            (148, 216, 45),
        ],
        'sdo_accent': (59, 130, 246),
    },
}

HF_BANDS = ['160m', '80m', '60m', '40m', '30m', '20m', '17m', '15m', '12m', '10m']

# Tier 2b: per-panel redraw cadence (seconds). The render loop still ticks at
# 10 FPS so click latency stays bounded (<= ~200 ms p99), but each draw_<x>
# function only runs when its panel's cadence has elapsed since the last
# redraw. Clock-driven panels (header, status) tick every second; data panels
# poll for a refresh every 60 s — the underlying data layer refreshes every
# 5 min (solar/bands) or 2 min (DX), so 60 s here is "check whether the data
# changed", not "force a redraw on stale data". Tab clicks trigger a full
# flip on the next frame via dirty_state['full_flip_pending'], which bypasses
# this table.
_CADENCE_S = {
    'header': 1.0,
    'status': 1.0,
    'solar': 60.0,
    'bands': 60.0,
    'geomag': 60.0,
    'xray': 60.0,
    'open_bands': 60.0,
    'muf_text': 60.0,
    'sdo': 60.0,
    'dx_spots': 60.0,
    'band_activity': 60.0,
    'propagation': 60.0,
}

# Tier 2.5: cadence for the two image panels while they have NO decoded image
# to show. Their body is then a status line ("fetching...", "feed down /
# retry 15s"), and a countdown that only moves once a minute reads as a hang —
# which is the exact confusion this tier exists to remove.
# Deliberately 15 s and not 5 s: "no image" is a *persistent* state during an
# outage, not a transient, so a 5 s cadence would be a 12x idle-CPU and
# glyph/redraw amplifier on a single-core ARMv6 box for precisely the hours
# when the box is least able to spare it. 15 s also lines up with the fastest
# rung of hamclock_data.IMAGE_RETRY_BACKOFF once the streak is a few deep.
# Never faster than its _CADENCE_S entry, and only for keys that have one.
_CADENCE_S_NO_IMAGE = {
    'sdo': 15.0,
    'propagation': 15.0,
}

# 1.0.12: cadence for an image panel that drew while a NEWER picture for it was
# still being prepared on the image-prep thread (_ImageStore.in_flight). On its
# normal cadence the panel would go on showing the old picture, or the
# placeholder, for its whole minute. Same grid and shift as the no-image
# retries (x.75 s, a phase no other panel's slot uses). That grid is the
# panel's phase + 0.5 s + 15 k, so the first retry falls half a second after
# the 60 s draw that found the picture in flight. On the Pi the worker has
# often finished by then (in the delta review's model, about half the MUF and
# propagation cases and every SDO one, whose small JPEG is queued first); when
# it has not, that retry redraws the same pixels (about two a day, ~0.1 s
# each) and the next slot, 15 s on, brings the picture. Skipping the
# half-second slot would trade those for pictures 15 s later just as often.
# The MUF panel is here and NOT in _CADENCE_S_NO_IMAGE on purpose: with no
# map at all (the feed is down) that 796-row panel keeps its minute; only a
# map already on its way brings it back early.
_CADENCE_S_PREPARING = {
    'sdo': 15.0,
    'propagation': 15.0,
    'muf_text': 15.0,
}

def _build_panel_phase():
    """One-time offset per panel so panels sharing a cadence do not all come
    due on the same frame.

    Every 60 s panel was initialised to the same due time and then rescheduled
    to now+60, so all ten redrew together, forever. Their measured cost on a
    Pi 1B sums to ~203 ms and the reported p90 was 176 ms — i.e. the p90 frame
    WAS the pile-up. It was survivable at 800x600 and became a visible stutter
    once the client started rendering at the panel's native 1440x900.

    Spreading them across the cadence window means at most one lands per frame,
    so the worst frame costs one panel (~58 ms) instead of ten.
    """
    by_cadence = {}
    for name, c in _CADENCE_S.items():
        by_cadence.setdefault(c, []).append(name)
    phase = {}
    for c, names in by_cadence.items():
        names = sorted(names)
        for i, name in enumerate(names):
            phase[name] = (float(c) * i) / max(1, len(names))
            if c > 1.0:
                phase[name] += _SLOW_PHASE_OFFSET_S
    return phase


# Where within each second the slow panels are drawn: clear of the header
# (every whole second) and the status bar (every half second).
#
# Stagger alone was not enough, because of how SDL presents. Under KMSDRM it
# has no framebuffer of its own, so pygame.display.update(rects) goes through
# SDL_UpdateWindowTexture, which uploads ONE full-width band from the top of
# the highest dirty rect to the bottom of the lowest (SDL_GetSpanEnclosingRect,
# SDL 2.32.4). Every 60 s panel was phased on a whole second, i.e. drawn in
# the same frame as the header at rows 0-60, so a panel near the bottom
# uploaded nearly the whole 1440x900 screen to change a tenth of it. The Pi's
# own p90 (header-only frames) puts that at ~0.2 ms a row, which predicts the
# 120-230 ms frames behind its p99 of 184 ms. A quarter second apart, each
# frame uploads only the band its own panels occupy.
_SLOW_PHASE_OFFSET_S = 0.25

# How late a slow panel may be and still be held back a frame because the
# header or status bar is drawing (see _panel_due in the render loop). Below
# half a second it is an ordinary collision worth one frame's wait; beyond it
# the loop is running slow, and waiting would only starve the panel.
_DEFER_MAX_LATE_S = 0.5

# An image panel retrying every 15 s while it has no image sits half a second
# later again, at x.75: clear of the header (x.0), the slow panels (x.25) and
# the status bar (x.5). On x.25 its 15 s grid hit two other panels' 60 s
# slots once a minute — sdo on dx_spots', propagation on bands'.
_NO_IMAGE_SHIFT_S = 0.5

_PANEL_PHASE = _build_panel_phase()


def _next_due(name, now_ts, epoch, cadence=None, shift=0.0):
    """Next due time for `name`, on that panel's own fixed grid.

    The first attempt at this applied the phase ONCE and then advanced by the
    cadence, which looked equivalent and was not: a full flip redraws every
    panel and reschedules them all to now+cadence, so the offsets were thrown
    away and the panels re-synchronised. The propagation tab cycles every five
    minutes and forces exactly such a flip, so in the field the pile-up came
    straight back — measured p90 187 ms, no better than before the stagger.

    Anchoring each panel to `epoch + phase + k * cadence` cannot be undone that
    way: whatever happens, the next due time lands back on that panel's own
    grid, so the spread is a property of the schedule rather than of the
    history that led to it.

    `cadence` overrides the panel's own (the image panels redraw every 15 s
    while they have no image). The phase is taken modulo it, so the faster
    grid keeps the panel's position within the second — plus `shift`, which
    the image panels use to move their 15 s retries to x.75 s: on x.25 a
    15 s grid lands on two other panels' 60 s slots once a minute.
    """
    c = _CADENCE_S[name] if cadence is None else float(cadence)
    ph = (_PANEL_PHASE.get(name, 0.0) + shift) % c
    k = math.floor((now_ts - epoch - ph) / c) + 1
    return epoch + ph + k * c


def _next_tab_at(now_ts, epoch, min_wait):
    """When the propagation panel next advances its tab: the first slot on
    that panel's own grid at least `min_wait` seconds away.

    The tab cycle kept its own timer, restarted from whatever moment the last
    advance happened to run, so it wandered onto whole seconds — the header's
    frames — and took the propagation panel, which reaches row 858, with it.
    On the grid, the advance lands in the frame the panel was due anyway."""
    return _next_due('propagation', now_ts + max(0.0, min_wait) - 1e-6, epoch)


SCREEN_W = 720    # Tier 2a: native render at 720x450; BCM2835 HVS upscales to 1440x900 in firmware
SCREEN_H = 450

# Propagation panel tabs (module-level so the wiring is testable and lives in
# one place). Each tab maps to one of hamclock_data's _IMAGE_ENDPOINTS keys;
# the render loop resolves the active tab through PROP_TAB_IMAGE_KEY and blits
# data.images[key]. 'muf' surfaces the KC2G MUF map the server already fetches
# and rasterizes to PNG for /api/muf-map — decoded lazily only when selected,
# so idle RAM/FPS on the Pi 1B are unchanged.
#: The MUF map is NOT here: it now occupies the centre panel full time, so a
#: tab showing the same map would spend a quarter of the cycle duplicating what
#: is already on screen. PROP_TAB_IMAGE_KEY keeps its 'muf' entry so anything
#: that still resolves that name (older settings, tests) maps correctly.
PROP_TABS = ['drap', 'aurora', 'enlil']

#: How long each propagation tab stays up before the panel advances itself.
#: This is a wall display: nobody is standing at it clicking through tabs, so a
#: tab that is never selected is a map the operator never sees. Cycling makes
#: all three reachable without input, a minute apiece, so every one comes round
#: within the time an operator spends looking.
#: Set to 0 to disable and leave the panel wherever it was last put.
#:
#: Keep it a multiple of 60. The advance happens on the propagation panel's own
#: 60 s grid slot (_next_tab_at), so anything else rounds to the nearest slot:
#: 75 behaves as 60, 90 as 120.
TAB_CYCLE_S = 60.0


def _next_cycle_tab(current, tabs, key_map, data, has_picture=None):
    """The tab to show next, skipping ones with no image to show.

    `has_picture(key)`, when given, also counts a tab whose bytes are gone but
    whose last good picture can still be shown (the render loop passes its
    _ImageStore's view: after an undecodable payload the data layer drops the
    bytes, and the panel keeps the previous picture labelled 'not readable').

    A feed that is down (or has not loaded yet) would otherwise hold the panel
    blank for a full interval, which on a five-minute cycle is a quarter of the
    rotation spent showing nothing. Skipping it costs nothing when everything
    is healthy and degrades gracefully when it is not.

    Falls back to plain next-in-order when NOTHING has an image — during the
    first seconds after boot that is the normal state, and refusing to advance
    would pin the panel to whatever tab happened to be first.
    """
    if not tabs:
        return current
    n = len(tabs)
    try:
        i = tabs.index(current)
    except ValueError:
        i = 0
    images = getattr(data, 'images', None)
    if isinstance(images, dict):
        for step in range(1, n + 1):
            cand = tabs[(i + step) % n]
            key = key_map.get(cand)
            if images.get(key):
                return cand
            if has_picture is not None:
                try:
                    if has_picture(key):
                        return cand
                except Exception:
                    pass
    return tabs[(i + 1) % n]
PROP_TAB_IMAGE_KEY = {
    'drap': 'real-drap',
    'aurora': 'drap',
    'enlil': 'enlil',
    'muf': 'muf-map',
}

# ---- Phase 1b: layout / counts / string / solar caches ----
# Item 5: panel rect grid is recomputed only when screen size changes; every
# per-frame pygame.Rect(...) panel allocation now reads from this dict.
_layout_cache: dict = {"size": None, "rects": None}


def _get_layout(screen_size):
    """Cache the dashboard layout rects; recompute only on resize."""
    if _layout_cache["size"] == screen_size:
        return _layout_cache["rects"]
    sw, sh = screen_size
    # Chrome heights scale with the framebuffer for the same reason the fonts
    # do: at 1440x900 the title face is 35 px, and a hardcoded 30 px header
    # bar meant the callsign painted straight out of its own rect and over the
    # panel below. Derived from the same factor so the two can never drift.
    _s = _font_scale(screen_size)
    header_h = int(round(30 * _s))
    status_h = int(round(20 * _s))
    content_top = header_h + 2
    content_bot = sh - status_h - 2
    content_h = content_bot - content_top
    left_w = int(sw * 288 / 1440)
    mid_w = int(sw * (936 - 288) / 1440)
    right_w = sw - left_w - mid_w
    panel_gap = 4
    # Tier 1.1: the left column's six panels share content_h minus 6x26 px of
    # panel chrome (title bar + padding, see _panel_inner_rect) and 5x4 px of
    # gap — at 720x450 that is 396 - 176 = 220 px of usable content for the
    # whole column. The old split gave BANDS 12 % (a 21 px inner rect) which
    # cannot hold its header row plus four band rows at ANY font size, and
    # gave GEOMAG/X-RAY 10 % (13 px) for a text row plus a bar. These weights
    # size each panel to what its draw function actually needs at the 8-11 px
    # fonts _make_fonts builds for the 720x450 framebuffer:
    #   solar  53 px = 5 rows x 10 px pitch + 11 px glyph (2 columns of 5)
    #   bands  53 px = header + 4 band rows, same pitch
    #   sdo    53 px of image (letterboxed square)
    #   geomag 17 px = 11 px value row + 6 px bar   (x-ray identical)
    #   open   27 px = 2 wrapped label rows
    # Everything stays fractional, so 1440x900 scales up unchanged in shape.
    heights = [
        int(content_h * 0.20),  # solar
        int(content_h * 0.20),  # bands
        int(content_h * 0.20),  # sdo
        int(content_h * 0.11),  # geomag
        int(content_h * 0.11),  # xray
    ]
    heights.append(content_h - sum(heights) - panel_gap * 5)
    titles = ['solar', 'bands', 'sdo', 'geomag', 'xray', 'open_bands']
    rects = {
        "header": pygame.Rect(0, 0, sw, header_h),
        "status": pygame.Rect(0, sh - status_h, sw, status_h),
    }
    cy = content_top
    for h, key in zip(heights, titles):
        rects[key] = pygame.Rect(2, cy, left_w - 4, h)
        cy += h + panel_gap
    mx = 2 + left_w
    rects["muf"] = pygame.Rect(mx, content_top, mid_w - 4, content_h)
    rx = mx + mid_w
    rh_dx = int(content_h * 0.28)
    rh_ba = int(content_h * 0.32)
    rh_prop = content_h - rh_dx - rh_ba - panel_gap * 2
    rects["dx_spots"] = pygame.Rect(rx, content_top, right_w - 4, rh_dx)
    rects["band_activity"] = pygame.Rect(
        rx, content_top + rh_dx + panel_gap, right_w - 4, rh_ba)
    rects["propagation"] = pygame.Rect(
        rx, content_top + rh_dx + rh_ba + panel_gap * 2,
        right_w - 4, rh_prop)
    _layout_cache["size"] = screen_size
    _layout_cache["rects"] = rects
    return rects


# Item 6: draw_band_activity pre-allocated counts (no per-frame dict alloc).
_band_counts: list = [0] * len(HF_BANDS)

# Item 7: cached OPEN / CLOSED label strings keyed by data.last_data_refresh
# and the forecast period they were built for.
_open_bands_cache: dict = {"ts": None, "period": None, "open": "", "closed": ""}


def _band_period(now=None):
    """'day' or 'night': which half of hamqsl's band forecast applies now.

    By the Pi's local clock, 06:00 to 17:59 being day. hamqsl publishes both
    columns for every band group, and they disagree exactly where it matters:
    on the live feed of 2026-10-21 the night column had 80m-40m open and
    12m-10m closed, the day column the reverse."""
    try:
        hour = time.localtime(now).tm_hour
    except Exception:
        return 'day'
    return 'day' if 6 <= hour < 18 else 'night'


def _open_bands_strings(bands, data_refresh_ts, period='day'):
    """Return the cached (open_label, closed_label) strings; refresh only
    on a new data.last_data_refresh tick or a change of period.

    It read the 'day' column at every hour, so after dark the panel showed
    daytime conditions — wrong at both ends of the spectrum at once."""
    period = period if period in ('day', 'night') else 'day'
    if (_open_bands_cache["ts"] == data_refresh_ts
            and _open_bands_cache.get("period") == period):
        return _open_bands_cache["open"], _open_bands_cache["closed"]
    opens, closes = [], []
    if isinstance(bands, dict):
        for key, entry in bands.items():
            if not isinstance(entry, dict):
                continue
            cond = entry.get(period, 'N/A')
            if cond in ('Good', 'Fair'):
                opens.append(key)
            elif cond == 'Poor':
                closes.append(key)
    o = 'OPEN: ' + (', '.join(opens) or '--')
    c = 'CLOSED: ' + (', '.join(closes) or '--')
    _open_bands_cache["ts"] = data_refresh_ts
    _open_bands_cache["period"] = period
    _open_bands_cache["open"] = o
    _open_bands_cache["closed"] = c
    return o, c


def _wrap_band_list(font, text, max_w):
    """'OPEN: 30m-20m, 17m-15m, 12m-10m' as lines no wider than max_w.

    Breaks only between bands, with continuation lines indented under the
    first band. A single band too wide for the line stays whole and is left
    to _blit_fit's marked truncation."""
    try:
        if max_w <= 0 or font.size(text)[0] <= max_w:
            return [text]
        head, sep, rest = text.partition(': ')
        if not sep or not rest:
            return [text]
        items = rest.split(', ')
        pad = ' ' * (len(head) + len(sep))
        lines, cur, fresh = [], head + sep, True
        for i, item in enumerate(items):
            tok = item + (',' if i < len(items) - 1 else '')
            trial = cur + tok if fresh else cur + ' ' + tok
            if fresh or font.size(trial)[0] <= max_w:
                cur, fresh = trial, False
            else:
                lines.append(cur)
                cur, fresh = pad + tok, False
        lines.append(cur)
        return lines
    except Exception:
        return [text]


# Item 8: header / status / Kp string format cache keyed by
# (int(time.time()), data.last_data_refresh, data.last_image_refresh, dx_len).
_strfmt_cache: dict = {
    "key": None, "utc": "", "local": "", "kp": "",
}


def _formatted_strings(data):
    """Return cached strings for the header (utc, local) and Kp.
    Refreshes once per UTC second OR on a data/image refresh tick. (The
    status bar's text is built by _status_segments.)"""
    try:
        now_sec = int(time.time())
    except Exception:
        now_sec = 0
    dx_len = len(data.dxspots) if isinstance(data.dxspots, list) else 0
    key = (now_sec, data.last_data_refresh,
           data.last_image_refresh, dx_len,
           bool(data.solar), bool(data.bands))
    if _strfmt_cache["key"] == key:
        return _strfmt_cache
    try:
        utc = time.strftime('%H:%M:%S', time.gmtime())
        local = time.strftime('%H:%M:%S')
    except Exception:
        utc = local = '--:--:--'
    _strfmt_cache["utc"] = 'UTC ' + utc
    _strfmt_cache["local"] = 'LOC ' + local
    kp = _safe(data.solar or {}, 'kIndex') if data.solar is not None else '--'
    _strfmt_cache["kp"] = 'Kp {}'.format(kp)
    _strfmt_cache["key"] = key
    return _strfmt_cache


# Item 9: de-nested solar snapshot keyed by data.last_data_refresh.
_solar_snapshot: dict = {"ts": None, "view": {}}


def _solar_view(solar, data_refresh_ts):
    """Single de-nested view of solar dict; refreshed only on data refresh."""
    if _solar_snapshot["ts"] == data_refresh_ts and _solar_snapshot["view"]:
        return _solar_snapshot["view"]
    s = solar or {}
    _solar_snapshot["view"] = {
        'sfi':         _safe(s, 'sfi'),
        'kIndex':      _safe(s, 'kIndex'),
        'ssn':         _safe(s, 'ssn'),
        'aIndex':      _safe(s, 'aIndex'),
        'xray':        _safe(s, 'xray'),
        'solarWind':   _safe(s, 'solarWind'),
        # The server has only ever sent Bz as 'magneticField' (index.html
        # reads it there). This read 'bz', so the Pi's Bz row showed '--'
        # on every frame it has ever drawn. 'bz' is kept as a fallback.
        'bz':          _safe(s, 'magneticField', _safe(s, 'bz')),
        'geomagField': _safe(s, 'geomagField'),
        'signalNoise': _safe(s, 'signalNoise'),
        'fof2':        _safe(s, 'fof2'),
        # '--', not 0: the server now sends '' for a missing Kp (1.0.10), and
        # a default of 0 painted "Kp 0" in GEOMAG — a quiet-sky reading — beside
        # SOLAR's honest '--'. draw_geomag's float() maps it to an empty bar.
        'kIndex_raw':  _safe(s, 'kIndex'),
        # '--', not 'A0.0': a missing reading is not the quietest possible
        # flux. draw_xray shows anything that is not a GOES class as no data.
        'xray_raw':    _safe(s, 'xray'),
    }
    _solar_snapshot["ts"] = data_refresh_ts
    return _solar_snapshot["view"]


# ---- Glyph cache (Phase 1 perf fix #3) ----
# Keyed by (font_name_or_None, font_size, text, color); explicitly NOT id(font)
# because CPython reuses id() after GC. _make_fonts() clears this dict on
# every call so stale glyphs cannot survive a fonts rebuild.
_GLYPH_CACHE_CAP = 256
_glyph_cache = collections.OrderedDict()


def _font_key(font):
    """Best-effort hashable key for a pygame Font. SysFont stores the name,
    Font(None, sz) has no name; size is reliable via get_height."""
    try:
        name = getattr(font, 'name', None)
    except Exception:
        name = None
    try:
        size = font.get_height()
    except Exception:
        size = 0
    return (name, size)


# ---- Scaled-image cache (Phase 1 perf fix #1) ----
# Keyed by (image_key, fetched_at, (w, h)) -> scaled pygame.Surface.
# Cap 16: dashboard has 5 image slots × 1 active scale each = 5; 16 leaves
# margin for tab changes. Eviction is LRU (popitem(last=False) on overflow).
_SCALED_CACHE_CAP = 16
_scaled_cache = collections.OrderedDict()

# ---- Per-font AA flag (Tier-1a perf) ----
# pygame.font.Font is a C-extension type that rejects arbitrary attribute
# assignment, so we side-channel the AA flag through a module-level dict
# keyed by id(font_obj). _make_fonts populates it; _blit_text reads it.
# The dict is cleared in _make_fonts alongside _glyph_cache.
_font_aa = {}


#: The framebuffer the base font sizes below were measured against. Every
#: size is scaled by the ratio of the real surface to this, so the layout is
#: tuned for whatever mode we actually get rather than one we hoped for.
FONT_REF_W, FONT_REF_H = 720, 450

#: Keep the scale sane if a mode is wildly different from the reference — a
#: 4x font on a huge panel would look absurd, and shrinking below 1.0 makes an
#: already-small face illegible on a display being read across a room.
FONT_SCALE_MIN, FONT_SCALE_MAX = 1.0, 2.5


def _font_scale(size):
    """Scale factor for the fonts given the real surface size.

    Under KMS the framebuffer is a REAL DRM mode, not an arbitrary size: the
    legacy framebuffer_width/height knobs only worked with the old firmware
    scaler, which KMS removed. Asking for 720x450 therefore gets snapped to the
    nearest mode the connector actually offers — a Pi 1 on a 1440x900 panel
    lands on 800x600 — so hardcoding sizes for 720x450 means the layout is
    tuned for a mode that never appears. Derive from the surface instead.

    Uses min(w, h) ratio so text never outgrows the shorter axis, which is what
    actually runs out of room first on these panels.
    """
    try:
        w, h = size
        if w <= 0 or h <= 0:
            return 1.0
        s = min(w / float(FONT_REF_W), h / float(FONT_REF_H))
        return max(FONT_SCALE_MIN, min(FONT_SCALE_MAX, s))
    except Exception:
        return 1.0


def _make_fonts(screen_size=None):
    """Build the fonts dict. Falls back to default font if SysFont fails.

    Base sizes are measured against a 720x450 framebuffer and scaled to the
    surface actually in use (see _font_scale). Pass screen_size explicitly in
    tests; otherwise the live display surface is queried.
    """
    # Ensure font subsystem is up; callers (incl. recovery-overlay tests) may
    # only have initialized pygame.display, leaving pygame.font uninitialized.
    try:
        if not pygame.font.get_init():
            pygame.font.init()
    except Exception:
        pass
    if screen_size is None:
        try:
            _surf = pygame.display.get_surface()
            screen_size = _surf.get_size() if _surf is not None else None
        except Exception:
            screen_size = None
    _scale = _font_scale(screen_size or (FONT_REF_W, FONT_REF_H))

    # Bold, because of what 'monospace' actually is on the Pi. pygame resolves
    # it through an alias table that lists 'freemono' ahead of
    # 'dejavusansmono', and Debian's python3-pygame pulls in GNU FreeFont, so
    # the Pi draws every string in FreeMono: a thin Courier clone whose stems
    # are 0.7-1.2 px wide. A development desktop without that package draws
    # DejaVu instead, which is why nobody saw it — the Pi's own screenshot
    # matches a FreeMono render pixel for pixel and misses DejaVu by up to 212
    # levels. FreeMonoBold ships in the same package and matches FreeMono's
    # height, ascent, descent and per-glyph advance at every size from 6 to
    # 39 px, so it roughly doubles the ink without moving a layout boundary.
    # (A few strings measure one pixel wider at 9, 12, 17 and 22 px, and bold
    # overruns its line at 8 and 18 px where regular does not — see
    # _trim_to_line. At 1440x900 none of it moves anything; at 720x450 one
    # clipped spotter call keeps a character fewer.)
    #
    # HAMCLOCK_FONT pins an exact face file. The test suite points it at the
    # Pi's FreeMonoBold so a desktop measures what the wall display shows.
    _font_path = os.environ.get('HAMCLOCK_FONT') or None

    def mk(size):
        size = max(6, int(round(size * _scale)))
        try:
            if _font_path:
                try:
                    return pygame.font.Font(_font_path, size)
                except Exception:
                    pass    # a bad pin falls back to the face the Pi uses
            f = pygame.font.SysFont('monospace', size, bold=True)
            if f is None:
                raise RuntimeError('no monospace')
            return f
        except Exception:
            return pygame.font.Font(None, size + 4)
    _glyph_cache.clear()
    _volatile_glyphs.clear()
    _face_trim.clear()
    _font_aa.clear()
    # Sizes render at the 720x450 native framebuffer and are doubled by the
    # HVS on the way to a 1440x900 panel, so the effective on-screen size is
    # 2x each number below. Tier 2a had halved these (13/9/9/8/7/7) alongside
    # the resolution drop, which put body text at 9 px -> 18 px effective with
    # antialiasing off — legible, but visibly pixelated on a real monitor, and
    # this display is read by operators who should not have to squint.
    # Antialiasing, not size, is what fixes the pixelated look — so the sizes
    # move only where there is genuinely room.
    #
    # 'title' and 'panel' head up panels and the big MUF STATUS readouts, which
    # have space to spare, and go up.
    #
    # 'body' and 'label' stay at the Tier 2a sizes because SOLAR sets a hard
    # ceiling: ten label+value pairs inside a 132 px inner rect is ~66 px per
    # column, split between the two. Rendering that at 10 px clips live
    # readings — verified on screen, C1.0 became "C1…" and 456.9 became "45…".
    # A bigger font that eats the measurement is a bad trade; the operator can
    # read the large values in MUF STATUS, and _fit_text now marks anything
    # that does clip.
    fonts = {
        'title': mk(15),    # 30 px effective on the 1440x900 panel
        'panel': mk(11),    # 22 px effective
        'body':  mk(9),     # SOLAR-limited; do not raise without widening it
        'label': mk(8),     # SOLAR-limited
        'small': mk(8),
        'tiny':  mk(8),
    }
    # Antialias everything. The old policy (AA on 'title' only) cited a 5-10x
    # cost for the AA glyph path, but that predates the Tier-1a glyph cache:
    # measured here, AA is ~10-20% slower per render (2.1 -> 2.3 us at size 9)
    # and every unique string is rendered once and reused, so the steady-state
    # cost is a few clock digits per second. The real price is memory — an AA
    # glyph is a 32-bit SRCALPHA surface, 4x the 8-bit flat one — which at
    # _GLYPH_CACHE_CAP=256 tops out around 1.4 MB. That is affordable on 512 MB
    # and buys smooth edges on every panel instead of just the header.
    # Side-channel via id() because pygame.font.Font rejects attribute
    # assignment. NOTE: _blit_text must preserve per-pixel alpha for these —
    # see the convert() guard there, without which AA glyphs paint as solid
    # filled rectangles.
    for name, f in fonts.items():
        _font_aa[id(f)] = True
    return fonts


def _safe(d, key, default='--'):
    try:
        v = d.get(key)
        if v is None or v == '':
            return default
        return v
    except Exception:
        return default


# Rendered in this font stack and measured (ink = alpha > 128): the em dash is
# a bar 5x1 px at the 720x450 label size up to 18x3 at the 1440x900 title
# size, sitting inside the digits' height (rows 19-21 of a '5' spanning 6-27
# at that title size, where '_' lands on 32-34). The box drawn for a codepoint
# the font lacks is 4x7 up to 15x26. pygame's fallback face, used when
# SysFont('monospace') finds nothing, draws it as a bar too (8x1 to 23x2). So
# it is a dash at every size we use, not a .notdef box, and '--' is not needed.
FOF2_ABSENT = u'\u2014'


def _fmt_fof2(value):
    """A foF2 reading, or FOF2_ABSENT when there is no reading.

    hamqsl is serving `<fof2></fof2>` right now — an empty tag, meaning the
    ionosonde network gave it nothing — and a server older than 1.0.10 renders
    that empty tag as the string '0'. Passed straight through, the MUF headline read
    "FOF2 0 MHz", which an operator reads as a measurement rather than as a
    gap, and a critical one: 0 MHz would mean no F2 layer at all. Zero is not
    a foF2 value, so it is treated as the absence it actually is.

    BOTH '' and '0' count as absent, because the client has to be right
    against a server that has not been restarted yet as well as one that has.
    '--' is accepted too so the field shows one marker whichever way the
    reading went missing. So is anything that does not parse as a number: the
    same hamqsl document spells a missing reading in words (`<muf>NoRpt</muf>`,
    `<kindexnt>No Report</kindexnt>`), and with the unit after it the row would
    read "FOF2 NoRpt MHz". A number is returned exactly as given.

    "Parses as a number" means a finite one above zero. Python's float() also
    accepts 'NAN', 'inf' and 'Infinity' -- which is what PHP prints for a
    failed float, and hamqsl is PHP -- so a bare float() test let "FOF2 NAN
    MHz" through (rendered, 1440x900). A negative plasma frequency is no more
    a reading than zero is, and -1 is the usual missing-value sentinel."""
    if value is None:
        return FOF2_ABSENT
    text = str(value).strip()
    if text in ('', '--', FOF2_ABSENT):
        return FOF2_ABSENT
    try:
        mhz = float(text)
    except (TypeError, ValueError):
        return FOF2_ABSENT
    if not math.isfinite(mhz) or mhz <= 0.0:
        return FOF2_ABSENT
    return value


# Rows each face drops from the top of every string it renders, decided once
# per face by _face_top_trim. Cleared by _make_fonts (font ids are reused).
_face_trim = {}

# Glyphs that overrun the line box in these faces: descenders, brackets,
# rules. If none of them reaches the top row, the face's top row is padding.
_TRIM_PROBE = 'Agjpqy|_()[]{}/\\;'


def _face_top_trim(font):
    """How many rows to drop from the top of every string `font` renders.

    It must be the same number for every string of a face, or text shifts
    against its neighbours: cropping only the strings that overrun moved
    'Kp' a pixel above its value, and '15 spots' above the rest of the bar."""
    k = id(font)
    t = _face_trim.get(k)
    if t is None:
        t = 0
        try:
            gh = font.get_height()
            probe = font.render(_TRIM_PROBE, True, (255, 255, 255))
            extra = probe.get_height() - gh
            if extra > 0 and probe.get_flags() & pygame.SRCALPHA:
                ink = probe.get_bounding_rect(min_alpha=1)
                if ink.h > 0:
                    t = min(extra, ink.y)
        except Exception:
            t = 0
        _face_trim[k] = t
    return t


def _trim_to_line(surf, gh, top=0):
    """`surf` as exactly `gh` rows, starting `top` rows down.

    Font.render can return a surface one row taller than Font.get_height():
    measured between 6 and 36 px in FreeMono, FreeMonoBold and DejaVu alike,
    including FreeMonoBold's 18 px body face at 1440x900, which renders 19
    rows. Every layout calculation in this file sizes its rows from
    get_height(), so that extra row is painted one pixel outside the box it
    was measured for. `top` comes from _face_top_trim and is the same for
    every string of a face, so a string that does not overrun moves exactly
    as far as one that does."""
    h = surf.get_height()
    if gh <= 0 or (top <= 0 and h <= gh):
        return surf
    try:
        if top + gh <= h:
            return surf.subsurface(pygame.Rect(0, top, surf.get_width(), gh)).copy()
        out = pygame.Surface((surf.get_width(), gh), surf.get_flags(), surf)
        if surf.get_flags() & pygame.SRCALPHA:
            out.fill((0, 0, 0, 0))
        out.blit(surf, (0, -top))
        return out
    except Exception:
        return surf


# Glyph-cache counters for the diagnostics report. Integers bumped in place:
# no allocation on the hit path, which runs for every string on every redraw.
_glyph_stats = {'hit': 0, 'miss': 0, 'evict': 0, 'volatile': 0}

# Strings that change every second get their own tiny cache: big enough for
# the current second's clock and status strings to be redrawn for free (a
# full repaint, a notice clearing mid-second), too small to matter.
_VOLATILE_CAP = 8
_volatile_glyphs = collections.OrderedDict()


def _blit_text(screen, font, text, color, x, y, cache=True):
    """Blit `text`, rendering it at most once while it stays in the cache.

    cache=False is for strings that change every second: the UTC and local
    clock, and the status bar's ages. They used to share the main 256-entry
    LRU, pushing about 180 one-off entries into it a minute and evicting every
    panel's strings before that panel's next once-a-minute redraw. Each redraw
    then re-rendered all of its text from the font — likely most of what the
    report's panel_ms figures were measuring, though only the misses are
    measured, not what each costs on the Pi's ARMv6. They now live in
    _volatile_glyphs instead."""
    try:
        s = str(text)
        if not isinstance(color, tuple):
            color = tuple(color)
        if not cache:
            key = (_font_key(font), s, color)
            surf = _volatile_glyphs.get(key)
            if surf is None:
                _glyph_stats['volatile'] += 1
                surf = _trim_to_line(
                    font.render(s, _font_aa.get(id(font), True), color),
                    font.get_height(), _face_top_trim(font))
                _volatile_glyphs[key] = surf
                if len(_volatile_glyphs) > _VOLATILE_CAP:
                    _volatile_glyphs.popitem(last=False)
            screen.blit(surf, (x, y))
            return surf.get_width()
        key = (_font_key(font), s, color)
        surf = _glyph_cache.get(key)
        if surf is None:
            _glyph_stats['miss'] += 1
            # Tier-1a perf: per-font AA flag (set in _make_fonts) read via
            # the _font_aa side-channel dict (pygame Font rejects attr set).
            # AA only for 'title' at 22 px; smaller fonts render flat to
            # dodge the 5-10x AA cost on armv6. Default True for fonts not
            # registered (e.g. ad-hoc fonts in recovery overlay).
            aa = _font_aa.get(id(font), True)
            surf = _trim_to_line(font.render(s, aa, color), font.get_height(),
                                 _face_top_trim(font))
            # Tier-1a perf: convert glyph to the display's pixel format once
            # at cache-insert time so subsequent blits skip the per-pixel
            # format-conversion the blitter would otherwise pay.
            try:
                disp = pygame.display.get_surface()
                if disp is not None:
                    # An antialiased render (the 'title' font, see _make_fonts)
                    # comes back as a 32-bit SRCALPHA surface whose RGB is the
                    # text colour EVERYWHERE — the glyph shape lives entirely
                    # in the alpha channel. Surface.convert() drops that
                    # channel, so every AA'd string painted as a solid filled
                    # rectangle: the 'HAMCLOCK LITE' banner and all five MUF
                    # STATUS values were unreadable blocks on the real display
                    # as well as headless. Keep the alpha for those.
                    if surf.get_flags() & pygame.SRCALPHA:
                        surf = surf.convert_alpha(disp)
                    else:
                        surf = surf.convert(disp)
            except Exception:
                pass
            _glyph_cache[key] = surf
            if len(_glyph_cache) > _GLYPH_CACHE_CAP:
                _glyph_cache.popitem(last=False)
                _glyph_stats['evict'] += 1
        else:
            _glyph_stats['hit'] += 1
            _glyph_cache.move_to_end(key)
        screen.blit(surf, (x, y))
        return surf.get_width()
    except Exception:
        return 0


def _fit_text(font, text, max_w):
    """Return `text` truncated so it renders within `max_w` px.

    Tier 1.1: at the 720x450 native framebuffer the narrowest panel content
    rect is 128 px, so a long value ('Very Unsettled', a 10-char spotter)
    would otherwise paint straight over the panel border and into its
    neighbour. Fast path is a single Font.size() and the original string back
    (no allocation); the binary search only runs when the text overflows, and
    only on a panel's cadence tick, not per frame.

    Truncation is always MARKED. Cutting by character alone turns an SFI of
    148 into "14" and a solar wind of 456.9 into "45" - still perfectly
    plausible numbers, so the operator has no way to know they are reading a
    fragment. A trailing marker makes a clipped value obviously clipped. It
    costs one character of width, which is the correct trade against silently
    reporting wrong space weather.
    """
    try:
        if max_w <= 0:
            return ''
        if font.size(text)[0] <= max_w:
            return text
        for mark in ('…', '~'):     # ellipsis, then ASCII fallback
            mark_w = font.size(mark)[0]
            if mark_w <= max_w:
                break
        else:
            return ''
        budget = max_w - mark_w
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.size(text[:mid])[0] <= budget:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + mark
    except Exception:
        return text


def _blit_fit(screen, font, text, color, x, y, max_w, cache=True):
    """_blit_text with a hard width clamp. See _fit_text."""
    fitted = _fit_text(font, text, max_w)
    if cache:
        return _blit_text(screen, font, fitted, color, x, y)
    return _blit_text(screen, font, fitted, color, x, y, cache=False)


def _smoothscale_safe(surface, size):
    """smoothscale that cannot raise on a sub-24-bit source surface.

    pygame.transform.smoothscale accepts only 24- and 32-bit surfaces and
    raises ValueError("Only 24-bit or 32-bit surfaces can be smoothly
    scaled") on 8bpp AND 16bpp (verified, pygame 2.6.1). Both depths occur on
    the shipped Pi: 10-monitor.conf sets DefaultDepth 16, and /api/real-drap
    — the DEFAULT propagation tab — decodes as an 8bpp palettised PNG. Every
    image panel would then silently paint nothing via draw_image's bare
    `except Exception: pass`.

    Promote to 24-bit and retry; if even that fails, fall back to
    transform.scale, which is nearest-neighbour but depth-agnostic (a coarse
    image beats a blank panel). Deliberately NOT a convert() against a
    template built from pygame.display.get_surface().get_flags(): the display
    is created with pygame.FULLSCREEN, so get_flags() returns 2164260864
    (> INT32_MAX) and Surface((w, h), flags, ...) raises OverflowError.
    """
    try:
        if surface.get_bitsize() < 24:
            try:
                surface = surface.convert(24)
            except Exception:
                return pygame.transform.scale(surface, size)
        return pygame.transform.smoothscale(surface, size)
    except Exception:
        return pygame.transform.scale(surface, size)


def _decode_image(data_bytes):
    """Decode JPEG/PNG bytes into a Surface, or None on failure.

    The surface is in whatever format SDL_image produced (24-bit RGB for a
    JPEG, 8-bit palettised or 32-bit RGBA for a PNG) — deliberately NOT
    convert()ed to the display format: see _prepare_image for why the
    full-size picture must never be converted on the image-prep thread."""
    if not data_bytes:
        return None
    # Tier 1.5: never hand SVG to SDL_image. nanosvg happily "succeeds" on the
    # 365 KB KC2G MUF vector in 104-193 ms on x86 (3.1-5.2 s on ARMv6) and
    # yields a 1526x905 / 5,524,120-byte surface — ~11 MB peak once .convert()
    # copies it — on a 512 MB box, in pure greyscale because nanosvg ignores
    # the CSS that carries the contour colours. That is a multi-second
    # render-loop freeze every 900 s for a panel that is 236x102 px and would
    # be unreadable anyway. The server is meant to send PNG; if it ever falls
    # back to the raw vector we want a blank panel, not a stall.
    try:
        head = data_bytes[:256].lstrip()
        if head[:5] == b'<?xml' or head[:4] == b'<svg':
            return None
    except Exception:
        pass
    for hint in ('x.jpg', 'x.png'):
        try:
            return pygame.image.load_extended(io.BytesIO(data_bytes), hint)
        except Exception:
            continue
    try:
        return pygame.image.load(io.BytesIO(data_bytes))
    except Exception:
        return None


def _fit_contain(iw, ih, bw, bh):
    """The size draw_image paints an iw x ih image at inside a bw x bh rect:
    the largest of the image's own aspect that fits, never upscaled. None
    when the rect cannot show anything at all.

    One function for both sides of the hand-off: _prepare_image scales to
    exactly this on the prep thread, and draw_image, given that result,
    computes it again, gets the surface's own size back, and blits it as is.
    """
    if iw <= 0 or ih <= 0 or bw <= 0 or bh <= 0:
        return None
    scale = min(bw / iw, bh / ih)
    if scale >= 1.0:
        return (iw, ih)
    nw, nh = max(1, int(iw * scale)), max(1, int(ih * scale))
    if nw > bw or nh > bh:
        # Rounding at extreme aspect ratios can push the 1 px floor past
        # the rect; a panel too small to show anything shows nothing.
        return None
    return (nw, nh)


def _fit_width(iw, ih, bw):
    """The size draw_muf_text gives the MUF map: the panel's width, never
    past the raster's own (an upscaled PNG only blurs the contours), height
    in proportion. None when there is nothing to draw.

    1.0.11 then fitted the map into that rect a second time, through
    draw_image, and the second fit could round a pixel or two narrower: at
    1440x900 the 720x426 map was drawn 630 px wide, centred in a 632 px rect.
    The map is now prepared at exactly this size and fills its rect — the
    same picture, 0.3% wider."""
    if iw <= 0 or ih <= 0 or bw <= 0:
        return None
    w = min(bw, iw)
    return (w, max(1, int(ih * (w / float(iw)))))


def _prepare_image(data_bytes, policy, box, template=None):
    """Decode `data_bytes` and fit it to `box` exactly as its panel will
    draw it, in the display's pixel format: the render thread then only
    blits it. Returns the Surface, or None when the bytes do not decode.
    Never raises.

    `policy` is 'contain' (draw_image's fit, the SDO and propagation panels)
    or 'width' (draw_muf_text's, the MUF map). `template` is any surface
    already in the display format; see below.

    Runs on the image-prep thread, so the ORDER of the steps is the design.
    In pygame 2.6.1 the decode and the smoothscale release the GIL; convert()
    does not. Measured on one core (the Pi has one): the render thread kept
    to within 3 ms of its wake-ups through a 101 ms JPEG decode and a 112 ms
    smoothscale on a worker thread, and fell 69 ms behind through a 73 ms
    full-size convert(). So the full-size picture is never converted —
    except a palettised one (below) — and only the panel-sized result is,
    which on the Pi is the difference between ~10 ms and a few tens of ms
    of render thread held up.

    A palettised PNG (the D-layer map, the default propagation tab) cannot
    be smoothscaled at all, so it is converted first, to the display format
    itself: 8 to 32 bit is a palette lookup, measured 2.5x cheaper than the
    convert(24) _smoothscale_safe would otherwise do, and it leaves nothing
    to convert afterwards. It is the one full-size step that holds the GIL:
    0.22 ms for the 850x475 D-RAP map here (0.24 ms for the 640x682 GIF the
    aurora feed falls back to), so of the order of 15 ms on the Pi.

    Thread safety: nothing here touches the display. convert(template)
    reads only the template's own pixel format — a surface the render thread
    made once and never draws to — where a bare convert() would read the
    window surface's.
    """
    img = _decode_image(data_bytes)
    if img is None:
        return None
    try:
        iw, ih = img.get_size()
        if policy == 'width':
            size = _fit_width(iw, ih, box[0])
        else:
            size = _fit_contain(iw, ih, box[0], box[1])
        if img.get_bitsize() < 24:
            img = img.convert(template) if template is not None else img.convert()
        if size is not None and size != (iw, ih):
            img = _smoothscale_safe(img, size)
        if not _same_pixel_format(img, template):
            img = img.convert(template) if template is not None else img.convert()
        return img
    except Exception:
        return None


def _same_pixel_format(img, template):
    """True when `img` is already in `template`'s pixel format: same depth,
    same masks. The masks include the alpha mask, so an RGBA picture never
    matches the display's XRGB and is converted, which drops the alpha:
    every panel has always blitted opaque."""
    if template is None:
        return False
    try:
        return (img.get_bitsize() == template.get_bitsize()
                and img.get_masks() == template.get_masks())
    except Exception:
        return False


def draw_panel(screen, rect, title, fonts, theme):
    pygame.draw.rect(screen, theme['card'], rect)
    pygame.draw.rect(screen, theme['border'], rect, 1)
    bar = pygame.Rect(rect.x, rect.y, rect.w, 18)
    pygame.draw.rect(screen, theme['border'], bar)
    _blit_text(screen, fonts['panel'], title, theme['bright'],
               rect.x + 6, rect.y + 2)
    return _panel_inner_rect(rect)


def _panel_inner_rect(rect):
    """Compute the inner content rect for a panel without painting the chrome.

    Tier 2b uses this on frames where a panel's cadence has NOT elapsed,
    so we can still hand its inner rect to a no-op skip path while not
    re-blitting the title bar and border. Keep this formula in lockstep
    with draw_panel's return value above."""
    return pygame.Rect(rect.x + 6, rect.y + 22, rect.w - 12, rect.h - 26)


def draw_header(screen, rect, callsign, fonts, theme, data=None):
    """Item 8: pull pre-formatted UTC/LOC strings from _strfmt_cache when a
    HamClockData reference is available; the cache hits on every same-second
    frame, eliminating per-frame strftime + Font.render churn."""
    pygame.draw.rect(screen, theme['card'], rect)
    pygame.draw.rect(screen, theme['border'], rect, 1)
    # Tier 1.1: columns are fractions of rect.w so the header keeps its shape
    # at the 720x450 framebuffer instead of assuming the old 1440 px width.
    title_x = rect.x + 8
    call_x = rect.x + int(rect.w * 0.30)
    utc_x = rect.x + int(rect.w * 0.53)
    loc_x = rect.x + int(rect.w * 0.75)
    dot_x = rect.x + rect.w - 18
    # The time is what a clock is for, so it gets the large face. It was drawn
    # in 'body' — 10 px capitals at 1440x900, smaller than the app's own name —
    # at fixed offsets from the top that left the bottom half of the bar
    # empty. Everything is now centred vertically. 'UTC 17:29:32' in the title
    # face is 216 px against a 313 px column at 1440x900, and 108 px against
    # 155 px at 720x450.
    f = fonts['title']
    ty = rect.y + max(0, (rect.h - f.get_height()) // 2)
    _blit_fit(screen, f, 'HAMCLOCK LITE', theme['accent'],
              title_x, ty, call_x - title_x - 4)
    if callsign:
        _blit_fit(screen, f, str(callsign), theme['bright'],
                  call_x, ty, utc_x - call_x - 4)
    if data is not None:
        cached = _formatted_strings(data)
        utc_str = cached["utc"]
        local_str = cached["local"]
    else:
        try:
            utc_str = 'UTC ' + time.strftime('%H:%M:%S', time.gmtime())
            local_str = 'LOC ' + time.strftime('%H:%M:%S')
        except Exception:
            utc_str = local_str = '--:--:--'
    # cache=False: a new string every second, never drawn twice.
    _blit_fit(screen, f, utc_str, theme['fg'],
              utc_x, ty, loc_x - utc_x - 4, cache=False)
    _blit_fit(screen, f, local_str, theme['fg'],
              loc_x, ty, dot_x - 6 - loc_x, cache=False)
    dot_color = theme['good'] if (int(time.time()) % 2 == 0) else theme['fair']
    pygame.draw.circle(screen, dot_color, (dot_x, rect.centery),
                       max(5, rect.h // 12))


def draw_solar(screen, rect, solar, fonts, theme, data_refresh_ts=None):
    """Item 9: pull values from _solar_view snapshot when a refresh ts is
    known so the per-frame _safe(...) chain runs at most once per refresh."""
    v = _solar_view(solar, data_refresh_ts) if data_refresh_ts is not None else None
    if v is not None:
        rows = [
            ('SFI', v['sfi']), ('Kp', v['kIndex']), ('SSN', v['ssn']),
            ('A', v['aIndex']), ('Xray', v['xray']),
            ('Wind', v['solarWind']), ('Bz', v['bz']),
            ('Geo', v['geomagField']), ('S/N', v['signalNoise']),
            ('foF2', _fmt_fof2(v['fof2'])),
        ]
    else:
        rows = [
            ('SFI', _safe(solar, 'sfi')),
            ('Kp', _safe(solar, 'kIndex')),
            ('SSN', _safe(solar, 'ssn')),
            ('A', _safe(solar, 'aIndex')),
            ('Xray', _safe(solar, 'xray')),
            ('Wind', _safe(solar, 'solarWind')),
            ('Bz', _safe(solar, 'magneticField', _safe(solar, 'bz'))),
            ('Geo', _safe(solar, 'geomagField')),
            ('S/N', _safe(solar, 'signalNoise')),
            ('foF2', _fmt_fof2(_safe(solar, 'fof2'))),
        ]
    # Tier 1.1: ten label/value rows at the old fixed pitch 16 needed 160 px;
    # the SOLAR content rect at 720x450 is 128x53. Derive the pitch from the
    # font and wrap into as many columns as it takes to fit, so the panel
    # degrades by getting narrower cells rather than by painting over its
    # neighbours. Values are clamped to their cell width.
    lab_f, val_f = fonts['label'], fonts['body']
    lab_h, val_h = lab_f.get_height(), val_f.get_height()
    glyph_h = max(lab_h, val_h)
    n = len(rows)
    if n == 0 or rect.w <= 0 or rect.h < glyph_h:
        return
    ncols, per_col = 1, n
    for ncols in range(1, 5):
        per_col = -(-n // ncols)
        if (per_col - 1) * lab_h + glyph_h <= rect.h:
            break
    pitch = lab_h if per_col < 2 else max(
        lab_h, min(lab_h + 4, (rect.h - glyph_h) // (per_col - 1)))
    col_w = rect.w // ncols
    # Give the labels exactly the width they need and hand the rest to the
    # values. The old 'MMMMMM' constant reserved six monospace M's for every
    # label, which at a 66 px column left the value under half the cell —
    # enough to clip a live 456.9 down to a plausible-looking 45. The reading
    # is the payload here; the label is only context.
    lab_max = max((lab_f.size(l)[0] for l, _ in rows), default=0)
    val_x = min(col_w // 2, lab_max + 4)
    lab_w = val_x - 2
    val_w = col_w - val_x - 2
    for i, (label, value) in enumerate(rows):
        y = rect.y + (i % per_col) * pitch
        if y + glyph_h > rect.bottom:
            continue
        cx = rect.x + (i // per_col) * col_w
        _blit_fit(screen, lab_f, label, theme['label'], cx, y, lab_w)
        _blit_fit(screen, val_f, str(value), theme['bright'],
                  cx + val_x, y, val_w)


def draw_bands(screen, rect, bands, fonts, theme):
    groups = [
        ('80m-40m', ['80m-40m']),
        ('30m-20m', ['30m-20m']),
        ('17m-15m', ['17m-15m']),
        ('12m-10m', ['12m-10m']),
    ]
    cond = {
        'Good': theme['good'], 'Fair': theme['fair'],
        'Poor': theme['poor'], 'N/A': theme['na'],
    }
    # Tier 1.1: DAY at +100 and NIGHT at +160 were absolute pixels for the
    # 1440x900 dashboard; the BANDS content rect at 720x450 is 128 px wide, so
    # NIGHT was drawn 32 px past the panel's right border. Columns are now
    # fractions of rect.w and the row pitch comes from the font.
    lab_f, val_f = fonts['label'], fonts['body']
    lab_h, glyph_h = lab_f.get_height(), max(fonts['label'].get_height(),
                                             val_f.get_height())
    if rect.w <= 0 or rect.h < glyph_h:
        return
    n = len(groups) + 1                       # header row + one row per group
    pitch = max(lab_h, min(lab_h + 4, (rect.h - glyph_h) // max(1, n - 1)))
    name_x = rect.x
    day_x = rect.x + int(rect.w * 0.42)
    night_x = rect.x + int(rect.w * 0.71)
    name_w = day_x - name_x - 2
    day_w = night_x - day_x - 2
    night_w = rect.right - night_x
    _blit_fit(screen, lab_f, 'BAND', theme['label'], name_x, rect.y, name_w)
    _blit_fit(screen, lab_f, 'DAY', theme['label'], day_x, rect.y, day_w)
    _blit_fit(screen, lab_f, 'NIGHT', theme['label'], night_x, rect.y, night_w)
    y = rect.y + pitch
    for name, keys in groups:
        if y + glyph_h > rect.bottom:
            break
        entry = bands.get(keys[0], {}) if isinstance(bands, dict) else {}
        day = entry.get('day', 'N/A') if isinstance(entry, dict) else 'N/A'
        night = entry.get('night', 'N/A') if isinstance(entry, dict) else 'N/A'
        _blit_fit(screen, val_f, name, theme['fg'], name_x, y, name_w)
        _blit_fit(screen, val_f, str(day),
                  cond.get(day, theme['fg']), day_x, y, day_w)
        _blit_fit(screen, val_f, str(night),
                  cond.get(night, theme['fg']), night_x, y, night_w)
        y += pitch


def _draw_status_lines(screen, rect, text, font, color,
                       top=True, backdrop=None):
    """Paint up to two short status lines inside rect. Never raises.

    Tier 2.5. `text` may carry a single '\\n' to split a status into a head
    ("D-layer: feed down") and a detail ("retry 15s"); at the 128x53 SDO
    content rect a 7 px monospace font fits ~25 characters, so two short
    lines read where one long one is truncated to noise.

    Allocation stays bounded: the vocabulary is a handful of fixed strings
    plus one coarse ETA/age token, all absorbed by _blit_text's glyph cache,
    and this only runs on a cadenced redraw (>= 15 s apart), never per frame.
    Every write is clamped inside rect so tests/test_panel_containment.py
    stays green at 720x450.
    """
    try:
        if not text or rect.w <= 8 or rect.h <= 0:
            return
        gh = font.get_height()
        if gh <= 0 or rect.h < gh:
            return
        lines = text.split('\n') if '\n' in text else (text,)
        n = max(1, min(2, len(lines), rect.h // gh))
        if top:
            y = rect.y + min(6, rect.h - n * gh)
        else:
            # Bottom-anchored, over a painted image: lay a card-coloured bar
            # first or the text fights the pixels underneath it.
            y = max(rect.y, rect.bottom - n * gh - 1)
            if backdrop is not None:
                bar = pygame.Rect(rect.x, y, rect.w,
                                  min(rect.bottom - y, n * gh + 1))
                if bar.h > 0:
                    pygame.draw.rect(screen, backdrop, bar)
        for i in range(n):
            _blit_fit(screen, font, lines[i], color,
                      rect.x + 6, y, rect.w - 8)
            y += gh
    except Exception:
        pass


def draw_image(screen, rect, surface, fonts=None, theme=None,
               image_key=None, fetched_at=None, status=None):
    """Blit `surface` into `rect`, with an honest status line.

    Tier 2.5. `status` is appended LAST on purpose — tests/test_perf_alloc.py
    and tests/test_themes.py:277 call this with up to five positional
    arguments. It is the (possibly None) return of _image_status_text; None
    means "nothing worth saying" and the panel renders exactly as it did
    before this tier.

    Two placements, because both states are real on a Pi:
      * no decoded image -> the status IS the panel body, so an operator can
        tell "fetching, retry in ~15 s" from "feed is down" from "bytes
        arrived but will not decode" instead of staring at a permanent
        "image loading..." that means all three;
      * an image is painted but the status is non-empty -> label it over the
        bottom of the image. _ImageStore keeps serving the last good
        surface, so a stale or newly-undecodable payload would otherwise be
        invisible; serve-stale without an age label is worse than blank for
        someone making a band decision.
    """
    if surface is None:
        if fonts is not None and 'tiny' in fonts:
            label_color = theme['label'] if theme is not None else (184, 160, 216)
            # Tier 1.1: the SDO content rect is 128x53 at 720x450 — clamp the
            # placeholder to it instead of trusting a 1440-wide panel.
            _draw_status_lines(
                screen, rect,
                status if isinstance(status, str) and status
                else 'image loading...',
                fonts['tiny'], label_color, top=True)
        return
    try:
        iw, ih = surface.get_size()
        fit = _fit_contain(iw, ih, rect.w, rect.h)
        if fit is None:
            return
        nw, nh = fit
        if fit == (iw, ih):
            # Includes the render loop's own surfaces, which _prepare_image
            # has already fitted to this rect. (Centred on its real size:
            # this branch used to centre an image smaller than its rect as
            # if it had been scaled up to fill it.)
            scaled = surface
        elif image_key is not None and fetched_at is not None:
            key = (image_key, float(fetched_at), (nw, nh))
            scaled = _scaled_cache.get(key)
            if scaled is None:
                scaled = _smoothscale_safe(surface, (nw, nh))
                _scaled_cache[key] = scaled
                if len(_scaled_cache) > _SCALED_CACHE_CAP:
                    _scaled_cache.popitem(last=False)
            else:
                _scaled_cache.move_to_end(key)
        else:
            scaled = _smoothscale_safe(surface, (nw, nh))
        x = rect.x + (rect.w - nw) // 2
        y = rect.y + (rect.h - nh) // 2
        screen.blit(scaled, (x, y))
    except Exception:
        pass
    # Outside the try above: a scale/blit failure must not also silence the
    # label that explains what the operator is (or is not) looking at.
    if isinstance(status, str) and status and fonts is not None and 'tiny' in fonts:
        _draw_status_lines(
            screen, rect, status, fonts['tiny'],
            theme['accent'] if theme is not None else (244, 197, 92),
            top=False,
            backdrop=theme['card'] if theme is not None else (0, 0, 0))


def draw_bar(screen, rect, value, vmax, color, theme):
    pygame.draw.rect(screen, theme['bg'], rect)
    pygame.draw.rect(screen, theme['border'], rect, 1)
    try:
        frac = 0.0 if vmax <= 0 else max(0.0, min(1.0, float(value) / float(vmax)))
    except Exception:
        frac = 0.0
    inner = pygame.Rect(rect.x + 1, rect.y + 1,
                        int((rect.w - 2) * frac), rect.h - 2)
    if inner.w > 0:
        pygame.draw.rect(screen, color, inner)


def _draw_value_and_bar(screen, rect, text, value, vmax, color, fonts, theme):
    """Shared GEOMAGNETIC / X-RAY FLUX body: a value row plus a gauge bar.

    Tier 1.1: both panels used to blit the value at rect.y + 2 and the bar at
    a fixed rect.y + 20 with a fixed height of 10 — 30 px of content in a
    content rect that is 17 px tall at 720x450, so the bar was painted over
    the panel border and into the next panel. The bar now stacks below the
    value when there is room and sits beside it when there is not.
    """
    f = fonts['body']
    gh = f.get_height()
    if rect.w <= 0 or rect.h <= 0:
        return
    if rect.h >= gh + 4:
        _blit_fit(screen, f, text, theme['bright'], rect.x, rect.y, rect.w)
        bar_x, bar_w = rect.x, rect.w
        bar_y = rect.y + gh + 1
        bar_h = min(10, rect.bottom - bar_y)
    else:
        # No room to stack: value on the left, gauge filling what is left.
        if rect.h >= gh:
            _blit_fit(screen, f, text, theme['bright'], rect.x, rect.y,
                      max(0, int(rect.w * 0.45) - 4))
        bar_x = rect.x + int(rect.w * 0.45)
        bar_w = rect.right - bar_x
        bar_h = min(10, rect.h)
        bar_y = rect.y + (rect.h - bar_h) // 2
    if bar_w > 0 and bar_h >= 2:
        draw_bar(screen, pygame.Rect(bar_x, bar_y, bar_w, bar_h),
                 value, vmax, color, theme)


def draw_muf_text(screen, rect, solar, fonts, theme, surf=None,
                  image_key=None, fetched_at=None, status=None):
    """MUF map across the top of the panel, the numbers beneath it.

    Returns the Rect the map was drawn into, or None when no map was drawn,
    so the render loop can tell which part of the panel actually changed.

    `status` is _image_status_text for the map, drawn over its bottom edge.
    The SDO and PROPAGATION panels label an old picture; the MUF map lost
    that label when it moved here from a propagation tab, while the server
    can keep serving the last good map for up to 24 hours. With no map, the
    footer says what is wrong instead of '(map loading)' (_muf_map_problem):
    that note used to stand through an outage of any length.

    The map used to live in a tab of the propagation panel, where it got about
    7% of the screen while this panel spent 35% on five numbers — the one
    genuinely spatial display in the layout was the smallest thing on it. The
    map now takes the width of this panel and the stats keep the space below,
    which is roughly 1.6x the map area the tab could give it.

    The panel is portrait (356x541 at 800x600) and the map is landscape
    (~1.69:1), so the map is fitted to WIDTH and whatever it does not use is
    left to the stats rather than stretching it — a distorted contour map is
    worse than a smaller honest one.

    surf=None keeps the old text-only behaviour, which is what every caller
    that has no image (and the theme tests) still gets.
    """
    map_h = 0
    map_rect = None
    if surf is not None:
        try:
            iw, ih = surf.get_size()
            if iw > 0 and ih > 0:
                avail_w = rect.w
                # Never upscale past the raster's own width — blowing a PNG up
                # past its own resolution just makes the contours mushy. The
                # server now renders at 720 rather than 360 precisely so this
                # clamp stops being the thing that keeps the map small.
                draw_w = min(avail_w, iw)
                draw_h = max(1, int(ih * (draw_w / float(iw))))
                # Reserve what the five rows BENEATH actually need, rather than
                # a flat fraction of the panel. A fixed 55% cap gave the map no
                # more room as the panel grew, which on a 774 px-tall centre
                # panel meant leaving hundreds of pixels unused to protect five
                # rows that need a couple of hundred.
                _lab_h = fonts['panel'].get_height()
                _val_h = fonts['title'].get_height()
                _rows_need = 5 * (max(_lab_h, _val_h) + 6) + _lab_h
                if draw_h <= max(0, rect.h - _rows_need):
                    map_rect = pygame.Rect(rect.x + (rect.w - draw_w) // 2,
                                           rect.y, draw_w, draw_h)
                    draw_image(screen, map_rect, surf, fonts, theme,
                               image_key=image_key, fetched_at=fetched_at,
                               status=status)
                    map_h = draw_h + max(4, rect.h // 40)
        except Exception:
            map_h = 0
            map_rect = None
    if map_h:
        rect = pygame.Rect(rect.x, rect.y + map_h, rect.w, rect.h - map_h)

    fof2 = _fmt_fof2(_safe(solar, 'fof2'))
    rows = [
        # No unit on the dash: "— MHz" still reads as a reading, which
        # is the thing this row is here to stop.
        ('FOF2',   fof2 if fof2 == FOF2_ABSENT else '{} MHz'.format(fof2)),
        ('GEOMAG', _safe(solar, 'geomagField')),
        ('KP',     _safe(solar, 'kIndex')),
        ('SFI',    _safe(solar, 'sfi')),
        ('SSN',    _safe(solar, 'ssn')),
    ]
    # Tier 1.1: pitch 44 and the +20/+140 columns were absolute pixels. Keep
    # the same look where there is room (the MUF panel is the roomy one, 308
    # px wide at 720x450) but derive both from the rect so a smaller panel
    # compresses instead of overflowing.
    lab_f, val_f, foot_f = fonts['panel'], fonts['title'], fonts['small']
    val_h = val_f.get_height()
    glyph_h = max(lab_f.get_height(), val_h)
    if rect.w <= 0 or rect.h < glyph_h:
        return map_rect
    foot_h = foot_f.get_height() + 4 if rect.h >= glyph_h * 2 + 12 else 0
    n = len(rows)
    top = rect.y + min(20, max(0, (rect.h - foot_h - glyph_h) // 4))
    avail = rect.bottom - foot_h - top - glyph_h
    # The 44 px ceiling was an absolute from the 720x450 era. At native
    # resolution there is room for ~100 px per row, so a flat 44 bunched the
    # five readings against the map and left the bottom half of the panel
    # empty. Scale it with the glyph like every other piece of chrome, while
    # still refusing to scatter the rows across the whole panel.
    _max_pitch = max(44, glyph_h * 2)
    pitch = max(glyph_h + 1, min(_max_pitch, avail // max(1, n - 1)))
    lab_x = rect.x + int(rect.w * 0.06)
    val_x = rect.x + int(rect.w * 0.45)
    lab_w = val_x - lab_x - 2
    val_w = rect.right - val_x
    y = top
    for label, value in rows:
        if y + glyph_h > rect.bottom - foot_h:
            break
        _blit_fit(screen, lab_f, label, theme['label'], lab_x, y, lab_w)
        _blit_fit(screen, val_f, str(value), theme['bright'],
                  val_x, y + (glyph_h - val_h) // 2, val_w)
        y += pitch
    if foot_h:
        # This line has been wrong twice. It began as '(Map available in web
        # UI)' — sending operators to a browser this hardware cannot usefully
        # run — then became 'Map: PROPAGATION > MUF', which went stale the
        # moment the map moved into this panel and that tab was retired.
        # Directions to the map are pointless when the map is directly above,
        # so it now credits the source instead, which cannot go stale while
        # the source is still what fetch_muf() asks for.
        if surf is not None:
            foot = 'MUF(3000)km  ·  prop.kc2g.com'
        else:
            problem = _muf_map_problem(status)
            foot = ('MUF(3000)km  ·  map: %s' % problem if problem
                    else 'MUF(3000)km  ·  prop.kc2g.com  (map loading)')
        _blit_fit(screen, foot_f, foot, theme['label'],
                  lab_x, rect.bottom - foot_h, rect.right - lab_x)
    return map_rect


def _muf_map_problem(status):
    """What is wrong with the MUF map, on one line, for the footer of a MUF
    panel that has no map to draw `status` (_image_status_text for the map)
    over: 'no data yet', 'feed down', 'image data not readable'. None while
    nothing is wrong yet (still fetching), and for anything it does not
    recognise. Without the retry countdown: this panel redraws once a
    minute, and a countdown that stands still for a minute reads as a hang.
    Never raises."""
    try:
        head, _nl, detail = status.partition('\n')
        prefix = _IMAGE_LABEL.get('muf-map', 'MUF map') + ': '
        if not head.startswith(prefix):
            return None
        problem = head[len(prefix):]
        if detail and not detail.startswith('retry'):
            problem = '%s %s' % (problem, detail)
        if not problem or problem.startswith('fetching'):
            return None
        return problem
    except Exception:
        return None


def draw_dx_spots(screen, rect, dxspots, fonts, theme):
    if not isinstance(dxspots, list):
        dxspots = []
    # Tier-1a perf: read the band-palette LUT cached on the theme dict by
    # _run_render_loop; fall back to building it inline so callers that
    # short-circuit the loop (tests, recovery overlay) still work.
    band_lut = theme.get('_band_lut') or dict(zip(HF_BANDS, theme['band_palette']))
    # Tier 1.1: the +90/+140/+230/+340 columns assumed a 488 px panel; the DX
    # SPOTS content rect at 720x450 is 236 px wide, so SPOTTER and TIME landed
    # outside it entirely. Column starts are now fractions of rect.w (the same
    # proportions the 1440 layout had) and every cell is width-clamped.
    lab_f, val_f = fonts['label'], fonts['body']
    glyph_h = max(lab_f.get_height(), val_f.get_height())
    if rect.w <= 0 or rect.h < glyph_h:
        return
    # DX gets the widest column because it is the call an operator is looking
    # for, and DXpedition and portable calls run long ('PJ2/K8PGX'). TIME
    # needs only the four HHMM digits now that the date is dropped.
    fracs = (0.0, 0.21, 0.33, 0.62, 0.89)
    xs = [rect.x + int(rect.w * f) for f in fracs]
    ws = [xs[i + 1] - xs[i] - 4 for i in range(4)] + [rect.right - xs[4]]
    pitch = max(glyph_h, lab_f.get_height() + 4)
    for i, head in enumerate(('FREQ', 'BND', 'DX', 'SPOTTER', 'TIME')):
        _blit_fit(screen, lab_f, head, theme['label'], xs[i], rect.y, ws[i])
    y = rect.y + pitch
    # As many spots as the panel holds: the row check below stops at the first
    # one that does not fit. A fixed five came from the 720x450 layout and left
    # the bottom of the 1440x900 panel empty. 30 bounds the work if a feed ever
    # sends thousands.
    for spot in dxspots[:30]:
        if not isinstance(spot, dict):
            continue
        if y + glyph_h > rect.bottom:
            break
        freq = _safe(spot, 'frequency')
        band = _safe(spot, 'band')
        # The server sends the spotted station as 'dx'. This read 'dxCall',
        # which nothing has ever sent, so the most important column on the
        # panel showed '--' on every row from the first pygame commit until
        # 1.0.11. 'dxCall' stays as a fallback for any other producer.
        dx = _safe(spot, 'dx', _safe(spot, 'dxCall'))
        spotter = _safe(spot, 'spotter')
        # The feed's time field is 'HHMM YYYY-MM-DD'. In a column sized for a
        # time, the date only ever produced '1728 …'.
        tm = str(_safe(spot, 'time')).split(' ', 1)[0]
        _blit_fit(screen, val_f, str(freq), theme['accent'], xs[0], y, ws[0])
        _blit_fit(screen, val_f, str(band),
                  band_lut.get(str(band), theme['fg']), xs[1], y, ws[1])
        _blit_fit(screen, val_f, str(dx), theme['bright'], xs[2], y, ws[2])
        # No silent [:10] cut: _blit_fit marks anything it clips.
        _blit_fit(screen, val_f, str(spotter), theme['fg'], xs[3], y, ws[3])
        _blit_fit(screen, val_f, tm, theme['label'], xs[4], y, ws[4])
        y += pitch


def draw_band_activity(screen, rect, dxspots, fonts, theme):
    """Item 6: pre-allocated _band_counts list (reset in place) replaces the
    per-frame {b: 0 for b in HF_BANDS} dict comprehension."""
    for i in range(len(_band_counts)):
        _band_counts[i] = 0
    if isinstance(dxspots, list):
        for spot in dxspots[:200]:
            if isinstance(spot, dict):
                b = spot.get('band')
                if b in HF_BANDS:
                    _band_counts[HF_BANDS.index(b)] += 1
    vmax = max(_band_counts) if any(_band_counts) else 1
    # Tier-1a perf: same theme-cached LUT as draw_dx_spots.
    band_lut = theme.get('_band_lut') or dict(zip(HF_BANDS, theme['band_palette']))
    # Tier 1.1: `row_h = max(14, ...)` forced 10 x 14 = 140 px of rows into a
    # content rect that is 100 px tall at 720x450 — the floor was the bug, not
    # the divisor. Pitch is now the rect's share per band (capped so a tall
    # 1440 panel does not stretch the bars absurdly) and the label/count
    # gutters are fractions of rect.w rather than 40/36 absolute px.
    lab_f = fonts['label']
    glyph_h = lab_f.get_height()
    n = len(HF_BANDS)
    if rect.w <= 0 or rect.h < glyph_h:
        return
    row_h = max(1, min(rect.h // n, glyph_h + 10))
    label_w = min(rect.w, max(glyph_h * 2, int(rect.w * 0.17)))
    count_w = max(0, min(rect.w - label_w, max(glyph_h * 2,
                                               int(rect.w * 0.15))))
    bar_w = rect.w - label_w - count_w
    count_pad = 2 if count_w > 4 else 0
    count_x = rect.right - count_w + count_pad
    y = rect.y
    for i, band in enumerate(HF_BANDS):
        if y + glyph_h > rect.bottom:
            break
        c = _band_counts[i]
        _blit_fit(screen, lab_f, band, theme['label'], rect.x, y,
                  label_w - 2)
        bar_h = min(max(2, row_h - 3), rect.bottom - y - 1)
        if bar_w > 2 and bar_h >= 2:
            bar_rect = pygame.Rect(rect.x + label_w, y + 1, bar_w, bar_h)
            draw_bar(screen, bar_rect, c, vmax,
                     band_lut.get(band, theme['fg']), theme)
        _blit_fit(screen, lab_f, str(c), theme['bright'],
                  count_x, y, count_w - 2)
        y += row_h


def draw_tabs(screen, rect, tabs, active, fonts, theme):
    """Draw a tab bar filling `rect`. Returns {name: Rect}.

    The bar is as tall as the rect the caller hands over. It used to be
    `min(20, rect.h)` — a constant left over from the 720x450-only era — so
    once fonts began scaling with the framebuffer the bar stayed 20 px while
    the panel face grew to 26 px at 1440x900, and the `th >= fh` guard below
    then skipped the label entirely. Label pixels measured here, before and
    after (colour within 60 of the label/accent face):

        720x450   panel font 13  bar 20  ->  176  ->  176
        800x600   panel font 14  bar 20  ->  208  ->  208
        1440x900  panel font 26  bar 32  ->    0  ->  810

    Zero, at the one resolution the Pi actually runs: the Sep 20 screenshot
    off the hardware shows three empty boxes with no way to tell which map is
    up. The two smaller modes keep their pixel count because their bar was
    already the full 20 px; centring only moves their label down one row.
    """
    regions = {}
    if not tabs or rect.w <= 0 or rect.h <= 0:
        return regions
    tw = rect.w // len(tabs)
    if tw < 4:
        # Tier 1.1: `tw - 2` goes negative below two tabs' worth of width and
        # pygame normalises a negative-width Rect by moving its left edge, so
        # the chrome would be painted to the LEFT of the bar.
        return regions
    f = fonts['panel']
    fh = f.get_height()
    th = rect.h
    pad = min(8, max(1, tw // 6))
    ty = rect.y + max(0, (th - fh) // 2)
    for i, name in enumerate(tabs):
        tab_rect = pygame.Rect(rect.x + i * tw, rect.y, max(1, tw - 2), th)
        color = theme['border'] if name == active else theme['card']
        pygame.draw.rect(screen, color, tab_rect)
        pygame.draw.rect(screen, theme['border'], tab_rect, 1)
        text_color = theme['accent'] if name == active else theme['label']
        if th >= fh:
            _blit_fit(screen, f, name.upper(), text_color,
                      tab_rect.x + pad, ty, tab_rect.w - pad - 1)
        regions[name] = tab_rect
    return regions


def draw_geomag(screen, rect, solar, fonts, theme, data_refresh_ts=None):
    """Items 8 + 9: pull Kp value & label from caches when a refresh ts is
    known so neither the _safe call nor the format string runs each frame."""
    if data_refresh_ts is not None:
        v = _solar_view(solar, data_refresh_ts)
        kp = v['kIndex_raw']
    else:
        kp = _safe(solar, 'kIndex')
    try:
        kp_val = float(kp)
        if not math.isfinite(kp_val):
            # float() takes 'NAN'/'inf'. NaN fails every '<' below, so it drew
            # a FULL bar in 'poor' -- a storm verdict from a failed number.
            raise ValueError(kp)
        color = (theme['good'] if kp_val < 4
                 else theme['fair'] if kp_val < 6
                 else theme['poor'])
    except Exception:
        # No reading, so an empty bar. draw_bar paints no fill at 0, so this
        # colour is never on screen today (nor was 'good' before it); it is
        # the label colour so that a bar which one day gets a minimum sliver
        # still cannot turn no data into a verdict on the sky.
        kp_val = 0.0
        color = theme['label']
    _draw_value_and_bar(screen, rect, 'Kp {}'.format(kp), kp_val, 9.0,
                        color, fonts, theme)


def draw_xray(screen, rect, solar, fonts, theme, data_refresh_ts=None):
    """Item 9: read the X-Ray value from the cached _solar_view when a
    refresh ts is known."""
    if data_refresh_ts is not None:
        v = _solar_view(solar, data_refresh_ts)
        xray = v['xray_raw']
    else:
        xray = _safe(solar, 'xray')
    s = str(xray)
    try:
        # A GOES class is one of A/B/C/M/X and a finite magnitude. Anything
        # else — '--', the server's 'N/A', junk — is no reading, and gets an
        # empty bar in the label colour rather than a verdict of quiet.
        scale = {'A': 0, 'B': 1, 'C': 2, 'M': 3, 'X': 4}[s[0].upper()]
        mag = float(s[1:]) if len(s) > 1 else 0.0
        if not math.isfinite(mag):
            raise ValueError(s)
        value = scale + (mag / 10.0)
        color = (theme['good'] if value < 2
                 else theme['fair'] if value < 3
                 else theme['poor'])
    except Exception:
        value = 0.0
        color = theme['label']
    _draw_value_and_bar(screen, rect, s, value, 5.0, color, fonts, theme)


def draw_open_bands(screen, rect, bands, fonts, theme, data_refresh_ts=None,
                    period=None):
    """Item 7: build the OPEN / CLOSED labels once per data refresh; until
    the next refresh tick we just read the cached strings.

    `period` is 'day' or 'night'; None means _band_period() — by the clock."""
    if period not in ('day', 'night'):
        period = _band_period()
    o, c = _open_bands_strings(bands, data_refresh_ts, period)
    f = fonts['label']
    gh = f.get_height()
    if rect.w <= 0 or rect.h < gh:
        return
    # When conditions are best, the OPEN list is longest: three groups ran to
    # 310 px in a 272 px rect at 1440x900 and the third was cut to '12…'.
    # Wrap between bands while the lines fit the panel. (This used to step
    # down to fonts['small'], but 'small' and 'label' are the same size, so
    # that never helped.)
    pitch = gh + 4
    room = 1 + max(0, rect.h - gh) // pitch
    opens = [(t, theme['good']) for t in _wrap_band_list(f, o, rect.w)]
    closes = [(t, theme['poor']) for t in _wrap_band_list(f, c, rect.w)]
    # Fill the room in order of what an operator acts on. The OPEN list is
    # kept whole if it fits at all (the 720x450 panel is 27 px tall: two
    # lines); CLOSED is the complement of it, so it is the one to give up.
    if len(opens) + len(closes) <= room:
        lines = opens + closes
    elif len(opens) + 1 <= room:
        lines = opens + [(c, theme['poor'])]
    elif len(opens) <= room:
        lines = opens
    else:
        # Not even the OPEN list wraps into the room: one line each, and let
        # _blit_fit mark whatever it has to cut.
        lines = [(o, theme['good']), (c, theme['poor'])]
        pitch = min(gh + 6, rect.h - gh)
    y = rect.y
    for i, (text, colour) in enumerate(lines):
        if i and (pitch <= 0 or y + gh > rect.bottom):
            break
        _blit_fit(screen, f, text, colour, rect.x, y, rect.w)
        y += pitch


def draw_status_bar(screen, rect, data, fonts, theme,
                    notice=None, notice_color='accent', update_label=None):
    """The status bar: each feed's age (_status_segments), or a notice, plus
    the REPORT and UPDATE chips and the quit hint.

    Returns {'send_report': Rect} — and, when `update_label` is given,
    {'update': Rect} as well: the hit targets for the opt-in diagnostics
    report and for installing an available update, registered the same way
    draw_tabs registers the propagation tabs so the render loop's existing
    MOUSEBUTTONDOWN sweep picks them up. The dict is empty when the bar is too
    narrow to hold the chips; the 'T' and 'U' key bindings are what make the
    features reachable at all, because a Pi 1 kiosk is routinely run with no
    mouse attached.

    `update_label` is None whenever there is no update to offer, which is
    almost always — the chip appears only while the root updater's status file
    says state=available.

    `notice` replaces the left-hand status string while a report is in
    flight or has just finished. It displaces the least important text on the
    display for ten seconds, which is the correct trade for telling the
    operator whether their report actually went."""
    pygame.draw.rect(screen, theme['card'], rect)
    pygame.draw.rect(screen, theme['border'], rect, 1)
    f = fonts['small']
    regions = {}
    # Tier 1.1: the quit hint was pinned 110 px from the right edge, which is
    # a different fraction of a 720 px bar than of a 1440 px one; place it by
    # its measured width and give the status string the rest.
    hint = 'ESC/Q to quit'
    hint_x = max(rect.x, rect.right - 6 - f.size(hint)[0])
    # Centred: a fixed 4 px from the top was centred in the 720x450 bar and
    # sat 7 px high in the 40 px one at 1440x900.
    ty = rect.y + max(0, (rect.h - f.get_height()) // 2)

    btn_label = 'REPORT [T]'
    btn_w = f.size(btn_label)[0] + 10
    btn_x = hint_x - 8 - btn_w
    text_right = hint_x
    if btn_x >= rect.x + 48 and rect.h >= f.get_height() + 2:
        btn = pygame.Rect(btn_x, rect.y + 1, btn_w, rect.h - 2)
        pygame.draw.rect(screen, theme['border'], btn)
        pygame.draw.rect(screen, theme['accent'], btn, 1)
        _blit_fit(screen, f, btn_label, theme['accent'],
                  btn.x + 5, ty, btn.w - 10)
        regions['send_report'] = btn
        text_right = btn.x

    # The update chip sits immediately left of SEND REPORT and is drawn
    # filled, not outlined: it is the one control on this bar that is offering
    # to change the machine, and it is only ever present when there is
    # genuinely something to install.
    if update_label:
        uw = f.size(update_label)[0] + 10
        ux = text_right - 8 - uw
        if ux >= rect.x + 48 and rect.h >= f.get_height() + 2:
            ubtn = pygame.Rect(ux, rect.y + 1, uw, rect.h - 2)
            pygame.draw.rect(screen, theme['accent'], ubtn)
            pygame.draw.rect(screen, theme['bright'], ubtn, 1)
            _blit_fit(screen, f, update_label, theme['card'],
                      ubtn.x + 5, ty, ubtn.w - 10)
            regions['update'] = ubtn
            text_right = ubtn.x

    if notice:
        _blit_fit(screen, f, notice, theme.get(notice_color, theme['accent']),
                  rect.x + 6, ty, text_right - rect.x - 12)
    else:
        _blit_segments(screen, f, _status_segments(data, theme, time.time()),
                       rect.x + 6, ty, text_right - rect.x - 12)
    _blit_fit(screen, f, hint, theme['label'], hint_x, ty,
              rect.right - hint_x)
    return regions


# A feed counts as stale once it is this many seconds old, i.e. three missed
# server fetches (server.py polls hamqsl every 300 s and the DX cluster every
# 120 s). One miss is a transient; three is an outage the operator should see.
_FEED_STALE_S = {'solar': 900.0, 'bands': 900.0, 'dx': 360.0}

# How long the client may go without reaching its own server before the bar
# says so. The data layer polls every 60 s.
_SERVER_SILENT_S = 180.0


def _status_segments(data, theme, now):
    """The status bar's data-freshness line, as [(text, colour), ...].

    It used to read 'Data:42s Img:403s Solar:OK Bands:OK DX:15', where 42 s
    was the time since the client last POLLED its own server. The poll kept
    succeeding while an upstream feed was down, so an outage read as fresh
    data indefinitely, and 'Solar:OK' meant only that a dict was non-empty.
    The server has always published each feed's real age on /api/health;
    this shows those ages, advanced by the time since that poll, and colours
    a feed that has missed three fetches in a row.

    TOTAL: everything off the wire is type-checked, and anything this cannot
    read falls back to the old poll age, labelled as what it is."""
    label = theme['label']
    poor = theme.get('poor', label)
    segs = []

    def _stamp(name, fallback):
        v = getattr(data, name, fallback)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0.0

    try:
        polled = _stamp('last_data_refresh', 0)
        # A data layer from before 1.0.11 has neither stamp; its poll stamp
        # is the best it can offer.
        contact = _stamp('last_contact', polled) if hasattr(data, 'last_contact') else polled
        health_at = _stamp('health_at', polled) if hasattr(data, 'health_at') else polled
        if polled and not contact:
            # Polled, and never once answered. The client and server start
            # together at boot and the first poll can beat the server to its
            # port; the data layer then waits a minute to poll again. Give
            # it the same grace as "silent" before calling it a fault.
            if _mono() - _IMPORT_MONO < _SERVER_SILENT_S:
                segs.append(('waiting for server', label))
            else:
                segs.append(('server unreachable', poor))
        elif contact and now - contact >= _SERVER_SILENT_S:
            segs.append(('server silent %s' % _fmt_age(now - contact), poor))
        health = getattr(data, 'health', None)
        have = False
        if isinstance(health, dict):
            for name, key in (('Solar', 'solar_age'), ('Bands', 'bands_age'),
                              ('DX', 'dx_age')):
                age = health.get(key)
                if (not isinstance(age, (int, float)) or isinstance(age, bool)
                        or age != age):
                    continue
                have = True
                if age < 0:
                    # Never fetched. True for the first seconds of every boot,
                    # so not red: a feed that never arrives is already plain
                    # from its panel, which shows '--' for every value.
                    segs.append(('%s --' % name, label))
                    continue
                # The ages were true at health_at. If the server has gone
                # quiet since, they keep growing from there — which is what
                # turns them red during an outage of the Pi's own server.
                age = float(age) + (max(0.0, now - health_at) if health_at else 0.0)
                stale = age >= _FEED_STALE_S.get(name.lower(), 900.0)
                segs.append(('%s %s' % (name, _fmt_age(age)),
                             poor if stale else label))
        if not have and contact:
            segs.append(('polled %s ago' % _fmt_age(max(0.0, now - contact)), label))
        elif not have and not polled:
            segs.append(('no data yet', label))
        spots = getattr(data, 'dxspots', None)
        if isinstance(spots, list):
            segs.append(('%d spots' % len(spots), label))
    except Exception:
        segs = [('status unavailable', label)]
    return segs


def _blit_segments(screen, font, segs, x, y, max_w, gap=None):
    """Draw [(text, colour), ...] left to right within max_w. Never raises.

    Uncached: the ages change every second. A segment that does not fit is
    clipped with the usual marker and nothing after it is drawn."""
    try:
        gap = font.size('  ')[0] if gap is None else gap
        right = x + max(0, max_w)
        for text, colour in segs:
            room = right - x
            if room <= 0:
                break
            w = _blit_fit(screen, font, text, colour, x, y, room, cache=False)
            if w <= 0 or font.size(text)[0] > room:
                break
            x += w + gap
    except Exception:
        pass


# Tier 1.2: keys whose payload failed to decode, stamped with the _image_stamp
# that produced them. A decode is up to three SDL probes and pygame offers no
# cheap "is this decodable" test, so without this memo an undecodable payload
# (a 503 body, a truncated JPEG, an SVG the Tier 1.5 guard refuses) would be
# handed to the decoder again on every pass instead of once per payload.
# Bounded by the five _IMAGE_ENDPOINTS keys. Written by the render thread only
# (_ImageStore.collect); _image_status_text reads it.
_decode_failed_ts: dict = {}


def _image_stamp(data, key):
    """When the bytes in data.images[key] last CHANGED, as far as `data`
    can say.

    1.0.12: prefers image_changed_at, which the data layer moves only when a
    fetch brings different bytes. image_fetched_at moves on every successful
    fetch, and every image is re-polled every 900 s whether upstream has
    published anything or not: the Nov 2026 report caught two of five
    refetches byte-identical, each one decoded and scaled again for nothing.
    Falls back to image_fetched_at, then to the global refresh tick, for
    data objects that predate either.

    The getattr/isinstance guards are load-bearing: HamClockData grew
    image_fetched_at in Tier 1a but stand-ins that predate it (e.g.
    tests/test_themes.py's _StubData) do not have the attribute at all, and an
    AttributeError here is swallowed by the render loop's per-panel
    `except Exception: pass` — which is exactly how the installer-embedded
    client ended up with two permanently blank image panels.
    """
    _ca = getattr(data, 'image_changed_at', None)
    if isinstance(_ca, dict):
        _v = _ca.get(key)
        if _v is not None:
            return _v
    _fa = getattr(data, 'image_fetched_at', None)
    return (_fa.get(key, data.last_image_refresh)
            if isinstance(_fa, dict) else data.last_image_refresh)


def _fetch_failed(data, key):
    """True when key's latest attempt got no payload at all: an HTTP error,
    a timeout, nothing listening (hamclock_data's image_fetch_failed, 1.0.12).
    False when it got bytes back, and for a data object that cannot say.
    Never raises: _ImageStore.surface calls it outside any guard of its own."""
    try:
        _ff = getattr(data, 'image_fetch_failed', None)
        return isinstance(_ff, dict) and _ff.get(key) is True
    except Exception:
        return False


# 1.0.12: what the image-prep thread has done, for the report. Written by the
# render thread only (_ImageStore.collect), so it needs no lock. `ms` is the
# job's elapsed time on the worker, which includes every moment the render
# thread took the CPU from it: it says how long a new picture took to be
# ready, not how long anything waited for it.
_image_prep_stats = {'jobs': 0, 'failed': 0, 'last_ms': None, 'max_ms': None}
# The running loop's _ImagePrep, so the report can say whether a worker
# thread is in use and how much is queued.
_image_prep_live = [None]


def _note_image_prep(ms, failed):
    st = _image_prep_stats
    st['jobs'] += 1
    if failed:
        st['failed'] += 1
    if ms is not None:
        ms = round(ms, 1)
        st['last_ms'] = ms
        if st['max_ms'] is None or ms > st['max_ms']:
            st['max_ms'] = ms


def _image_prep_summary():
    """perf.image_prep for the report. Never raises."""
    try:
        prep = _image_prep_live[0]
        out = dict(_image_prep_stats)
        out['threaded'] = bool(prep is not None and prep.threaded)
        out['pending'] = prep.pending() if prep is not None else 0
        return out
    except Exception:
        return {}


def _lower_thread_priority(step=10):
    """Best effort: drop the CALLING thread's scheduling priority by `step`
    nice levels, so that on a single core the render thread wins the CPU
    whenever it wakes. Linux keeps a nice value per thread and accepts a
    thread id under PRIO_PROCESS; elsewhere that would renice the whole
    process, so it is left alone. Raising nice needs no privilege."""
    if not sys.platform.startswith('linux'):
        return False
    try:
        tid = threading.get_native_id()
        cur = os.getpriority(os.PRIO_PROCESS, tid)
        os.setpriority(os.PRIO_PROCESS, tid, min(19, cur + step))
        return True
    except Exception:
        return False


def _run_image_job(job, template):
    """One _ImagePrep job -> (key, stamp, policy, box, surface or None, ms)."""
    key, stamp, policy, box, raw = job
    t0 = _mono()
    try:
        surf = _prepare_image(raw, policy, box, template)
    except Exception:
        surf = None
    return (key, stamp, policy, box, surf, (_mono() - t0) * 1000.0)


class _ImagePrep(object):
    """Decodes images and fits them to their panels off the render thread.

    The Nov 2026 report: two frames of 425 and 448 ms, a minute apart, each
    drawing only the PROPAGATION panel. The first showing of a tab after its
    image refreshed decoded the JPEG, converted it and smoothscaled it right
    there in the render loop — 352 ms of panel time on a 700 MHz ARMv6, three
    times every fifteen minutes. One worker thread now does all of that (see
    _prepare_image for why it really runs alongside the render thread on one
    core), and the loop only ever blits a surface already the size its panel
    draws it at.

    Thread model. request() and collect() belong to the render thread; the
    worker touches nothing but its own job and the queues below, under _cv.
    A job is (key, stamp, policy, box, raw bytes); its result is the first
    four plus the surface (None when the bytes do not decode) and the job's
    elapsed ms. One pending job per key: a newer request for a key replaces
    one that has not started yet. A result whose request has since been
    superseded is still delivered; _ImageStore.collect drops it.

    threaded=False runs each job inside request(), on the caller's thread:
    what the test suite runs (deterministic, and no second thread inside a
    fake-clock harness), and the fallback if no thread can be started.
    """

    def __init__(self, threaded=True, template=None):
        self.threaded = bool(threaded)
        self.template = template
        self._cv = threading.Condition()
        self._pending = collections.OrderedDict()
        self._busy = False
        self._done = []
        self._thread = None
        self._stopped = False
        self.worker_tid = None

    def request(self, key, stamp, policy, box, raw):
        job = (key, stamp, policy, box, raw)
        if self.threaded and self._ensure_worker():
            with self._cv:
                self._pending.pop(key, None)
                self._pending[key] = job
                self._cv.notify()
            return
        self._done.append(_run_image_job(job, self.template))

    def collect(self):
        """Every result finished since the last call, oldest first."""
        if not self._done:          # the 10 FPS common case: no lock, no list
            return ()
        with self._cv:
            done, self._done = self._done, []
        return done

    def pending(self):
        with self._cv:
            return len(self._pending) + (1 if self._busy else 0)

    def stop(self, join_timeout=None):
        """Drop what is queued and end the worker. With `join_timeout`, wait
        that long for a job already running: pygame.quit() tears SDL down,
        and a decode in flight on the other thread must not be inside
        SDL_image when it does."""
        with self._cv:
            self._stopped = True
            self._pending.clear()
            self._cv.notify_all()
        t = self._thread
        if (join_timeout is not None and t is not None
                and t is not threading.current_thread()):
            try:
                t.join(join_timeout)
            except Exception:
                pass

    def _ensure_worker(self):
        if self._thread is not None:
            return True
        try:
            t = threading.Thread(target=self._work, name='hamclock-imgprep',
                                 daemon=True)
            t.start()
        except Exception as e:
            print('[images] no prep thread (%s); decoding inline' % e,
                  file=sys.stderr)
            self.threaded = False
            return False
        self._thread = t
        return True

    def _work(self):
        self.worker_tid = threading.get_native_id()
        _lower_thread_priority()
        while True:
            with self._cv:
                while not self._pending and not self._stopped:
                    self._cv.wait()
                if self._stopped:
                    return
                _key, job = self._pending.popitem(last=False)
                self._busy = True
            # _run_image_job already turns a failed prepare into a None
            # surface; this guards the thread itself. A dead worker would
            # leave every later request queued forever and the image panels
            # on their last pictures until the kiosk restarted.
            try:
                result = _run_image_job(job, self.template)
            except Exception:
                result = tuple(job[:4]) + (None, None)
            with self._cv:
                self._busy = False
                self._done.append(result)


class _ImageStore(object):
    """The render thread's side of _ImagePrep: which surface each image
    panel can blit right now, and the bookkeeping a decode failure needs.

    `ready[key]` = (stamp, policy, box, surface) is the newest picture
    prepared for `key`; it stays on screen while a newer one is prepared.
    `asked[key]` = (stamp, policy, box) is the newest request, so a payload
    is never queued twice and a superseded result is recognised.
    """

    def __init__(self, prep):
        self.prep = prep
        self.ready = {}
        self.asked = {}
        self.boxes = {}
        # Identity of what the last sync looked at; any change resyncs.
        self._seen = [None, None, None, None]
        self._resync_at = None

    def update(self, data, boxes, now_mono):
        """Once per frame, before any panel asks for a surface: queue what
        has changed, then take in what the worker has finished.

        Sync is gated on the identity of data.images, its two stamp dicts
        and `boxes` — HamClockData replaces each whole on every change — so
        the quiescent frame costs four `is` tests. A once-a-second resync
        covers a stand-in that edits a dict in place."""
        images = getattr(data, 'images', None)
        changed = getattr(data, 'image_changed_at', None)
        fetched = getattr(data, 'image_fetched_at', None)
        seen = self._seen
        if (images is not seen[0] or changed is not seen[1]
                or fetched is not seen[2] or boxes is not seen[3]
                or self._resync_at is None or now_mono >= self._resync_at):
            seen[0], seen[1], seen[2], seen[3] = images, changed, fetched, boxes
            self._resync_at = now_mono + 1.0
            self.sync(data, boxes)
        self.collect(data)

    def sync(self, data, boxes):
        """Request every image whose bytes or box differ from what is
        ready or already asked for. `boxes` = {key: (policy, (w, h))}."""
        self.boxes = boxes
        lock = getattr(data, 'lock', None)
        try:
            ctx = lock() if callable(lock) else None
        except Exception:
            ctx = None
        # One consistent snapshot of bytes and stamps: the data thread swaps
        # them as separate assignments. (The lock is held for dict reads
        # only; the requests — inline decodes, in the test suite — run after
        # it is released, and nothing here waits on the data thread.)
        wants = None
        if ctx is not None:
            try:
                with ctx:
                    wants = self._snapshot(data, boxes)
            except Exception:
                wants = None
        if wants is None:
            wants = self._snapshot(data, boxes)
        for key, want, raw in wants:
            self.asked[key] = want
            self.prep.request(key, want[0], want[1], want[2], raw)

    def _snapshot(self, data, boxes):
        # Every stamp BEFORE the bytes. refresh_images publishes a key's bytes
        # before its stamps, so a stamp read first is never newer than the
        # bytes read after it: at worst new bytes are paired with the old
        # stamp (one redundant job once the new stamp lands), never a new
        # stamp with OLD bytes, which would file the old picture under the
        # new stamp and keep it until the bytes next changed. sync holds
        # data.lock() round this as well; the order is what keeps a reader
        # honest without it.
        stamps = {}
        for key in boxes:
            try:
                stamps[key] = _image_stamp(data, key)
            except Exception:
                stamps[key] = None
        images = getattr(data, 'images', None)
        if not isinstance(images, dict):
            return ()
        out = []
        for key, (policy, box) in boxes.items():
            raw = images.get(key)
            stamp = stamps.get(key)
            if raw is None or stamp is None:
                continue
            want = (stamp, policy, box)
            if self.asked.get(key) == want:
                continue
            r = self.ready.get(key)
            if r is not None and r[:3] == want:
                # Already on hand: no job, but this is now the newest want,
                # so a result still in flight for something else (a box that
                # changed and changed back) arrives superseded instead of
                # replacing the right picture with one the panel cannot use.
                self.asked[key] = want
                continue
            if _decode_failed_ts.get(key) == stamp:
                continue            # this very payload already failed
            out.append((key, want, raw))
        return out

    def collect(self, data):
        for key, stamp, policy, box, surf, ms in self.prep.collect():
            _note_image_prep(ms, surf is None)
            if self.asked.get(key) != (stamp, policy, box):
                continue            # superseded while it was being prepared
            if surf is None:
                # First failure of THIS payload: tell the data layer, so the
                # key is refetched on the retry backoff instead of sitting
                # "satisfied" until the next slow cycle. The decoder is the
                # only part of the system that can tell a useless 200 from a
                # good one.
                if _decode_failed_ts.get(key) != stamp:
                    # With the stamp, so a data layer that has since taken
                    # newer bytes ignores the stale verdict rather than
                    # dropping them.
                    try:
                        data.mark_image_undecodable(key, stamp=stamp)
                    except TypeError:
                        try:
                            data.mark_image_undecodable(key)
                        except Exception:
                            pass
                    except Exception:
                        pass        # an older data layer has no such hook
                _decode_failed_ts[key] = stamp
            else:
                self.ready[key] = (stamp, policy, box, surf)
                _decode_failed_ts.pop(key, None)

    def surface(self, data, key):
        """The surface to blit for `key`, or None.

        Serves the last good picture while a newer one is prepared, and after
        a newer payload failed to decode — including once the data layer has
        dropped that payload, as mark_image_undecodable does. While that
        failure is the newest thing that happened to the key (no newer bytes,
        and no attempt since that failed to fetch anything: refetches that
        bring the same junk back keep it newest), the previous picture stays
        up under _image_status_text's 'image data not readable'. 1.0.11 kept
        the picture up through the same fault too (it decoded at draw time,
        by when the bad bytes had been fetched again), but labelled it 'no
        data yet': its decoder had dropped the bytes before the label was
        worked out. Once the requests themselves fail, the key gets nothing
        and the old picture comes down, as it did in 1.0.11: the SDO and MUF
        panels report the outage, and the propagation panel's tab cycle,
        which asks this method, leaves the tab out until the feed is back.
        (A feed that fails without sending junk first keeps its bytes in
        data.images, and so its picture, which _image_status_text labels
        with its age.) A key with no bytes and no such failure gets
        nothing."""
        images = getattr(data, 'images', None)
        if not isinstance(images, dict):
            return None
        if images.get(key) is None:
            failed = _decode_failed_ts.get(key)
            if failed is None or _fetch_failed(data, key):
                return None
            try:
                if failed != _image_stamp(data, key):
                    return None
            except Exception:
                return None
        r = self.ready.get(key)
        want = self.boxes.get(key)
        if r is None or want is None or (r[1], r[2]) != want:
            return None
        return r[3]

    def stamp_of(self, key):
        r = self.ready.get(key)
        return r[0] if r is not None else None

    def in_flight(self, key):
        """True while the newest request for `key` has been neither filed
        nor failed: what the panel shows now (the previous picture, or
        nothing) is about to be out of date."""
        want = self.asked.get(key)
        if want is None:
            return False
        r = self.ready.get(key)
        if r is not None and r[:3] == want:
            return False
        return _decode_failed_ts.get(key) != want[0]


def _prop_tab_h(fonts):
    """Height of the propagation panel's tab strip."""
    return max(20, fonts['panel'].get_height() + 6)


def _prop_image_rect(prop_inner, fonts):
    """Where the propagation panel draws its map, below the tab strip."""
    tab_h = _prop_tab_h(fonts)
    return pygame.Rect(prop_inner.x, prop_inner.y + tab_h + 4,
                       prop_inner.w, prop_inner.h - tab_h - 4)


def _image_boxes(layout, fonts):
    """{image key: (policy, (w, h))}: the rect each image is drawn into,
    computed exactly as the render loop's panel draws compute it."""
    sdo = _panel_inner_rect(layout['sdo'])
    muf = _panel_inner_rect(layout['muf'])
    prop = _prop_image_rect(_panel_inner_rect(layout['propagation']), fonts)
    boxes = {'solar-image': ('contain', (sdo.w, sdo.h)),
             'muf-map': ('width', (muf.w, muf.h))}
    for tab in PROP_TABS:
        key = PROP_TAB_IMAGE_KEY.get(tab)
        if key and key not in boxes:
            boxes[key] = ('contain', (prop.w, prop.h))
    return boxes


def _new_image_prep():
    """The render loop's _ImagePrep. HAMCLOCK_IMAGE_PREP=inline decodes on
    the render thread instead (the test suite's setting)."""
    threaded = os.environ.get('HAMCLOCK_IMAGE_PREP', '').strip().lower() != 'inline'
    try:
        # Made here, on the render thread, once: see _prepare_image.
        template = pygame.Surface((1, 1)).convert()
    except Exception:
        template = None
    prep = _ImagePrep(threaded=threaded, template=template)
    _image_prep_live[0] = prep
    return prep


# Tier 2.5: what to call each feed on screen. The panel titles ("SDO IMAGE")
# and the propagation tab labels ("drap", "aurora") do not name the upstream
# product, and during an outage the feed name is most of the information.
_IMAGE_LABEL = {
    'solar-image': 'SDO',
    'muf-map': 'MUF map',
    'enlil': 'Enlil',
    'drap': 'Aurora',
    'real-drap': 'D-layer',
}

# Optional per-key content-age fields on /api/health. Client-side fetch time
# cannot see that the server answered from its persisted disk cache (Tier
# 2.1), so when the server publishes a real content age we prefer it. Absent
# or -1 (the existing "unknown" convention at server.py's /api/health) falls
# back to the client's own last-successful-fetch stamp.
_HEALTH_AGE_FIELD = {
    'solar-image': 'sdo_age',
    'muf-map': 'muf_age',
    'enlil': 'enlil_age',
    'drap': 'drap_age',
    'real-drap': 'real_drap_age',
}

# Consecutive failed attempts before a feed is called "down" rather than
# "no data yet". With hamclock_data.IMAGE_RETRY_BACKOFF = (5, 10, 20, 40, 60)
# the 4th failure lands ~75 s in, which is long enough that a slow server or a
# boot-time race has been ruled out.
_IMAGE_DOWN_AFTER_FAILS = 4

# Show an age label once a displayed image is this old. Below it the label is
# clutter (the feeds refresh every 900 s); above it the picture may no longer
# describe the band conditions in front of the operator.
_IMAGE_STALE_S = 3600.0


def _fmt_eta(secs):
    """Coarse 'retry in ...' token. Never raises; never returns ''."""
    try:
        s = float(secs)
        if s != s:          # NaN
            return '?'
        if s <= 1:
            return 'now'
        # Round UP: a countdown that reads 0s while nothing has happened yet
        # is the same lie this tier exists to remove. Ceil first, then pick
        # the unit, so 59.9 s reads "1m" rather than "60s".
        s = int(s) + (1 if s > int(s) else 0)
        if s < 60:
            return '%ds' % s
        if s < 3600:
            return '%dm' % ((s + 59) // 60)
        if s < 86400:
            return '%dh' % (s // 3600)
        return '%dd' % (s // 86400)
    except Exception:
        return '?'


def _fmt_age(secs):
    """Coarse '... old' token. Never raises; never returns ''."""
    try:
        s = float(secs)
        if s != s or s < 0:
            return '?'
        if s < 60:
            return '%ds' % int(s)
        if s < 3600:
            return '%dm' % int(s // 60)
        if s < 86400:
            return '%dh' % int(s // 3600)
        return '%dd' % int(s // 86400)
    except Exception:
        return '?'


def _image_status_text(data, key, shown_stamp=None):
    """Honest one/two-line status for image panel `key`, or None.

    TOTAL by construction. The render loop evaluates this as an *argument* to
    draw_image, inside the per-panel `except Exception: pass`, so an exception
    escaping here does not merely lose the status — it skips the draw_image
    call entirely and leaves the panel blank, which is strictly worse than the
    string it was meant to replace. Hence .get() on every dict lookup (getattr
    guards the attribute, never the key), isinstance checks on everything that
    came off the wire, and a blanket except returning None.

    Returning None means "say nothing", which is the right answer for a fresh
    image and for any data object this function does not understand.

    `shown_stamp` (1.0.12) is the stamp of the picture the panel draws under
    this status (_ImageStore.stamp_of), or None when it draws none. Only the
    'not readable' case uses it: that picture is then OLDER than the payload
    data describes, so its age cannot be read off data.

    Deliberately NOT sourced from `data.images.get(key) is not None`: that
    cannot tell a decode failure from a decode success, and data.images is
    cumulative (refresh_images does new_images.update(fetched) and never
    deletes), so it stays truthy forever after one good cycle. The decode
    verdict comes from _decode_failed_ts (Tier 1.2) and the liveness verdict
    from the per-key retry state (Tier 1.4).
    """
    try:
        name = _IMAGE_LABEL.get(key, 'image')
        now = time.time()

        images = getattr(data, 'images', None)
        raw = images.get(key) if isinstance(images, dict) else None

        fa = getattr(data, 'image_fetched_at', None)
        stamp = fa.get(key) if isinstance(fa, dict) else None
        if stamp is None:
            stamp = getattr(data, 'last_image_refresh', None)

        # 1) Bytes in hand that SDL refused. Checked first and against the
        #    stamp that produced them, so a *newly* bad payload is reported
        #    even while _ImageStore is still showing the last good surface
        #    underneath. The memo is stamped with _image_stamp (when the
        #    bytes changed), so that is what it is compared with.
        #    And whether or not the data layer has since dropped those bytes
        #    (it does, for exactly this reason): the panel keeps the previous
        #    picture through it, and "no data yet" over a picture is wrong.
        #    Unless an attempt since then failed to fetch anything: the
        #    dropped junk is no longer the latest news, _ImageStore stops
        #    serving the old picture, and step 2 reports the outage.
        failed = _decode_failed_ts.get(key)
        if failed is not None and (raw is not None
                                   or not _fetch_failed(data, key)):
            try:
                if failed == _image_stamp(data, key):
                    # The picture under this label can be hours old (an
                    # upstream that keeps serving one bad body holds it up),
                    # and a stale picture without its age is worse than none.
                    # Its stamp is when its bytes arrived, so this is the
                    # least it can be — unless the wall clock has been
                    # stepped forward since (the Pi has no RTC), which
                    # inflates it by the step, as it does the server's own
                    # /api/health ages.
                    if (isinstance(shown_stamp, (int, float))
                            and not isinstance(shown_stamp, bool)
                            and shown_stamp > 0
                            and now - shown_stamp >= _IMAGE_STALE_S):
                        return '%s: image data\nnot readable, %s old' % (
                            name, _fmt_age(now - shown_stamp))
                    return '%s: image data\nnot readable' % name
            except Exception:
                pass

        fs = getattr(data, 'image_fail_streak', None)
        streak = fs.get(key, 0) if isinstance(fs, dict) else 0
        if not isinstance(streak, int) or isinstance(streak, bool):
            streak = 0

        # 2) Nothing to draw at all.
        if raw is None:
            if streak <= 0:
                return '%s: fetching...' % name
            nd = getattr(data, 'image_next_due', None)
            due = nd.get(key) if isinstance(nd, dict) else None
            head = ('%s: feed down' % name if streak >= _IMAGE_DOWN_AFTER_FAILS
                    else '%s: no data yet' % name)
            if isinstance(due, (int, float)) and not isinstance(due, bool):
                return '%s\nretry %s' % (head, _fmt_eta(due - now))
            return head

        # 3) An image is on screen. Say how old it is once that matters.
        age = None
        health = getattr(data, 'health', None)
        if isinstance(health, dict):
            hv = health.get(_HEALTH_AGE_FIELD.get(key) or '\x00')
            if (isinstance(hv, (int, float)) and not isinstance(hv, bool)
                    and hv >= 0):
                age = float(hv)
        if (age is None and isinstance(stamp, (int, float))
                and not isinstance(stamp, bool) and stamp > 0):
            age = now - float(stamp)
        if age is not None and age >= _IMAGE_STALE_S:
            return '%s %s old' % (name, _fmt_age(age))
        return None
    except Exception:
        return None


def _compute_dirty_rects(state, panel_rects, active_tab,
                         now_sec, data_refresh, image_refresh):
    """Return list of pygame.Rect to pass to display.update(), or None
    to signal the caller to use display.flip() for a full repaint.

    Triggers a full flip on: first frame, tab change, screen-size change.
    Otherwise marks dirty: header+status when the second ticks over;
    data-fed panels when data_refresh changes; image-fed panels when
    image_refresh changes. State dict is mutated to record this frame's
    values so the next call can diff against them.
    """
    if state.get('full_flip_pending') or state.get('prev_active_tab') != active_tab:
        state['full_flip_pending'] = False
        state['prev_active_tab'] = active_tab
        state['prev_second'] = now_sec
        state['prev_data_refresh'] = data_refresh
        state['prev_image_refresh'] = image_refresh
        return None
    dirty = []
    if now_sec != state.get('prev_second'):
        state['prev_second'] = now_sec
        for k in ('header', 'status'):
            r = panel_rects.get(k)
            if r is not None:
                dirty.append(r)
    if data_refresh != state.get('prev_data_refresh'):
        state['prev_data_refresh'] = data_refresh
        for k in ('solar', 'bands', 'geomag', 'xray', 'open_bands',
                  'muf_text', 'dx_spots', 'band_activity'):
            r = panel_rects.get(k)
            if r is not None and r not in dirty:
                dirty.append(r)
    if image_refresh != state.get('prev_image_refresh'):
        state['prev_image_refresh'] = image_refresh
        # muf_text joined this group when the map moved into it: it is now
        # image-fed as well as data-fed, and without this the map would only
        # refresh when the SOLAR numbers happened to change.
        for k in ('sdo', 'propagation', 'muf_text'):
            r = panel_rects.get(k)
            if r is not None and r not in dirty:
                dirty.append(r)
    return dirty


# ==========================================================================
# Opt-in diagnostics report
# ==========================================================================
# The maintainer has no ARMv6 hardware, so every Pi wall-clock figure in this
# project is extrapolated from x86 and unverified. This lets an operator who
# WANTS to help answer that with one keypress.
#
# Three rules govern everything below, and they are not negotiable:
#
#   1. Nothing is ever sent unless the operator presses the button/key AND
#      then confirms. Every single time. There is no boot-time send, no timer,
#      no retry-on-failure (a retry loop is an unattended resend), and no code
#      path from module import to a POST that does not pass through
#      _report_confirm().
#   2. The confirm dialog says, in plain language, exactly what leaves the
#      device — including that the attached screenshot has the operator's
#      callsign in the header, so a report with a screenshot is NOT anonymous.
#      We say that rather than let someone assume otherwise.
#   3. Nothing outside this project's own diagnostics is collected. No file
#      contents, no credentials, no WiFi config. The one block we do not
#      author ourselves — the local server's /api/diagnostics body — is walked
#      and any secret-shaped key is dropped before it can be sent.
#
# Stdlib only (urllib/json/base64/uuid): the Pi must not grow a pip dependency
# for this.

TELEMETRY_URL = 'https://hamclock-reborn.org/api/telemetry'
TELEMETRY_SCHEMA = 1
# One attempt, 15 s. Long enough for a slow rural uplink to finish a ~130 KB
# POST, short enough that the operator gets an answer while still looking at
# the screen.
TELEMETRY_TIMEOUT_S = 15.0
TELEMETRY_UA = 'hamclock-pi1-report/1 (+https://hamclock-reborn.org)'

# How long the render loop waits before it takes the button back.
#
# A send that spends each timeout once costs SERVER_DIAG_TIMEOUT_S (20) +
# TELEMETRY_TIMEOUT_S (15) = 35 s. That is not a ceiling: urllib applies the
# timeout to each blocking socket operation, and create_connection spends it
# once per address the name resolves to — measured, timeout=2 against four
# unanswering addresses gave up after 8.0 s, and the telemetry host resolves
# to 2 A + 2 AAAA. What has no deadline at all is getaddrinfo(): a socket
# timeout starts after the name resolves, so a stuck resolver — a DNS server
# that accepts the query and never answers is the ordinary way this happens
# on a rural link — pins the worker thread indefinitely.
# The worker is the ONLY thing that ends the 'sending' stage, so until now
# that wedged the report button until the next restart, silently: _report_open
# refuses while stage != 'idle' and the notice had already aged out, so the
# screen looked completely normal and every later press did nothing.
#
# 75 s is a little over double the spend-each-timeout-once case, so a slow
# send is not cut short unless it is also retrying addresses, and it is still
# well inside the time an operator will wait before deciding the button is
# broken. A send the watchdog gives up on can therefore still arrive; the
# worker journals that late outcome itself (see _send_telemetry_async).
REPORT_SEND_WATCHDOG_S = 75.0

# The local server's diagnostics endpoint, embedded verbatim (after scrubbing)
# under payload['server']. Path only — the host comes from the live
# HamClockData instance so a non-default --server URL is honoured.
SERVER_DIAG_PATH = '/api/diagnostics'
# Measured 1-18 ms on x86, from which I concluded a 2 s budget had "ample
# ARMv6 headroom". The first field report that could answer the question said
# otherwise: 'TimeoutError: timed out'. A 700 MHz single core already running a
# 10 FPS loop, and possibly a cpulimited cairosvg, does not serve a request in
# the time an idle x86 does. The fetch now happens on the SENDER thread rather
# than the render thread, so a generous budget costs the display nothing.
SERVER_DIAG_TIMEOUT_S = 20.0
SERVER_DIAG_MAX_BYTES = 64 * 1024

# A 720x450 antialiased frame is ~73 KB of PNG -> ~98 KB of base64. The cap is
# ~3.5x that, so a legitimate frame always fits and a pathological one (a
# corrupted surface, a future 1440x900 native mode) is DROPPED rather than
# truncated: half a PNG is not a smaller screenshot, it is a broken one.
SCREENSHOT_MAX_B64 = 350 * 1024

# How long the status bar keeps a report outcome on screen.
REPORT_NOTICE_TTL_S = 10.0

# Key names that may never appear in the payload. Applied to the one block we
# do not author (the local server's /api/diagnostics body) and asserted
# against the whole payload by the test suite.
_SECRET_KEY_RE = re.compile(
    r'pass|pwd|secret|token|api[-_]?key|apikey|credential|auth|cookie|'
    r'session|ssid|psk|wpa|wifi|private|privkey|ssh|bearer|salt|signature',
    re.I)

_DEVICE_ID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def _mono():
    """Monotonic seconds, falling back to the wall clock.

    Looked up with getattr rather than imported at module scope on purpose:
    the render-loop tests replace hamclock_pygame.time with a stub exposing
    only time/sleep/gmtime/strftime, and an AttributeError raised per frame
    would land in the loop's consecutive_errors counter."""
    fn = getattr(time, 'monotonic', None)
    if fn is None:
        return time.time()
    return fn()


# ---- frame-time ring buffer ----------------------------------------------
# Fixed-size, index-advanced, never grows, never allocates a container. 600
# slots is 60 s of history at 10 FPS — long enough that a report taken any
# time after the first minute of uptime describes steady state, small enough
# (~5 KB) to be free on a 512 MB box.
_FRAME_MS_CAP = 600
_frame_ms_ring = [0.0] * _FRAME_MS_CAP
_frame_ms_pos = 0
_frame_ms_n = 0
# Samples above this are not frame times: they are an NTP step (the loop reads
# the wall clock when monotonic is unavailable), a VT switch, or the process
# being descheduled. Recording them would move p99 by an order of magnitude
# and make the whole measurement worthless.
_FRAME_MS_SANE_MAX = 10_000.0

# Last observed draw cost per panel, in ms. Bounded by the _CADENCE_S key set.
_panel_ms: dict = {}

_first_paint_s = None


def _record_frame_ms(t0):
    """Record one frame's render cost, measured from `t0` (a _mono() stamp).

    Called once per frame from the render loop: no allocation beyond the
    float itself, no growth, no sort. Percentiles are computed only when a
    report is actually built."""
    global _frame_ms_pos, _frame_ms_n
    ms = (_mono() - t0) * 1000.0
    if ms < 0.0 or ms > _FRAME_MS_SANE_MAX:
        return None
    _frame_ms_ring[_frame_ms_pos] = ms
    _frame_ms_pos = (_frame_ms_pos + 1) % _FRAME_MS_CAP
    if _frame_ms_n < _FRAME_MS_CAP:
        _frame_ms_n += 1
    return ms


def _record_panel_ms(name, t0):
    """Record the last draw cost of one panel. Same no-allocation contract.

    ONE sample per panel, overwritten every draw — so comparing two reports
    panel by panel compares two moments, not two builds."""
    ms = (_mono() - t0) * 1000.0
    if 0.0 <= ms <= _FRAME_MS_SANE_MAX:
        _panel_ms[name] = ms


# ---- present cost --------------------------------------------------------
# The whole display.update()/flip() call, timed on its own — on the Pi chiefly
# SDL's texture upload — with the height of the band it uploads. frame_ms
# includes this cost but
# cannot separate it from drawing, and it is the part that depends on WHERE
# things were drawn rather than what (see _SLOW_PHASE_OFFSET_S). Same
# fixed-size ring discipline as frame_ms.
_present_ms_ring = [0.0] * _FRAME_MS_CAP
_present_span_ring = [0] * _FRAME_MS_CAP
_present_pos = 0
_present_n = 0
_present_flips = 0


def _dirty_span(rects):
    """Rows SDL uploads for these dirty rects: one full-width band from the
    top of the highest to the bottom of the lowest, whatever lies between."""
    if not rects:
        return 0
    return max(r.bottom for r in rects) - min(r.top for r in rects)


def _record_present(ms, span_rows, flipped):
    """One presented frame: upload cost in ms, rows uploaded, full flip?"""
    global _present_pos, _present_n, _present_flips
    if ms is None or ms < 0.0 or ms > _FRAME_MS_SANE_MAX:
        return
    _present_ms_ring[_present_pos] = ms
    _present_span_ring[_present_pos] = int(span_rows)
    _present_pos = (_present_pos + 1) % _FRAME_MS_CAP
    if _present_n < _FRAME_MS_CAP:
        _present_n += 1
    if flipped:
        _present_flips += 1


def _present_summary():
    """{'n','p50','p90','max','span_p50','span_max','flips_total'}, ms/rows."""
    n = _present_n
    if n <= 0:
        return {'n': 0}
    vals = sorted(_present_ms_ring[:n])
    spans = sorted(_present_span_ring[:n])
    return {
        'n': n,
        'p50': round(_percentile(vals, 0.50), 1),
        'p90': round(_percentile(vals, 0.90), 1),
        'max': round(vals[-1], 1),
        'span_p50': _percentile(spans, 0.50),
        'span_max': spans[-1],
        'flips_total': _present_flips,
    }


# The slowest recent frames and what each one drew. p99 alone said frames
# were slow but not which or why, and a reader had to guess; the guess that
# five heavy panels were piling up turned out to be wrong. Appended to only
# when a frame is actually slow, so ordinary frames allocate nothing.
_SLOW_FRAME_MS = 80.0
_slow_frames = collections.deque(maxlen=32)


def _note_slow_frame(frame_ms, present_ms, span_rows, drew, flipped):
    if frame_ms is None or frame_ms < _SLOW_FRAME_MS:
        return
    _slow_frames.append((
        _mono(), round(frame_ms, 1),
        None if present_ms is None else round(present_ms, 1),
        int(span_rows), '+'.join(sorted(drew)) or '-', bool(flipped)))


def _slow_frames_summary(limit=8, window_s=120.0):
    """The `limit` slowest frames of the last `window_s`, slowest first."""
    try:
        now = _mono()
        recent = sorted((f for f in _slow_frames if now - f[0] <= window_s),
                        key=lambda f: f[1], reverse=True)[:limit]
        return [{'ago_s': round(now - t, 1), 'ms': ms, 'present_ms': pm,
                 'span': sp, 'drew': drew, 'flip': fl}
                for (t, ms, pm, sp, drew, fl) in recent]
    except Exception:
        return []


# Wall clock minus monotonic clock at import. If the wall clock is stepped
# while the process runs (an NTP correction on a Pi with no RTC), the
# difference between this and the same figure at report time is the step.
# The Oct 2026 report revealed a ~10 s backward step in the seven minutes
# before it was sent; nothing in it said so.
_WALL_MINUS_MONO_AT_IMPORT = time.time() - _mono() if hasattr(time, 'monotonic') else None
_IMPORT_MONO = _mono()


def _clock_step_s():
    """Net wall-clock step since this process started, in seconds, or None."""
    try:
        if _WALL_MINUS_MONO_AT_IMPORT is None:
            return None
        return round((time.time() - time.monotonic()) - _WALL_MINUS_MONO_AT_IMPORT, 1)
    except Exception:
        return None


#: systemd-timesyncd touches this each time it accepts an NTP sample and
#: adjusts the clock. It lives in the service's RuntimeDirectory, so systemd
#: deletes it (and /run/systemd/timesync) whenever timesyncd stops.
_TIMESYNC_SYNCED = '/run/systemd/timesync/synchronized'


def _ntp_last_sync_age_s():
    """Seconds since the running systemd-timesyncd last accepted an NTP
    sample and adjusted the clock, or None.

    timesyncd touches /run/systemd/timesync/synchronized after every sample
    it accepts, slewed or stepped (systemd v257 timesyncd-manager.c; a
    sample it rejects as a spike leaves the file alone), so the mtime is the
    LAST accepted sync, where _ntp_synced() only says whether there has been
    one. The file is in the service's RuntimeDirectory: systemd deletes it
    whenever timesyncd stops, and the settings script restarts timesyncd
    whenever it applies an NTP setting. So:
      * an age: healthy reads under ~35 minutes (PollIntervalMaxSec=2048),
        up to ~70 after a rejected spike; hours mean samples are not getting
        through, and the Pi (no RTC) is running on its crystal — the likeliest
        reading of the ~10 s backward steps in the Oct and Nov 2026 reports;
      * None with ntp_synced False: timesyncd is running but has accepted
        nothing since it (re)started;
      * None with ntp_synced None: timesyncd is not running — stopped, or
        replaced by another time daemon (chrony, ntpd), whose syncs these
        fields cannot see.
    A negative age means the clock was stepped back AFTER the last accepted
    sample, by something other than timesyncd."""
    try:
        return round(time.time() - os.stat(_TIMESYNC_SYNCED).st_mtime, 1)
    except Exception:
        return None


def _ntp_synced():
    """True when the running systemd-timesyncd has accepted an NTP sample
    since it (re)started, False when it is running but has not, None when it
    is not running or this is not a timesyncd system (systemd removes
    /run/systemd/timesync whenever the service stops)."""
    try:
        if os.path.exists(_TIMESYNC_SYNCED):
            return True
        if os.path.isdir('/run/systemd/timesync'):
            return False
    except Exception:
        pass
    return None


def _percentile(vals, q):
    """Nearest-rank percentile of an already-sorted list. None when empty."""
    if not vals:
        return None
    idx = int(round((len(vals) - 1) * q))
    if idx < 0:
        idx = 0
    elif idx >= len(vals):
        idx = len(vals) - 1
    return vals[idx]


def _frame_ms_summary():
    """{'p50','p90','p99','n'} over the ring. Values are ms, 1 decimal."""
    n = _frame_ms_n
    if n <= 0:
        return {'p50': None, 'p90': None, 'p99': None, 'n': 0}
    vals = sorted(_frame_ms_ring[:n])
    return {
        'p50': round(_percentile(vals, 0.50), 1),
        'p90': round(_percentile(vals, 0.90), 1),
        'p99': round(_percentile(vals, 0.99), 1),
        'n': n,
    }


def _note_first_paint():
    """Stamp boot-to-first-paint the first time the dashboard is presented."""
    global _first_paint_s
    if _first_paint_s is not None:
        return
    age = _process_age_s()
    _first_paint_s = age if age is not None else 0.0


def _process_age_s():
    """Seconds since THIS process started, from /proc.

    Measured against process start rather than module import so the figure
    includes interpreter startup and the pygame import — on an ARMv6 Pi 1 that
    is a large and entirely unmeasured slice of boot-to-first-paint. None when
    /proc is unavailable or unparseable."""
    stat = _read_text('/proc/self/stat', 4096)
    up = _read_text('/proc/uptime', 256)
    if not stat or not up:
        return None
    try:
        # comm (field 2) is parenthesised and may itself contain spaces.
        tail = stat.rsplit(')', 1)[1].split()
        start_ticks = float(tail[19])          # field 22 overall
        hz = float(os.sysconf('SC_CLK_TCK'))
        uptime = float(up.split()[0])
        age = uptime - (start_ticks / hz)
    except Exception:
        return None
    if age < 0.0 or age > 10.0 * 365 * 24 * 3600:
        return None
    return round(age, 2)


# ---- collection ----------------------------------------------------------

def _read_text(path, limit=65536):
    """Read a small text file. Returns None on ANY failure.

    Every /proc and /etc read in the collector goes through here so that a
    missing, unreadable, or exploding file yields null for that one field
    instead of aborting the whole report."""
    try:
        with open(path, 'r', errors='replace') as f:
            return f.read(limit)
    except Exception:
        return None


def _cpuinfo_fields():
    """{Model, Hardware, Revision, model name, Processor} from /proc/cpuinfo.

    Raspberry Pi OS reports the board as 'Model' and the SoC as 'Hardware' +
    'Revision'; desktop x86 kernels report neither and use 'model name'."""
    out = {}
    txt = _read_text('/proc/cpuinfo')
    if not txt:
        return out
    for line in txt.splitlines():
        if ':' not in line:
            continue
        k, _, v = line.partition(':')
        k = k.strip()
        v = v.strip()
        if k in ('Model', 'Hardware', 'Revision', 'model name', 'Processor'):
            # Keep the FIRST occurrence: on a multi-core box every core
            # repeats 'model name', and they are identical.
            out.setdefault(k, v)
    return out


def _meminfo_total_kb():
    txt = _read_text('/proc/meminfo', 8192)
    if not txt:
        return None
    for line in txt.splitlines():
        if line.startswith('MemTotal:'):
            try:
                return int(line.split()[1])
            except Exception:
                return None
    return None


def _uptime_s():
    txt = _read_text('/proc/uptime', 256)
    if not txt:
        return None
    try:
        return int(float(txt.split()[0]))
    except Exception:
        return None


def _os_pretty_name():
    txt = _read_text('/etc/os-release', 8192)
    if not txt:
        return None
    for line in txt.splitlines():
        if line.startswith('PRETTY_NAME='):
            return line.split('=', 1)[1].strip().strip('"') or None
    return None


def _uname():
    """os.uname() when available, else platform.uname(). None on failure.

    platform is imported lazily because it drags subprocess in with it, and
    this client boots on a 512 MB single-core box."""
    fn = getattr(os, 'uname', None)
    if fn is not None:
        try:
            return fn()
        except Exception:
            pass
    try:
        import platform
        return platform.uname()
    except Exception:
        return None


def _collect_host():
    """host block. Every field individually guarded -> null, never an except."""
    cpu = _cpuinfo_fields()
    un = _uname()

    model = cpu.get('Model')
    if not model:
        # /proc/device-tree/model is NUL-terminated.
        dt = _read_text('/proc/device-tree/model', 512)
        model = dt.strip('\x00 \n') if dt else None
    if not model and un is not None:
        model = getattr(un, 'machine', None)

    cpu_name = cpu.get('model name') or cpu.get('Processor') or (
        getattr(un, 'machine', None) if un is not None else None)
    hw = cpu.get('Hardware')
    rev = cpu.get('Revision')
    if cpu_name and (hw or rev):
        cpu_name = '%s [%s%s]' % (
            cpu_name, hw or '?', (' rev ' + rev) if rev else '')
    elif hw:
        cpu_name = '%s%s' % (hw, (' rev ' + rev) if rev else '')

    try:
        cores = os.cpu_count()
    except Exception:
        cores = None

    return {
        'model': model or None,
        'cpu': cpu_name or None,
        'cores': cores,
        'mem_total_kb': _meminfo_total_kb(),
        'kernel': (getattr(un, 'release', None) if un is not None else None),
        'os': _os_pretty_name() or (
            getattr(un, 'sysname', None) or getattr(un, 'system', None)
            if un is not None else None),
        'python': '%d.%d.%d' % sys.version_info[:3],
        'uptime_s': _uptime_s(),
    }


def _collect_display(screen):
    """display block — the single most valuable field in the whole report.

    10-monitor.conf ships DefaultDepth 16 and pygame's smoothscale raises
    ValueError on 8- and 16-bit surfaces (see _smoothscale_safe), so what the
    kiosk actually gets for driver and depth has never been observed on real
    hardware. This settles it."""
    out = {'sdl_driver': None, 'bitsize': None, 'size': None,
           'fullscreen': None}
    try:
        out['sdl_driver'] = pygame.display.get_driver()
    except Exception:
        pass
    if screen is None:
        return out
    try:
        out['bitsize'] = int(screen.get_bitsize())
    except Exception:
        pass
    try:
        w, h = screen.get_size()
        out['size'] = [int(w), int(h)]
    except Exception:
        pass
    try:
        out['fullscreen'] = bool(screen.get_flags() & pygame.FULLSCREEN)
    except Exception:
        pass
    return out


def _cairosvg_version():
    """cairosvg's version WITHOUT importing it.

    Importing cairosvg pulls in cffi and the cairo shared library — tens of MB
    of RSS in a client process that never rasterizes anything (server.py does
    that, in its own process). importlib.metadata reads the dist-info instead."""
    try:
        from importlib import metadata as _md
    except Exception:
        return None
    try:
        return _md.version('cairosvg')
    except Exception:
        pass
    # Installed without metadata (vendored, or a .pth): fall back to asking
    # the import system whether the module exists, still without importing it.
    try:
        import importlib.util
        return 'present' if importlib.util.find_spec('cairosvg') else None
    except Exception:
        return None


def _collect_versions():
    try:
        pg = pygame.version.ver
    except Exception:
        pg = None
    try:
        sdl = '.'.join(str(int(x)) for x in pygame.get_sdl_version())
    except Exception:
        sdl = None
    try:
        import shutil
        cpulimit = bool(shutil.which('cpulimit'))
    except Exception:
        cpulimit = None
    return {
        'pygame': pg,
        'sdl': sdl,
        'cairosvg': _cairosvg_version(),
        'cpulimit': cpulimit,
    }


def _git_head_sha():
    """Short HEAD sha read straight out of .git, or None.

    Deliberately not `git rev-parse`: the installed kiosk has neither a git
    checkout nor a git binary, and spawning a subprocess on ARMv6 to learn a
    string that is sitting in a file is a poor trade."""
    here = os.path.dirname(os.path.abspath(__file__))
    head = _read_text(os.path.join(here, '.git', 'HEAD'), 512)
    if not head:
        return None
    head = head.strip()
    if not head.startswith('ref:'):
        return head[:12] if re.match(r'^[0-9a-f]{7,40}$', head) else None
    ref = head.split(':', 1)[1].strip()
    sha = _read_text(os.path.join(here, '.git', ref), 128)
    if sha and sha.strip():
        return sha.strip()[:12]
    packed = _read_text(os.path.join(here, '.git', 'packed-refs'), 262144)
    for line in (packed or '').splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref:
            return parts[0][:12]
    return None


def _app_version():
    """Release version and/or git sha, or 'unknown'.

    Both when both are known ('1.0.0+2b52f68f'): the release string is what an
    operator can quote, the sha is what pins the exact code a timing figure
    was measured on, and a report that has to be matched to one of several
    builds of the same release is worth much less."""
    env = os.environ.get('HAMCLOCK_VERSION')
    if env:
        return env.strip()[:64]
    here = os.path.dirname(os.path.abspath(__file__))
    ver = None
    for cand in (os.path.join(here, 'VERSION'),
                 '/etc/hamclock-lite/version'):
        txt = _read_text(cand, 256)
        if txt and txt.strip():
            ver = txt.strip().splitlines()[0][:32]
            break
    sha = _git_head_sha()
    if ver and sha:
        return ('%s+%s' % (ver, sha))[:64]
    return ver or sha or 'unknown'


def _install_kind():
    """'kiosk' | 'offline' | None. Never guesses beyond what is on disk."""
    env = os.environ.get('HAMCLOCK_INSTALL')
    if env in ('kiosk', 'offline'):
        return env
    try:
        if os.path.exists('/etc/hamclock-lite/offline-install'):
            return 'offline'
        if os.path.exists('/etc/systemd/system/hamclock-kiosk.service'):
            return 'kiosk'
    except OSError:
        pass
    return None


def _scrub_secrets(obj, depth=0):
    """Drop any secret-shaped key from a structure we did not author.

    The /api/diagnostics body is written by the server, embedded verbatim, and
    could grow a field we never reviewed. Defence in depth: walk it once and
    drop anything whose KEY looks like a credential. Depth-limited so a
    self-referential or absurdly nested body cannot blow the stack."""
    if depth > 12:
        return None
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            ks = str(k)
            if _SECRET_KEY_RE.search(ks):
                continue
            out[ks] = _scrub_secrets(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [_scrub_secrets(v, depth + 1) for v in obj[:200]]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)[:512]


def _diag_error(reason):
    """A self-describing stand-in for a diagnostics block we could not get.

    Returning a bare None taught us nothing: the first report from real
    hardware came back with "server": null, and the reason was only in the
    Pi's journal — on a box the maintainer cannot reach. A report that cannot
    explain its own gaps costs a round trip through the operator, which is the
    thing telemetry exists to avoid. Short, no secrets, no host paths.
    """
    return {'error': str(reason)[:200]}


def _fetch_server_diagnostics(base_url=None, timeout=SERVER_DIAG_TIMEOUT_S):
    """GET the local server's /api/diagnostics.

    On failure returns {'error': ...} rather than None, so the report itself
    says why the block is missing.

    Short timeout on purpose: this runs on the render thread, once, in
    response to a keypress. The server is on loopback, so the realistic
    failure is 'not running' (instant ECONNREFUSED), not a slow reply — and
    measured, the endpoint answers in 1-18 ms on x86, so even a 50x slower
    ARMv6 has ample headroom.
    """
    base = (base_url or 'http://localhost:8080').rstrip('/')
    try:
        req = _Request(base + SERVER_DIAG_PATH)
        req.add_header('Accept', 'application/json')
        req.add_header('User-Agent', TELEMETRY_UA)
        resp = _urlopen(req, timeout=timeout)
    except Exception as e:
        # HTTP 404 here means the local server predates /api/diagnostics —
        # worth distinguishing from "not running", because the fix differs.
        code = getattr(e, 'code', None)
        reason = ('http %s' % code) if code else '%s: %s' % (type(e).__name__, e)
        print('[report] server diagnostics unavailable: %s' % e,
              file=sys.stderr)
        return _diag_error(reason)
    try:
        raw = resp.read(SERVER_DIAG_MAX_BYTES + 1)
    except Exception as e:
        return _diag_error('read: %s' % type(e).__name__)
    finally:
        try:
            resp.close()
        except Exception:
            pass
    if not raw:
        return _diag_error('empty response')
    if len(raw) > SERVER_DIAG_MAX_BYTES:
        return _diag_error('oversize: %d bytes' % len(raw))
    try:
        body = json.loads(raw.decode('utf-8', 'replace'))
    except Exception as e:
        return _diag_error('parse: %s' % type(e).__name__)
    if not isinstance(body, (dict, list)):
        return None
    return _scrub_secrets(body)


#: Longest edge we will send. The screenshot is a diagnostic, not an archive:
#: it has to show layout, legibility and which panels are blank, and it does
#: that just as well at half size.
SCREENSHOT_MAX_EDGE = 800


def _screenshot_b64(surface, cap=None):
    """Base64 PNG of `surface`, downscaled to SCREENSHOT_MAX_EDGE, or None.

    Encoded string is capped: over the limit we drop the screenshot entirely
    and send null. A truncated image is not a smaller screenshot.

    It is downscaled first because the cap started biting. A 1440x900 frame
    came to 209 KB of PNG (279 KB base64) while the MUF panel was still empty;
    once the map actually rendered, the added contour detail pushed it past the
    350 KB cap and the report arrived with no screenshot at all — losing the
    picture at exactly the moment the display finally worked.
    """
    if surface is None:
        return None
    limit = SCREENSHOT_MAX_B64 if cap is None else cap
    try:
        w, h = surface.get_size()
        longest = max(w, h)
        if longest > SCREENSHOT_MAX_EDGE:
            scale = SCREENSHOT_MAX_EDGE / float(longest)
            surface = _smoothscale_safe(
                surface, (max(1, int(w * scale)), max(1, int(h * scale))))
        buf = io.BytesIO()
        pygame.image.save(surface, buf, 'shot.png')
        raw = buf.getvalue()
    except Exception as e:
        print('[report] screenshot failed: %s' % e, file=sys.stderr)
        return None
    if not raw:
        return None
    # Cheap pre-check against the raw PNG (base64 is 4/3 of it) so an absurd
    # frame never costs us the big encode allocation on a 512 MB box.
    if len(raw) > (limit // 4) * 3:
        print('[report] screenshot %d B exceeds the cap; sending none'
              % len(raw), file=sys.stderr)
        return None
    try:
        import base64
        b64 = base64.b64encode(raw).decode('ascii')
    except Exception as e:
        print('[report] screenshot encode failed: %s' % e, file=sys.stderr)
        return None
    if len(b64) > limit:
        print('[report] screenshot %d B base64 exceeds the cap; sending none'
              % len(b64), file=sys.stderr)
        return None
    return b64


def _get_or_create_device_id(settings, path=None):
    """Return this Pi's report id, minting and persisting one on first use.

    A uuid4 — random. Deliberately NOT derived from the MAC, the CPU serial,
    or the callsign: its only job is to let two reports from the same Pi be
    recognised as the same Pi, and nothing about the operator should be
    recoverable from it. Persisted via the existing write_settings so it
    survives reboots; a failed write is logged and the id is still used for
    this session (a report with a fresh id beats no report)."""
    if isinstance(settings, dict):
        cur = settings.get(DEVICE_ID_KEY)
        if isinstance(cur, str) and _DEVICE_ID_RE.match(cur):
            return cur
    try:
        import uuid
        new_id = str(uuid.uuid4())
    except Exception:
        return None
    if isinstance(settings, dict):
        settings[DEVICE_ID_KEY] = new_id
        try:
            write_settings(settings, SETTINGS_PATH if path is None else path)
        except Exception as e:
            print('[report] could not persist the report id: %s' % e,
                  file=sys.stderr)
    return new_id


def _collect_telemetry(screen, data, fonts=None, settings=None,
                       settings_path=None, screenshot=True,
                       defer_server=False):
    """Build the diagnostics payload. Collects only; sends nothing.

    `fonts` is accepted for call-site symmetry with the draw helpers and is
    not read — no font metric goes into the report.

    Every sub-collector is individually guarded, so a Pi with a hostile /proc
    still produces a well-formed payload full of nulls rather than an
    exception in the render loop."""
    try:
        sent_at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    except Exception:
        sent_at = None
    base = getattr(data, 'server_url', None)
    return {
        'schema': TELEMETRY_SCHEMA,
        'device_id': _get_or_create_device_id(settings, settings_path),
        'sent_at': sent_at,
        'app': {
            'version': _app_version(),
            'mode': 'pygame',
            'install': _install_kind(),
            # host.uptime_s is the machine's. The Oct 2026 report read as six
            # days of clean fetches; both processes were seven minutes old.
            'proc_age_s': _process_age_s(),
        },
        'host': dict(_collect_host(), clock_step_s=_clock_step_s(),
                     ntp_synced=_ntp_synced(),
                     ntp_last_sync_age_s=_ntp_last_sync_age_s()),
        'display': _collect_display(screen),
        'versions': _collect_versions(),
        'perf': {
            'frame_ms': _frame_ms_summary(),
            'panel_ms': dict((k, round(v, 1)) for k, v in _panel_ms.items()),
            'boot_to_first_paint_s': _first_paint_s,
            'present': _present_summary(),
            'slow_frames': _slow_frames_summary(),
            'glyph': dict(_glyph_stats, size=len(_glyph_cache),
                          cap=_GLYPH_CACHE_CAP),
            'image_prep': _image_prep_summary(),
        },
        # defer_server: leave this for the sender thread. Collecting it here
        # blocks the 10 FPS render loop while the confirm dialog is being
        # built, which is how a 2 s budget turned into a visible stall and
        # then a timeout on real hardware. The dialog lists categories, not
        # values, so nothing on screen depends on having it yet.
        'server': (None if defer_server else _fetch_server_diagnostics(base)),
        'screenshot_png_b64': (_screenshot_b64(screen) if screenshot
                               else None),
    }


# ---- send ----------------------------------------------------------------

def _post_telemetry(payload, url=None, timeout=None):
    """POST the payload ONCE. Returns (ok, human message).

    Exactly one attempt, by design. A retry loop here would be an unattended
    resend of data the operator confirmed once — if it fails, the operator can
    look at the reason and press the button again."""
    dest = TELEMETRY_URL if url is None else url
    tmo = TELEMETRY_TIMEOUT_S if timeout is None else timeout
    try:
        body = json.dumps(payload).encode('utf-8')
    except Exception as e:
        return (False, 'could not encode report: %s' % e)
    try:
        req = _Request(dest, data=body, method='POST')
        req.add_header('Content-Type', 'application/json')
        req.add_header('User-Agent', TELEMETRY_UA)
        resp = _urlopen(req, timeout=tmo)
    except urllib.error.HTTPError as e:
        return (False, 'rejected: HTTP %s' % getattr(e, 'code', '?'))
    except urllib.error.URLError as e:
        return (False, 'could not reach the server: %s'
                % (getattr(e, 'reason', None) or e))
    except Exception as e:
        return (False, 'send failed: %s' % e)
    code = None
    try:
        code = resp.getcode()
        resp.read(4096)
    except Exception:
        pass
    finally:
        try:
            resp.close()
        except Exception:
            pass
    try:
        if code is not None and not (200 <= int(code) < 300):
            return (False, 'rejected: HTTP %s' % code)
    except Exception:
        pass
    return (True, 'report sent — thank you')


def _send_telemetry_async(payload, holder, url=None, diag_base=None):
    """Run one _post_telemetry on a short-lived daemon thread.

    The render loop must not block for up to 15 s at 10 FPS. The thread only
    ever writes into `holder`, and sets 'done' LAST so the loop can poll a
    single key without a lock."""
    def _worker():
        try:
            # Off the render thread, so this may take as long as it needs.
            if diag_base is not None and payload.get('server') is None:
                payload['server'] = _fetch_server_diagnostics(diag_base)
            ok, msg = _post_telemetry(payload, url=url)
        except Exception as e:          # belt and braces; must never escape
            ok, msg = (False, 'send failed: %s' % e)
        holder['ok'] = ok
        holder['msg'] = msg
        holder['done'] = True
        if holder.get('released'):
            # The loop has stopped listening: _report_poll's watchdog already
            # journalled this send as released and told the operator to try
            # again. Nothing on screen can change now, but the journal must
            # not be left saying a report that DID arrive never went — that
            # is exactly the question it is read to answer.
            _log('[report] released send finished late: %s'
                 % ('sent' if ok else 'NOT sent: %s' % msg))

    t = threading.Thread(target=_worker, name='hamclock-report', daemon=True)
    t.start()
    return t


# ---- confirm-before-send UI ----------------------------------------------

def _new_report_state():
    """All report UI state, allocated once outside the render loop."""
    return {
        'stage': 'idle',        # idle -> confirm -> sending -> idle
        'payload': None,
        'lines': None,
        'regions': {},
        'result': None,
        # Set by the render loop once the confirm box has actually been
        # presented. _report_confirm refuses to send until it is True, so a
        # 'T' and a 'Y' arriving in the SAME 100 ms event batch cannot send a
        # report the operator was never shown.
        'shown': False,
        'notice': '',
        'notice_color': 'accent',
        'notice_until': 0.0,
        # When the current send was handed to the worker, so _report_poll can
        # tell a slow send from a wedged one. 0.0 whenever stage != 'sending'.
        'sending_since': 0.0,
    }


def _fmt_uptime(secs):
    try:
        secs = int(secs)
    except Exception:
        return '?'
    if secs < 3600:
        return '%dm' % (secs // 60)
    if secs < 86400:
        return '%dh %dm' % (secs // 3600, (secs % 3600) // 60)
    return '%dd %dh' % (secs // 86400, (secs % 86400) // 3600)


def _join_dash(*parts):
    return ' - '.join(str(p) for p in parts if p not in (None, '', '--'))


def _clock_sync_phrase(host):
    """The report's clock fields in words, for the confirm box: when time
    sync last adjusted the clock (host.ntp_last_sync_age_s / ntp_synced) and
    how far the clock has been stepped while the dashboard ran
    (host.clock_step_s). Never raises."""
    try:
        age = host.get('ntp_last_sync_age_s')
        synced = host.get('ntp_synced')
        step = host.get('clock_step_s')
        parts = []
        if isinstance(age, (int, float)) and not isinstance(age, bool):
            parts.append('time sync %s ago' % _fmt_age(age) if age >= 0
                         else 'stepped back since its last time sync')
        elif synced is False:
            parts.append('time sync running, not synced yet')
        else:
            # Both fields are read from timesyncd's files, so all this can
            # say is that timesyncd is not running. A Pi that keeps time with
            # chrony or ntpd (Debian removes timesyncd when either is
            # installed) is synced without these fields ever showing it.
            parts.append('timesyncd not running, sync status unknown')
        if (isinstance(step, (int, float)) and not isinstance(step, bool)
                and step):
            parts.append('stepped %+.1f s while running' % step)
        return _join_dash(*parts)
    except Exception:
        return '(unknown)'


def _report_confirm_lines(payload, callsign=''):
    """The plain-language inventory shown before anything is sent.

    Returns [(text, theme-colour-key)]. Built once when the dialog opens, so
    the overlay redraw allocates nothing."""
    p = payload or {}
    host = p.get('host') or {}
    disp = p.get('display') or {}
    ver = p.get('versions') or {}
    perf = p.get('perf') or {}
    fm = perf.get('frame_ms') or {}
    shot = p.get('screenshot_png_b64')

    mem = host.get('mem_total_kb')
    mem_s = ('%d MB' % (mem // 1024)) if isinstance(mem, int) else None
    frames = ('p50 %s / p90 %s / p99 %s ms  (n=%s)'
              % (fm.get('p50'), fm.get('p90'), fm.get('p99'), fm.get('n')))
    fp = perf.get('boot_to_first_paint_s')
    depth = disp.get('bitsize')
    shot_kb = (len(shot) * 3) // 4096 if shot else 0
    try:
        size_s = '%sx%s' % (disp['size'][0], disp['size'][1])
    except Exception:
        size_s = None

    L = []
    L.append(('Send a one-off diagnostics report to the HamClock project?',
              'fg'))
    L.append(('Destination:  ' + TELEMETRY_URL, 'accent'))
    L.append(('', 'fg'))
    L.append(('THIS IS EVERYTHING THAT LEAVES YOUR PI:', 'bright'))
    L.append(('  Report id   %s' % (p.get('device_id') or '(none)'), 'label'))
    L.append(('              random, made up on this Pi — not your callsign, '
              'MAC or serial', 'muted'))
    L.append(('  Hardware    %s' % (_join_dash(
        host.get('model'), host.get('cpu'),
        ('%s core' % host.get('cores')) if host.get('cores') else None,
        mem_s) or '(unknown)'), 'label'))
    L.append(('  System      %s' % (_join_dash(
        host.get('os'), 'kernel %s' % host.get('kernel')
        if host.get('kernel') else None,
        'Python %s' % host.get('python') if host.get('python') else None,
        'up %s' % _fmt_uptime(host.get('uptime_s'))
        if host.get('uptime_s') is not None else None) or '(unknown)'),
        'label'))
    L.append(('  Clock       %s' % _clock_sync_phrase(host), 'label'))
    L.append(('  Display     %s' % (_join_dash(
        'SDL %s' % disp.get('sdl_driver') if disp.get('sdl_driver') else None,
        '%s-bit colour' % depth if depth else None,
        size_s,
        'fullscreen' if disp.get('fullscreen') else None) or '(unknown)'),
        'label'))
    L.append(('  Versions    %s' % (_join_dash(
        'pygame %s' % ver.get('pygame') if ver.get('pygame') else None,
        'SDL %s' % ver.get('sdl') if ver.get('sdl') else None,
        'cairosvg %s' % ver.get('cairosvg') if ver.get('cairosvg')
        else 'no cairosvg',
        'cpulimit installed' if ver.get('cpulimit')
        else 'no cpulimit') or '(unknown)'), 'label'))
    L.append(('  Speed       frame %s%s' % (
        frames,
        (' - first paint %ss' % fp) if fp else ''), 'label'))
    L.append(('  Server      this Pi\'s own %s (feed + cache health)'
              % SERVER_DIAG_PATH, 'label'))
    if shot:
        L.append(('  Screenshot  ~%d KB PNG of the screen behind this box'
                  % shot_kb, 'label'))
        L.append(('', 'fg'))
        L.append(('THAT SCREENSHOT SHOWS YOUR CALLSIGN%s IN THE HEADER, SO'
                  % ((' (%s)' % callsign) if callsign else ''), 'poor'))
        L.append(('THIS REPORT IS NOT ANONYMOUS. Cancel if that is not OK.',
                  'poor'))
    else:
        L.append(('  Screenshot  none — could not be captured, nothing '
                  'attached', 'label'))
    L.append(('', 'fg'))
    L.append(('NOT sent: passwords, tokens, Wi-Fi names or keys, SSH keys, '
              'and no', 'good'))
    L.append(('file contents beyond the diagnostics listed above.', 'good'))
    L.append(('Nothing has been sent yet, and nothing ever is without this '
              'box.', 'good'))
    return L


def _report_overlay_rect(screen_size, lines=None, fonts=None):
    """Where the confirm box goes.

    Sized to its content when the lines and fonts are known — a box padded out
    to 92% of a 450 px screen with 200 px of empty violet under the text reads
    as a broken dialog, and it hides more of the dashboard than it needs to.
    Falls back to the maximum when called without them (tests, and the
    display.update rect on the frame the box closes)."""
    try:
        sw, sh = screen_size
    except Exception:
        return None
    w = max(240, min(sw - 12, int(sw * 0.95)))
    h = max(140, min(sh - 12, int(sh * 0.92)))
    if lines is not None and fonts is not None:
        try:
            title_f = fonts.get('panel') or fonts.get('small') or fonts['label']
            body_f = fonts.get('small') or fonts.get('label') or title_f
            need = (6 + title_f.get_height() + 4
                    + len(lines) * (body_f.get_height() + 1)
                    + (body_f.get_height() + 8) + 12 + 6)
            h = max(140, min(h, need))
        except Exception:
            pass
    return pygame.Rect((sw - w) // 2, (sh - h) // 2, w, h)


def _draw_confirm_overlay(screen, rect, title, lines, fonts, theme,
                          confirm_label, cancel_label,
                          confirm_key='send', cancel_key='cancel'):
    """Draw a modal confirm box. Returns {confirm_key: Rect, cancel_key: Rect}.

    Shared by the diagnostics report and the updater, which ask the same
    question in the same shape: here is exactly what will happen, say yes or
    no, and nothing happens until you do.

    Opaque (no per-pixel-alpha scrim): compositing a translucent full-screen
    surface would allocate 1.3 MB every frame the box is up, on a box that has
    512 MB and one core."""
    regions = {}
    if rect is None or rect.w <= 0 or rect.h <= 0:
        return regions
    pygame.draw.rect(screen, theme['card'], rect)
    pygame.draw.rect(screen, theme['accent'], rect, 2)
    title_f = fonts.get('panel') or fonts.get('small') or fonts['label']
    body_f = fonts.get('small') or fonts.get('label') or title_f
    x = rect.x + 10
    max_w = rect.w - 20
    if max_w <= 0:
        return regions
    y = rect.y + 6
    _blit_fit(screen, title_f, title, theme['bright'], x, y, max_w)
    y += title_f.get_height() + 4
    pitch = body_f.get_height() + 1
    btn_h = body_f.get_height() + 8
    body_bottom = rect.bottom - btn_h - 12
    for text, ckey in (lines or ()):
        if y + body_f.get_height() > body_bottom:
            break
        if text:
            _blit_fit(screen, body_f, text,
                      theme.get(ckey, theme['fg']), x, y, max_w)
        y += pitch
    sw_ = body_f.size(confirm_label)[0] + 14
    cw_ = body_f.size(cancel_label)[0] + 14
    by = rect.bottom - btn_h - 6
    sx = rect.x + 12
    cx = sx + sw_ + 14
    if by > y - pitch and cx + cw_ <= rect.right - 12 and by >= rect.y:
        for bx, bw, col, lab, name in (
                (sx, sw_, theme['good'], confirm_label, confirm_key),
                (cx, cw_, theme['poor'], cancel_label, cancel_key)):
            br = pygame.Rect(bx, by, bw, btn_h)
            pygame.draw.rect(screen, theme['border'], br)
            pygame.draw.rect(screen, col, br, 1)
            _blit_fit(screen, body_f, lab, col, br.x + 7, br.y + 4, br.w - 14)
            regions[name] = br
    return regions


def draw_report_overlay(screen, rect, lines, fonts, theme):
    """The confirm-before-send box. Returns {'send': Rect, 'cancel': Rect}."""
    return _draw_confirm_overlay(
        screen, rect, 'SEND DIAGNOSTICS REPORT?', lines, fonts, theme,
        '[Y] SEND IT ONCE', '[N] CANCEL')


def draw_update_overlay(screen, rect, lines, fonts, theme):
    """The confirm-before-update box. Returns {'install': Rect,
    'cancel': Rect}."""
    return _draw_confirm_overlay(
        screen, rect, 'INSTALL THIS UPDATE?', lines, fonts, theme,
        '[Y] INSTALL IT NOW', '[N] NOT NOW',
        confirm_key='install', cancel_key='cancel')


def _set_notice(state, text, color='accent', ttl=None, now=None):
    """Post a message to the status bar's notice line.

    The report state owns that line; the updater and the settings wizard post
    through the same three keys rather than growing a third source the bar
    would have to arbitrate between."""
    state['notice'] = text
    state['notice_color'] = color
    state['notice_until'] = ((time.time() if now is None else now)
                             + (REPORT_NOTICE_TTL_S if ttl is None else ttl))


def _report_notice(state, text, color='accent', now=None):
    _set_notice(state, text, color, REPORT_NOTICE_TTL_S, now)


def _report_notice_text(state, now):
    """The status-bar message, or None once it has aged out.

    Exception: while a send is actually in flight the message stays up for as
    long as that takes. The 10 s TTL used to expire it mid-send, so the bar
    went back to looking idle while the button was still refusing presses —
    the display said nothing was happening at the one moment something was."""
    if state.get('stage') == 'sending' and state.get('notice'):
        return state['notice']
    if state.get('notice') and now < state.get('notice_until', 0.0):
        return state['notice']
    return None


def _report_open(state, screen, data, fonts, settings, callsign='',
                 settings_path=None):
    """Arm the confirm dialog. Builds the payload; SENDS NOTHING.

    The screenshot is taken from `screen` as it stands right now — i.e. the
    dashboard frame the operator was looking at when they pressed the button,
    before any overlay pixels exist — so the report shows the real display,
    not this dialog."""
    if state.get('stage') != 'idle':
        return False
    try:
        payload = _collect_telemetry(screen, data, fonts, settings=settings,
                                     settings_path=settings_path,
                                     defer_server=True)
        lines = _report_confirm_lines(payload, callsign)
    except Exception as e:
        print('[report] could not build the report: %s' % e, file=sys.stderr)
        _report_notice(state, 'report failed: %s' % e, 'poor')
        return False
    state['payload'] = payload
    # Carried for the sender thread: _report_confirm has no `data` in scope,
    # and the server diagnostics are deliberately fetched there rather than
    # here so the confirm dialog does not stall the render loop.
    try:
        state['diag_base'] = getattr(data, 'server_url', None)
    except Exception:
        state['diag_base'] = None
    state['lines'] = lines
    state['regions'] = {}
    state['shown'] = False
    state['stage'] = 'confirm'
    state['notice'] = ''
    return True


def _report_cancel(state):
    """Dismiss without sending. Drops the payload (and its screenshot)."""
    if state.get('stage') != 'confirm':
        return False
    state['stage'] = 'idle'
    state['payload'] = None
    state['lines'] = None
    state['regions'] = {}
    state['shown'] = False
    _report_notice(state, 'report cancelled — nothing was sent', 'label')
    return True


def _report_confirm(state, url=None):
    """The ONLY path from a built payload to the network.

    Reachable exactly one way: the operator opened the dialog, the dialog was
    put on screen, and they then explicitly confirmed it. Never called on a
    timer, at boot, or on retry."""
    if state.get('stage') != 'confirm' or state.get('payload') is None:
        return False
    if not state.get('shown'):
        # The box has not been presented yet — this frame's events arrived
        # before it was drawn. Refuse: consent requires having seen it.
        return False
    holder = {'done': False, 'ok': False, 'msg': ''}
    state['result'] = holder
    payload = state['payload']
    # Sized here, while the loop still holds the only reference it will ever
    # have: the worker mutates payload['server'] in place, so asking after the
    # thread starts would be a race. That block is therefore NOT in this
    # count, which is why the log line says so.
    #
    # This is a second serialization of ~100 KB on the render thread. Measured
    # at 0.40 ms on x86 for a 100 KB payload; at the ~30x this file's MUF
    # decode shows between x86 and the ARMv6, ~12 ms against a 100 ms frame —
    # affordable because it happens once, on the single frame the operator
    # pressed Y, and never again.
    try:
        sent_bytes = len(json.dumps(payload).encode('utf-8'))
    except Exception:
        sent_bytes = -1
    # Drop the loop's reference now: the worker holds the only one, so the
    # ~130 KB payload is freed the moment the POST finishes.
    state['payload'] = None
    state['lines'] = None
    state['regions'] = {}
    state['shown'] = False
    state['stage'] = 'sending'
    state['sending_since'] = time.time()
    _report_notice(state, 'sending report…', 'accent')
    _log('[report] send started: %d B payload, server diagnostics not yet '
         'attached' % sent_bytes)
    _send_telemetry_async(payload, holder, url=url,
                          diag_base=state.get('diag_base'))
    return True


def _report_poll(state, now=None):
    """Pick up the worker's result. True when the status bar must redraw.

    Also the watchdog. The worker setting holder['done'] is the only thing
    that ends a send, and it can fail to happen: its timeouts are socket
    timeouts, and getaddrinfo() runs before any of them, so a resolver that
    answers nothing pins the thread indefinitely. That left the button dead
    until restart with nothing on screen to say so. After
    REPORT_SEND_WATCHDOG_S we stop waiting and hand the button back."""
    if state.get('stage') != 'sending':
        return False
    now = time.time() if now is None else now
    holder = state.get('result')
    if not holder or not holder.get('done'):
        started = state.get('sending_since') or 0.0
        if started and now < started:
            # The Pi 1 has no RTC and NTP steps its clock. Measured from a
            # start time that is now in the future, a backwards step would add
            # its whole size to the watchdog — the dead button again, for as
            # long as the step. Count from here instead. A forward step can
            # only fire the watchdog early, which costs at most a resend.
            state['sending_since'] = started = now
        if started and now - started >= REPORT_SEND_WATCHDOG_S:
            # The thread may well still be alive inside getaddrinfo(), and we
            # leave it there deliberately: Python cannot kill a thread, and
            # joining it is precisely the wait we are refusing to do. It is a
            # daemon, it holds one payload and a holder only it still reads,
            # and it never retries — so the entire cost of handing the button
            # back is one stranded thread and its ~130 KB until the process
            # exits. Marked so that, if it does finish, it journals the
            # outcome nobody is polling for.
            if holder is not None:
                holder['released'] = True
            state['result'] = None
            state['stage'] = 'idle'
            state['sending_since'] = 0.0
            _log('[report] watchdog released a wedged send after %.0f s'
                 % (now - started))
            _report_notice(state, 'report timed out — press T to try again',
                           'poor', now=now)
            return True
        return False
    state['result'] = None
    state['stage'] = 'idle'
    state['sending_since'] = 0.0
    if holder.get('ok'):
        _report_notice(state, holder.get('msg') or 'report sent', 'good',
                       now=now)
        _log('[report] sent')
    else:
        reason = holder.get('msg') or 'unknown error'
        _report_notice(state, 'report NOT sent: %s' % reason, 'poor', now=now)
        _log('[report] NOT sent: %s' % reason)
    return True


# ---- The UPDATE button ----
#
# hamclock-update-check.timer runs --check once a day at 07:00 and leaves its
# verdict in /run/hamclock-lite/update-status.json. All this side does is read
# that file, offer a button when it says an update exists, and — on an explicit
# confirm — create /run/hamclock-lite/update.request. Root does the rest and
# re-derives everything (manifest, digest, install, health check, rollback)
# for itself.

# The status file changes at most once a day at rest, so 30 s is already an
# extravagant polling rate; it exists so a status written while the operator
# is standing at the screen shows up without a reboot.
UPDATE_POLL_S = 30.0
# ...except while an update is actually running, when the file is rewritten
# every few seconds and the operator is watching a progress line.
UPDATE_APPLY_POLL_S = 5.0

# How long an update message stays on the status bar. Terminal outcomes get a
# minute; anything still in flight (or a broken install) stays until it is
# superseded, because it is the most important thing on the display.
UPDATE_NOTICE_TTL_S = 60.0
UPDATE_PROGRESS_TTL_S = 3600.0

_UPDATE_BUSY_STATES = ('applying', 'rollback', 'rebooting')
_UPDATE_DONE_STATES = ('updated', 'rolled_back', 'broken', 'error', 'current')

# A `detail` long enough to push the version out of the status bar defeats the
# point of showing it.
_UPDATE_DETAIL_MAX = 64


def _new_update_state():
    """All updater UI state, allocated once outside the render loop."""
    return {
        'stage': 'idle',      # idle -> confirm -> requested -> idle
        'status': None,       # last parse of update-status.json, or None
        'next_poll': 0.0,
        'lines': None,
        'regions': {},
        # Same consent interlock the report dialog uses: the confirm is only
        # honoured once the box has actually been put on screen, so a 'U' and
        # a 'Y' arriving in one 100 ms event batch cannot request an update
        # the operator was never shown.
        'shown': False,
        'button': None,       # cached status-bar label, or None
        'notice': '',
        'notice_color': 'accent',
        'notice_until': 0.0,
    }


def _update_detail(status):
    d = (status or {}).get('detail')
    return d[:_UPDATE_DETAIL_MAX] if isinstance(d, str) else ''


def _update_button_label(state):
    """The status-bar chip's text, or None when there is nothing to offer.

    Only 'available' produces a button. 'current', 'error', a mid-apply state
    and a missing status file all mean there is nothing to press."""
    st = state.get('status') or {}
    if state.get('stage') != 'idle' or st.get('state') != 'available':
        return None
    ver = st.get('available')
    if isinstance(ver, str) and ver:
        return 'UPDATE %s [U]' % ver
    return 'UPDATE [U]'


def _update_refresh_button(state):
    state['button'] = _update_button_label(state)
    return state['button']


def _update_progress_notice(state, now=None):
    """Translate the root side's state machine into one line of English."""
    st = state.get('status') or {}
    s = st.get('state')
    detail = _update_detail(st)
    avail = st.get('available') or ''
    inst = st.get('installed') or ''
    if s == 'applying':
        _set_notice(state, 'installing %s… %s' % (avail, detail),
                    'accent', UPDATE_PROGRESS_TTL_S, now)
    elif s == 'rollback':
        _set_notice(state, 'update failed — rolling back to %s: %s'
                    % (inst, detail), 'fair', UPDATE_PROGRESS_TTL_S, now)
    elif s == 'rebooting':
        _set_notice(state, 'update installed — rebooting (%s)' % detail,
                    'accent', UPDATE_PROGRESS_TTL_S, now)
    elif s == 'updated':
        _set_notice(state, 'updated to %s — %s' % (inst or avail, detail),
                    'good', UPDATE_NOTICE_TTL_S, now)
    elif s == 'rolled_back':
        _set_notice(state, 'update failed; rolled back to %s — %s'
                    % (inst, detail), 'poor', UPDATE_NOTICE_TTL_S, now)
    elif s == 'broken':
        # Update AND rollback both failed. This one stays up.
        _set_notice(state, 'UPDATE BROKEN — %s' % detail,
                    'poor', UPDATE_PROGRESS_TTL_S, now)
    elif s == 'error':
        _set_notice(state, 'update check failed: %s' % detail,
                    'poor', UPDATE_NOTICE_TTL_S, now)
    if s in _UPDATE_DONE_STATES:
        # Root is finished with us either way; re-arm the button logic.
        state['stage'] = 'idle'


def _update_poll(state, now=None, run_dir=None):
    """Re-read the status file on the slow cadence.

    Returns True when the status bar must redraw. A missing file is the normal
    case and is not an error, is not logged, and does not raise."""
    now = time.time() if now is None else now
    if now < state.get('next_poll', 0.0):
        return False
    new = read_update_status(run_dir)
    old = state.get('status')
    changed = new != old
    state['status'] = new
    if changed and (new or {}).get('state') != (old or {}).get('state'):
        _update_progress_notice(state, now)
    # Scheduled from what we just read, not from what we knew a moment ago:
    # the first poll after boot finds whatever the file already says, and an
    # update running right then must not be watched at the once-a-day rate.
    busy = (state.get('stage') == 'requested'
            or (new or {}).get('state') in _UPDATE_BUSY_STATES)
    state['next_poll'] = now + (UPDATE_APPLY_POLL_S if busy else UPDATE_POLL_S)
    if not changed:
        return False
    _update_refresh_button(state)
    return True


def _update_confirm_lines(status):
    """Exactly what confirming will do, in the order it will happen.

    Everything here is a claim about hamclock-update.sh's behaviour, so it
    stays honest about the two things an operator most needs to know before
    pressing yes on a kiosk: the display goes away for a while, and it may
    reboot."""
    st = status or {}
    inst = st.get('installed') or '(unknown)'
    avail = st.get('available') or '(unknown)'
    L = []
    L.append(('Install HamClock Lite %s on this Pi?' % avail, 'fg'))
    L.append(('', 'fg'))
    L.append(('  Installed now   %s' % inst, 'label'))
    L.append(('  Would install   %s' % avail, 'accent'))
    L.append(('', 'fg'))
    L.append(('IF YOU CONFIRM, THE PI WILL:', 'bright'))
    L.append(('  1. download the installer over https and check it against',
              'label'))
    L.append(('     the published SHA-256 before running any part of it', 'label'))
    L.append(('  2. back up the current install, then replace it', 'label'))
    L.append(('  3. restart the HamClock services — THIS DISPLAY WILL GO',
              'label'))
    L.append(('     BLANK for a minute or two and come back on its own', 'label'))
    L.append(('  4. REBOOT ITSELF if the boot configuration changed', 'fair'))
    L.append(('', 'fg'))
    L.append(('If the new version fails its health check, the Pi puts %s'
              % inst, 'good'))
    L.append(('back automatically — you do not have to be here for that.',
              'good'))
    L.append(('', 'fg'))
    L.append(('Nothing is downloaded or installed unless you confirm here.',
              'good'))
    return L


def _update_open(state):
    """Arm the confirm box. Downloads nothing and requests nothing."""
    if state.get('stage') != 'idle':
        return False
    st = state.get('status') or {}
    if st.get('state') != 'available':
        _set_notice(state, 'no update is available', 'label', 10.0)
        return False
    state['lines'] = _update_confirm_lines(st)
    state['regions'] = {}
    state['shown'] = False
    state['stage'] = 'confirm'
    state['notice'] = ''
    _update_refresh_button(state)
    return True


def _update_cancel(state):
    """Dismiss without asking for anything."""
    if state.get('stage') != 'confirm':
        return False
    state['stage'] = 'idle'
    state['lines'] = None
    state['regions'] = {}
    state['shown'] = False
    _set_notice(state, 'update postponed — nothing was installed',
                'label', 10.0)
    _update_refresh_button(state)
    return True


def _update_confirm(state, run_dir=None):
    """The ONLY path to /run/hamclock-lite/update.request.

    And creating that empty file is the ONLY thing that happens here. No
    download, no digest check, no unpack, no install, no service restart, no
    reboot — a root-owned path unit sees the file and hands all of that to
    hamclock-update.sh, which re-derives what to install and verifies it
    itself. This side cannot choose what gets installed, only ask that
    something be."""
    if state.get('stage') != 'confirm':
        return False
    if not state.get('shown'):
        # This frame's events arrived before the box was drawn. Consent
        # requires having seen it.
        return False
    state['lines'] = None
    state['regions'] = {}
    state['shown'] = False
    if request_update(run_dir):
        state['stage'] = 'requested'
        _set_notice(state, 'update requested — the Pi is installing it',
                    'accent', UPDATE_PROGRESS_TTL_S)
    else:
        state['stage'] = 'idle'
        _set_notice(state, 'could not ask for the update — no %s' % RUN_DIR,
                    'poor')
    state['next_poll'] = 0.0   # show progress on the very next frame
    _update_refresh_button(state)
    return True


def _update_notice_text(state, now):
    """The status-bar message, or None once it has aged out."""
    if state.get('notice') and now < state.get('notice_until', 0.0):
        return state['notice']
    return None


# ---- --inject-events debug flag (Phase 1 verification harness) ----
# Gated by HAMCLOCK_DEBUG=1 so production never accepts injected events.
# Reads a JSON list of {"type": "MOUSEBUTTONDOWN"|"KEYDOWN"|"QUIT", ...}
# dicts and yields one per frame via _inject_event_iter().

_KEY_NAME_MAP = {
    'q': pygame.K_q,
    'escape': pygame.K_ESCAPE,
    'return': pygame.K_RETURN,
    'tab': pygame.K_TAB,
    'space': pygame.K_SPACE,
    'left': pygame.K_LEFT,
    'right': pygame.K_RIGHT,
    'up': pygame.K_UP,
    'down': pygame.K_DOWN,
}


def _parse_args(argv):
    """Parse CLI args. --inject-events requires HAMCLOCK_DEBUG=1 in env."""
    p = argparse.ArgumentParser(prog='hamclock_pygame')
    p.add_argument('--inject-events', default=None,
                   help='debug builds only: JSON event list to replay')
    args = p.parse_args(argv)
    if args.inject_events is not None and os.environ.get('HAMCLOCK_DEBUG') != '1':
        p.error('--inject-events is debug builds only '
                '(set HAMCLOCK_DEBUG=1 to enable)')
    return args


def _load_injected_events(path):
    """Load a JSON list of event dicts and convert to pygame.event.Event."""
    with open(path, 'r') as f:
        raw = json.load(f)
    out = []
    for d in raw:
        t = d.get('type')
        if t == 'MOUSEBUTTONDOWN':
            out.append(pygame.event.Event(
                pygame.MOUSEBUTTONDOWN,
                pos=tuple(d.get('pos', (0, 0))),
                button=int(d.get('button', 1))))
        elif t == 'MOUSEBUTTONUP':
            out.append(pygame.event.Event(
                pygame.MOUSEBUTTONUP,
                pos=tuple(d.get('pos', (0, 0))),
                button=int(d.get('button', 1))))
        elif t == 'KEYDOWN':
            key = d.get('key', '')
            kc = _KEY_NAME_MAP.get(str(key).lower(),
                                   getattr(pygame, 'K_' + str(key).lower(), 0))
            out.append(pygame.event.Event(pygame.KEYDOWN, key=kc))
        elif t == 'QUIT':
            out.append(pygame.event.Event(pygame.QUIT))
    return out


def _inject_event_iter(events):
    """Yield [event] one frame at a time, then [] forever."""
    for ev in events:
        yield [ev]
    while True:
        yield []


def _render_recovering_overlay(screen, fonts, theme):
    """Degraded-window display: fill with theme bg + centered RECOVERING
    label so the user never sees the bare console or a stuck partial
    frame while the render loop retries."""
    try:
        screen.fill(theme.get("bg", (0, 0, 0)))
        sw, sh = screen.get_size()
        font = (fonts.get("title")
                or fonts.get("panel")
                or next(iter(fonts.values())))
        text = "RECOVERING…"
        fg = theme.get("fg", (220, 230, 240))
        # Compute approx text width to center via _blit_text (which uses the glyph cache).
        try:
            sample = font.render(text, True, fg)
            tw, th = sample.get_size()
        except Exception:
            tw, th = 200, 30
        x = (sw - tw) // 2
        y = (sh - th) // 2
        _blit_text(screen, font, text, fg, x, y)
        import pygame as _pg
        _pg.display.flip()
    except Exception:
        pass


#: Ceiling on how many pixels we will render per frame. Measured: the draw
#: cost of the text-heavy panels scales SUB-linearly with area (2.70x the
#: pixels costs 2.03x the time, because most of it is cached-glyph blitting
#: rather than fills). A Pi 1B reporting a 68 ms p99 at 800x600 therefore lands
#: near 140 ms at 1440x900 — one slow frame per data refresh, roughly once a
#: minute, while the once-a-second clock path stays at 0.19 ms. That is a good
#: trade for a display read across a room. A 4K panel would be 17x the pixels
#: and is not, hence the cap: above it we fall back to the largest mode that
#: keeps the panel's own aspect ratio.
DISPLAY_PIXEL_BUDGET = 2_200_000        # ~1920x1080

#: Tolerance when deciding whether a mode "matches" the panel's shape.
_ASPECT_TOL = 0.03


def _choose_display_mode(native, modes, budget=DISPLAY_PIXEL_BUDGET,
                         requested=None):
    """Pick the framebuffer to render into.

    Native is strongly preferred: rendering at the panel's own resolution means
    NO scaling at all. The alternative is what this Pi was doing — asking for
    720x450, having KMS snap it to the nearest real mode (800x600), and letting
    the panel stretch that 4:3 image across a 16:10 1440x900 screen at a
    fractional 1.8x. Every source pixel then lands on 1.8 destination pixels,
    which is why the text looked chewed no matter how the fonts were tuned;
    antialiasing cannot rescue a non-integer upscale.

    `requested` ("1280x800") wins if it is offered. Otherwise native, if it
    fits the budget. Otherwise the largest same-shape mode that does — a
    smaller mode with the right aspect still scales, but at least it does not
    distort, and an integer fraction of native scales cleanly.

    Returns (w, h), or None to mean "let SDL decide" when we know nothing.
    """
    def ok(m):
        try:
            return int(m[0]) > 0 and int(m[1]) > 0
        except Exception:
            return False

    cands = [(int(w), int(h)) for (w, h) in (modes or []) if ok((w, h))]

    if requested:
        try:
            rw, rh = (int(v) for v in str(requested).lower().split('x'))
            if rw > 0 and rh > 0 and (not cands or (rw, rh) in cands):
                return (rw, rh)
        except Exception:
            pass

    if not ok(native or (0, 0)):
        return None
    nw, nh = int(native[0]), int(native[1])
    if nw * nh <= budget:
        return (nw, nh)

    target = nw / float(nh)
    same_shape = [m for m in cands
                  if abs(m[0] / float(m[1]) - target) <= _ASPECT_TOL
                  and m[0] * m[1] <= budget]
    if same_shape:
        return max(same_shape, key=lambda m: m[0] * m[1])
    under = [m for m in cands if m[0] * m[1] <= budget]
    if under:
        return max(under, key=lambda m: m[0] * m[1])
    return (nw, nh)


def _init_display(requested_mode=None):
    """SDL driver ladder. Bookworm SDL2 may lack fbcon (Phase 0 risk).
    Try fbcon -> kmsdrm -> x11 -> dummy; honor a pre-set SDL_VIDEODRIVER
    first if it's in the ladder. Logs every attempt to stderr so
    journalctl captures the actual reason on the Pi."""
    import pygame
    preset = os.environ.get('SDL_VIDEODRIVER')
    ladder = ['fbcon', 'kmsdrm', 'x11', 'dummy']
    if preset:
        ladder = [preset] + [d for d in ladder if d != preset]
    os.environ.setdefault('SDL_FBDEV', '/dev/fb0')
    pygame.init()
    last_err = None
    for drv in ladder:
        os.environ['SDL_VIDEODRIVER'] = drv
        try:
            pygame.display.quit()
        except Exception:
            pass
        try:
            pygame.display.init()
            # Ask the driver what the panel actually is, rather than asking for
            # a size no connector offers and letting it snap to the nearest.
            native, modes = None, []
            try:
                info = pygame.display.Info()
                if info.current_w > 0 and info.current_h > 0:
                    native = (info.current_w, info.current_h)
            except Exception:
                pass
            try:
                listed = pygame.display.list_modes()
                if listed and listed != -1:
                    modes = list(listed)
            except Exception:
                pass
            want = _choose_display_mode(native, modes,
                                        requested=requested_mode)
            if want is None:
                want = (SCREEN_W, SCREEN_H)
            scr = pygame.display.set_mode(want, pygame.FULLSCREEN)
            print('[display] SDL driver=%s native=%s asked=%s got=%s modes=%d'
                  % (drv, native, want, scr.get_size(), len(modes)),
                  file=sys.stderr)
            return scr
        except Exception as e:
            print('[display] %s failed: %s' % (drv, e), file=sys.stderr)
            last_err = e
    raise RuntimeError(
        'No SDL video driver succeeded; last error: %s' % last_err)


def main(argv=None):
    # Use parse_known_args so stray runner args (e.g. pytest) don't kill us
    # when a caller invokes main() directly without scrubbing sys.argv.
    raw_argv = sys.argv[1:] if argv is None else argv
    args, _unknown = _parse_args_known(raw_argv)
    injected_iter = None
    if args.inject_events:
        injected_iter = _inject_event_iter(
            _load_injected_events(args.inject_events))

    # Tier-1a perf: relax the gen-0 GC threshold from the default 700 to
    # 50000 so short-lived per-frame allocations don't trigger a sweep mid
    # render. We still collect gen-1/gen-2 normally so long-lived churn is
    # cleaned. The Pi 1's 256 MB RAM tolerates this comfortably given our
    # working set is dominated by SDL surfaces, not Python objects.
    gc.set_threshold(50_000, 10, 10)

    # Read the display override before initialising, but do NOT go through
    # DEFAULT_SETTINGS: load_settings is contractually required to return
    # exactly its four keys on a fresh install (the wizard, --setup-cli and the
    # settings tests all round-trip that shape). An absent key just means
    # "choose for me", which is the default behaviour anyway.
    _mode_pref = None
    try:
        _mode_pref = (load_settings(SETTINGS_PATH) or {}).get('display_mode')
    except Exception:
        _mode_pref = None
    if _mode_pref in ('', 'auto', 'native'):
        _mode_pref = None

    screen = _init_display(requested_mode=_mode_pref)
    pygame.display.set_caption('HamClock Lite')
    try:
        pygame.mouse.set_visible(True)
    except Exception:
        pass

    fonts = _make_fonts()

    # ---- Phase 4: first-boot wizard ----
    settings = load_settings(SETTINGS_PATH)
    need_wizard = not os.path.exists(SETTINGS_PATH)
    if need_wizard:
        # Wizard always renders in kstate (user hasn't picked yet).
        wiz_theme = THEMES["kstate"] if "THEMES" in globals() else {
            "bg": (42, 20, 80), "card": (58, 29, 101),
            "fg": (232, 221, 245), "muted": (146, 126, 180),
            "label": (184, 160, 216), "accent": (244, 197, 92),
            "good": (34, 197, 94), "fair": (234, 179, 8),
            "poor": (239, 68, 68),
            "band_palette": [(0, 0, 0)] * 10,
            "sdo_accent": (244, 197, 92),
        }
        settings = setup_screen(screen, fonts, wiz_theme)
        try:
            write_settings(settings, SETTINGS_PATH)
        except OSError as e:
            print("[main] could not persist settings: %s" % e,
                  file=sys.stderr)
        else:
            # Ask root to apply the NTP server. We cannot write the timesyncd
            # drop-in ourselves and must not try; hamclock-apply-settings.sh
            # re-reads settings.json and re-validates the value from scratch.
            request_settings_apply()

    theme = THEMES.get(settings.get('theme', 'kstate'), THEMES['kstate'])

    _run_render_loop(screen, fonts, theme, settings, injected_iter)


def _parse_args_known(argv):
    """parse_known_args wrapper around _parse_args' parser so that callers
    invoking main() inside a host process (e.g. pytest) don't blow up on
    arguments meant for the host."""
    p = argparse.ArgumentParser(prog='hamclock_pygame')
    p.add_argument('--inject-events', default=None,
                   help='debug builds only: JSON event list to replay')
    args, unknown = p.parse_known_args(argv)
    if args.inject_events is not None and os.environ.get('HAMCLOCK_DEBUG') != '1':
        p.error('--inject-events is debug builds only '
                '(set HAMCLOCK_DEBUG=1 to enable)')
    return args, unknown


def _reopen_setup(screen, fonts, theme, settings, settings_path=None):
    """'S' on the dashboard: re-run the wizard over the current settings.

    Before this existed the wizard ran only when settings.json was absent, so
    once a Pi was set up the operator could never change their NTP server,
    timezone or theme from the device again — the only route was an SSH
    session and a text editor, on a kiosk that may well have neither a network
    nor a keyboard-shell.

    Returns (new_settings_or_None, notice_text, notice_colour_key). None means
    nothing changed, which is also what a cancel produces."""
    path = SETTINGS_PATH if settings_path is None else settings_path
    try:
        new = setup_screen(screen, fonts, theme, initial=settings,
                           allow_cancel=True,
                           # The dashboard has been up and fetching for a
                           # while, so the clock is already whatever it is
                           # going to be; blocking ten seconds for a sync here
                           # would only stall an operator at the keyboard.
                           wait_ntp=False)
    except SystemExit:
        raise
    except Exception as e:
        print('[setup] wizard failed: %s' % e, file=sys.stderr)
        return (None, 'settings unchanged: %s' % e, 'poor')
    finally:
        try:
            pygame.mouse.set_visible(True)
        except Exception:
            pass
    if new is None:
        return (None, 'settings unchanged', 'label')
    merged = dict(settings)
    merged.update(new)
    try:
        write_settings(merged, path)
    except OSError as e:
        print('[setup] could not persist settings: %s' % e, file=sys.stderr)
        return (None, 'could not save settings: %s' % e, 'poor')
    # All we may do about the NTP server is ask. Root re-reads settings.json
    # and re-validates the value itself; nothing is passed through this call.
    if request_settings_apply():
        return (merged, 'settings saved', 'good')
    return (merged, 'settings saved (could not ask root to apply NTP)', 'fair')


def _run_render_loop(screen, fonts, theme, settings, injected_iter=None):
    """The dashboard render loop, factored out of main() so that the
    Phase-4 first-boot wizard can run beforehand and tests can patch this
    entry point to assert ordering without spinning up real rendering."""
    # Tier-1a perf: stash the {band: color} LUT on the theme so draw_dx_spots
    # and draw_band_activity don't rebuild dict(zip(...)) every frame.
    if '_band_lut' not in theme:
        theme['_band_lut'] = dict(zip(HF_BANDS, theme['band_palette']))
    data = HamClockData()
    try:
        data.start_background(data_interval=60, image_interval=900)
    except Exception as e:
        print('data start error:', e, file=sys.stderr)

    active_tab = 'drap'
    # 1.0.12: every image is decoded and fitted to its panel on a worker
    # thread (_ImagePrep); the panels below only blit what it has finished.
    image_store = _ImageStore(_new_image_prep())
    # (layout, fonts, boxes): boxes recomputed only when either changes.
    _image_boxes_for = [None, None, None]
    _image_err_last = [None]
    tab_regions = {}
    # Opt-in diagnostics: the status bar's SEND REPORT chip is hit-tested from
    # here exactly like the propagation tabs above, and the state dict is
    # allocated once, outside the loop.
    status_regions = {}
    report = _new_report_state()
    # The UPDATE chip lives in the same bar and is hit-tested the same way.
    # Its state is polled off /run/hamclock-lite/update-status.json on a slow
    # cadence — the file is written at most once a day — so the loop pays a
    # stat and a ~150-byte read every 300 frames, and nothing at all in
    # between.
    update = _new_update_state()
    # Set when a key the update box does not take has posted its hint, so the
    # overlay branch paints the status bar once. See that branch for why.
    update_hint_due = False
    tab_image_key = PROP_TAB_IMAGE_KEY
    dirty_state = {
        'prev_active_tab': None,
        'prev_second': -1,
        'prev_data_refresh': 0.0,
        'prev_image_refresh': 0.0,
        'full_flip_pending': True,
    }
    # Tier 2b: per-panel next-due-at clock. 0.0 means "draw on the very next
    # frame" so first-paint catches every panel. After each panel's draw, we
    # bump its entry by _CADENCE_S[name]. A tab change or pending full flip
    # forces all panels to redraw regardless of due time.
    _panel_due_at = {name: 0.0 for name in _CADENCE_S}
    # Fixed anchor for every panel's cadence grid. Never reassigned: the grid
    # must survive full flips, which is precisely what the previous scheme did
    # not do.
    # On a whole second, so the header's 1 s grid ticks with the clock it
    # displays: anchored at an arbitrary fraction, the seconds shown could
    # lag true time by up to a second. Integer grid points stay aligned with
    # true seconds across any later wall-clock step.
    _sched_epoch = float(math.floor(time.time()))
    # Wall time last frame, to notice the clock being stepped backwards.
    _last_now = [None]
    # The first tab advance, on the propagation panel's grid. An absolute
    # deadline rather than a countdown, so a long frame or a paused process
    # cannot make the panel drift slower than the configured interval.
    next_tab_at = _next_tab_at(_sched_epoch, _sched_epoch, TAB_CYCLE_S)
    # What the MUF map looked like the last time the panel was presented.
    _muf_last_sig = [None]

    clock = pygame.time.Clock()
    running = True
    # A transient SDL/framebuffer error (e.g. an HDMI hotplug or VT switch)
    # raising out of the loop would crash the client to the bare console.
    # Absorb such errors; if they persist, exit cleanly so the kiosk wrapper
    # restarts us with a fresh SDL context.
    consecutive_errors = 0
    while running:
        try:
            frame_t0 = _mono()
            frame_events = (next(injected_iter)
                            if injected_iter is not None
                            else pygame.event.get())
            callsign = settings.get('callsign') or os.environ.get(
                'HAMCLOCK_CALLSIGN', 'N0CALL')
            for event in frame_events:
                if event.type == pygame.QUIT:
                    running = False
                elif report['stage'] == 'confirm':
                    # The confirm box owns the keyboard while it is up: ESC
                    # and Q must dismiss the report, NOT quit the kiosk out
                    # from under an operator who is still reading it.
                    if event.type == pygame.KEYDOWN:
                        if event.key in (pygame.K_y, pygame.K_RETURN,
                                         pygame.K_KP_ENTER):
                            _report_confirm(report)
                        elif event.key in (pygame.K_n, pygame.K_ESCAPE,
                                           pygame.K_q):
                            _report_cancel(report)
                    elif event.type == pygame.MOUSEBUTTONDOWN:
                        pos = event.pos
                        send_r = report['regions'].get('send')
                        cancel_r = report['regions'].get('cancel')
                        if send_r is not None and send_r.collidepoint(pos):
                            _report_confirm(report)
                        elif (cancel_r is not None
                                and cancel_r.collidepoint(pos)):
                            _report_cancel(report)
                    if report['stage'] != 'confirm':
                        # Box just closed: repaint the dashboard under it and
                        # surface the outcome without waiting a cadence tick.
                        dirty_state['full_flip_pending'] = True
                        _panel_due_at['status'] = 0.0
                elif update['stage'] == 'confirm':
                    # Same rule as the report box: while it is up, ESC and Q
                    # answer the question in front of the operator, they do
                    # not quit the kiosk.
                    if event.type == pygame.KEYDOWN:
                        if event.key in (pygame.K_y, pygame.K_RETURN,
                                         pygame.K_KP_ENTER):
                            _update_confirm(update)
                        elif event.key in (pygame.K_n, pygame.K_ESCAPE,
                                           pygame.K_q):
                            _update_cancel(update)
                        elif event.key == pygame.K_t:
                            # T is the report key everywhere else on this
                            # display, and this arm sits AHEAD of the one that
                            # owns it, so an operator who wanted to report the
                            # update notice they were looking at got nothing
                            # at all. Answer the update with "not now" and
                            # open the report box: the two presses they would
                            # have had to make by hand, in that order.
                            _update_cancel(update)
                            _report_open(report, screen, data, fonts,
                                         settings, callsign)
                        else:
                            # Anything else used to fall off the end of this
                            # arm and vanish. Say which keys the box takes.
                            # Posted on the UPDATE channel, which every way of
                            # closing the box overwrites with its own outcome,
                            # so the hint can never outlive the box and mask
                            # the answer to what the operator chose. That is
                            # also why posting it is not enough on its own —
                            # see update_hint_due in the overlay branch.
                            _set_notice(update,
                                        'update: Y installs, N dismisses, '
                                        'T reports', 'label', 10.0)
                            update_hint_due = True
                    elif event.type == pygame.MOUSEBUTTONDOWN:
                        pos = event.pos
                        go_r = update['regions'].get('install')
                        no_r = update['regions'].get('cancel')
                        if go_r is not None and go_r.collidepoint(pos):
                            _update_confirm(update)
                        elif no_r is not None and no_r.collidepoint(pos):
                            _update_cancel(update)
                    if update['stage'] != 'confirm':
                        dirty_state['full_flip_pending'] = True
                        _panel_due_at['status'] = 0.0
                elif event.type == pygame.KEYDOWN:
                    if event.key in (pygame.K_ESCAPE, pygame.K_q):
                        running = False
                    elif event.key == pygame.K_t:
                        # Opens the confirm box only. This never sends.
                        _report_open(report, screen, data, fonts, settings,
                                     callsign)
                    elif event.key == pygame.K_u:
                        # Opens the confirm box only. This never installs.
                        # Bound as well as clickable because a kiosk is
                        # routinely run with no mouse.
                        _update_open(update)
                        _panel_due_at['status'] = 0.0
                    elif event.key == pygame.K_s:
                        # Re-open the setup wizard over the live settings.
                        new_settings, _note, _col = _reopen_setup(
                            screen, fonts, theme, settings)
                        if new_settings is not None:
                            settings = new_settings
                            _nt = THEMES.get(settings.get('theme'))
                            if _nt is not None:
                                theme = _nt
                                if '_band_lut' not in theme:
                                    theme['_band_lut'] = dict(
                                        zip(HF_BANDS, theme['band_palette']))
                        _report_notice(report, _note, _col)
                        # The wizard painted over the whole display; every
                        # panel has to come back, not just the due ones.
                        dirty_state['full_flip_pending'] = True
                        for _name in _panel_due_at:
                            _panel_due_at[_name] = 0.0
                elif event.type == pygame.MOUSEBUTTONDOWN:
                    pos = event.pos
                    send_btn = status_regions.get('send_report')
                    update_btn = status_regions.get('update')
                    if send_btn is not None and send_btn.collidepoint(pos):
                        _report_open(report, screen, data, fonts, settings,
                                     callsign)
                    elif (update_btn is not None
                            and update_btn.collidepoint(pos)):
                        _update_open(update)
                        _panel_due_at['status'] = 0.0
                    else:
                        for name, r in tab_regions.items():
                            if r.collidepoint(pos):
                                active_tab = name
                                dirty_state['full_flip_pending'] = True
                                # Someone is standing at the screen and chose
                                # this map. Give them the full interval to
                                # read it rather than yanking it away partway
                                # through whatever the cycle had left.
                                next_tab_at = _next_tab_at(
                                    time.time(), _sched_epoch, TAB_CYCLE_S)
                                break

            if _report_poll(report):
                _panel_due_at['status'] = 0.0
            if _update_poll(update):
                _panel_due_at['status'] = 0.0

            if report['stage'] == 'confirm':
                # Freeze the dashboard behind the box: the pixels underneath
                # stay as they were, we present only the box's own rect, and
                # the full repaint is deferred to the frame it closes on.
                orect = _report_overlay_rect(screen.get_size(),
                                             report['lines'], fonts)
                report['regions'] = draw_report_overlay(
                    screen, orect, report['lines'], fonts, theme)
                if orect is not None:
                    pygame.display.update(orect)
                # The operator has now actually seen it; only from here can a
                # confirm be accepted.
                report['shown'] = True
                dirty_state['full_flip_pending'] = True
                clock.tick(10)
                consecutive_errors = 0
                continue

            if update['stage'] == 'confirm':
                # Identical treatment to the report box above, with one
                # exception: the hint a stray key posts. The dashboard is
                # frozen while the box is up and the box's outcome overwrites
                # the hint when it closes, so a hint left to the normal status
                # cadence is never painted at all. Rendered through this loop
                # at 720x450: U, then S, then N — the bar showed the data ages
                # for every frame the box was up and "update postponed" after,
                # and the hint was in state the whole time and on no pixel.
                # So paint the bar here, once per hint, UNDER the box: at
                # 720x450 a full box reaches y=432 and the bar starts at 430.
                _dirty = []
                if update_hint_due:
                    update_hint_due = False
                    try:
                        _sbar = _get_layout(screen.get_size())['status']
                        _sr = draw_status_bar(
                            screen, _sbar, data, fonts, theme,
                            notice=_update_notice_text(update, time.time()),
                            notice_color=update['notice_color'],
                            update_label=update['button'])
                        if _sr is not None:
                            status_regions = _sr
                        _dirty.append(_sbar)
                    except Exception as e:
                        _log('[update] could not paint the key hint: %s' % e)
                orect = _report_overlay_rect(screen.get_size(),
                                             update['lines'], fonts)
                update['regions'] = draw_update_overlay(
                    screen, orect, update['lines'], fonts, theme)
                if orect is not None:
                    _dirty.append(orect)
                if _dirty:
                    pygame.display.update(_dirty)
                update['shown'] = True
                dirty_state['full_flip_pending'] = True
                clock.tick(10)
                consecutive_errors = 0
                continue

            # Advance the propagation panel on its own. Must happen BEFORE
            # will_full_flip is computed below, because a tab change is one of
            # the things that predicate tests for — deciding after it would
            # paint the new tab into a partial-update frame and leave the old
            # tab's pixels behind until something else forced a flip.
            if TAB_CYCLE_S > 0 and time.time() >= next_tab_at:
                _tab_slot = next_tab_at
                _cycled = _next_cycle_tab(
                    active_tab, PROP_TABS, tab_image_key, data,
                    has_picture=lambda k: image_store.surface(data, k) is not None)
                if _cycled != active_tab:
                    active_tab = _cycled
                    # Repaint ONLY the propagation panel. A tab change alters
                    # nothing else, and the full flip this used to request
                    # redrew all twelve panels in one frame — measured at
                    # 314 ms against a 100 ms budget. That was tolerable when
                    # a human clicked a tab; it is not when the panel cycles
                    # itself every minute.
                    #
                    # prev_active_tab is advanced here so the will_full_flip
                    # predicate does not see a tab change and force the flip
                    # anyway. draw_panel repaints the whole panel rect, so the
                    # outgoing tab's pixels are covered rather than left behind.
                    #
                    # A MANUAL click deliberately still takes the full-flip
                    # path: it is rare, and someone standing at the screen is
                    # better served by a guaranteed-clean repaint.
                    dirty_state['prev_active_tab'] = active_tab
                    # Due at the slot, not 0.0, which read as long overdue
                    # and so skipped the one-frame deferral.
                    _panel_due_at['propagation'] = min(
                        _panel_due_at['propagation'], _tab_slot)
                # The next slot on the grid, not now + interval: this frame is
                # already a grid slot plus however late the loop came round.
                next_tab_at = _next_tab_at(
                    time.time(), _sched_epoch,
                    TAB_CYCLE_S - _CADENCE_S['propagation'] / 2.0)

            sw, sh = screen.get_size()
            # Tier-0 perf: only memset the whole 720x450 framebuffer when this
            # frame will end in a full display.flip(). The dirty-rect helper
            # signals "full flip" on first frame, tab change, or pending flag;
            # peek at the same predicate here (without mutating state) so we
            # can gate the fill. On partial-update frames each panel's
            # draw_panel paints over its own pixels, so the bg fill is dead
            # work that negates the dirty-rect win.
            will_full_flip = (
                dirty_state.get('full_flip_pending')
                or dirty_state.get('prev_active_tab') != active_tab
            )
            if will_full_flip:
                screen.fill(theme['bg'])

            # Phase 1b item 5: panel rects are cached and rebuilt only on
            # screen-size change. Per-frame pygame.Rect allocations are gone
            # for every panel that uses a stable position.
            layout = _get_layout((sw, sh))
            data_ts = data.last_data_refresh

            # Tier 2b: cadence gate. On a full-flip frame (first paint or
            # tab change) every panel redraws; otherwise each panel only
            # redraws when its _panel_due_at has elapsed. Panels that ran
            # this frame land in redrawn_this_frame so we can build the
            # display.update() rect list from the actual draws, instead of
            # the speculative dirty-rect helper.
            now_ts = time.time()
            if _last_now[0] is not None and now_ts < _last_now[0] - 0.5:
                # The wall clock went backwards (an NTP correction: the Pi
                # has no RTC; the Oct 2026 report caught a 9.6 s step). Every
                # due time is now that far in the future, so the header froze
                # for the length of the step. Re-plan from the new time.
                for _n in _panel_due_at:
                    _panel_due_at[_n] = min(
                        _panel_due_at[_n], _next_due(_n, now_ts, _sched_epoch))
                next_tab_at = min(next_tab_at, _next_tab_at(
                    now_ts, _sched_epoch,
                    TAB_CYCLE_S - _CADENCE_S['propagation'] / 2.0))
            _last_now[0] = now_ts
            force_all = will_full_flip

            # Hand new image bytes to the prep thread and take back what it
            # has finished, before any panel below asks for a surface.
            try:
                if (_image_boxes_for[0] is not layout
                        or _image_boxes_for[1] is not fonts):
                    _image_boxes_for[:] = [layout, fonts,
                                           _image_boxes(layout, fonts)]
                image_store.update(data, _image_boxes_for[2], _mono())
            except Exception as e:
                # Images are the one thing a panel can do without; a failure
                # here must not become a RECOVERING overlay every frame. Said
                # once per distinct error, not ten times a second.
                if str(e) != _image_err_last[0]:
                    _image_err_last[0] = str(e)
                    print('image prep error: %s' % e, file=sys.stderr)

            # Set once the header and status bar have had their turn. The
            # quarter-second phases keep slow panels out of those frames in
            # steady state, but a long frame (a decode, a GC pause) can land
            # the loop late enough that the next frame owes both — and then
            # SDL uploads the band from row 0 to the panel's bottom edge.
            # Deferring the slow panels by one frame makes it a rule.
            _defer_slow = [False]

            def _panel_due(name):
                if force_all:
                    return True
                due = _panel_due_at[name]
                if due > now_ts:
                    return False
                # Only a panel that has only just come due waits. One that is
                # already late draws now: when frames run long, the header is
                # due on every one of them, and holding late panels back too
                # would freeze everything but the clock.
                return not (_defer_slow[0] and _CADENCE_S.get(name, 0.0) > 1.0
                            and now_ts - due < _DEFER_MAX_LATE_S)

            redrawn_this_frame = set()
            _muf_push_rect = None

            header = layout["header"]
            if _panel_due('header'):
                _t0 = _mono()
                draw_header(screen, header, callsign, fonts, theme, data=data)
                _record_panel_ms('header', _t0)
                redrawn_this_frame.add('header')
                _panel_due_at['header'] = _next_due('header', now_ts, _sched_epoch)

            status = layout["status"]
            if _panel_due('status'):
                _t0 = _mono()
                # One notice line, two sources. A report outcome is a direct
                # answer to something the operator just did, so it wins; an
                # update message is the fallback and is the longer-lived of
                # the two anyway.
                _msg = _report_notice_text(report, now_ts)
                _msg_col = report['notice_color']
                if _msg is None:
                    _msg = _update_notice_text(update, now_ts)
                    _msg_col = update['notice_color']
                _sr = draw_status_bar(
                    screen, status, data, fonts, theme,
                    notice=_msg, notice_color=_msg_col,
                    update_label=update['button'])
                _record_panel_ms('status', _t0)
                if _sr is not None:
                    status_regions = _sr
                redrawn_this_frame.add('status')
                _panel_due_at['status'] = _next_due('status', now_ts, _sched_epoch)

            _defer_slow[0] = (not force_all
                              and bool(redrawn_this_frame & {'header', 'status'}))

            panel_gap = 4

            # ---- LEFT COLUMN ----
            # The title names the forecast half on show, so 'OPEN' is never
            # read as a statement about the whole day.
            _ob_period = _band_period(now_ts)
            titles = ['SOLAR', 'BANDS', 'SDO IMAGE',
                      'GEOMAGNETIC', 'X-RAY FLUX',
                      'OPEN BANDS (%s)' % _ob_period.upper()]
            layout_keys = ['solar', 'bands', 'sdo',
                           'geomag', 'xray', 'open_bands']
            # Compute inner rects without re-issuing draw_panel chrome on
            # frames where no left-column panel is due (chrome blit is
            # cheap but pointless if nothing inside changed).
            panel_rects = []
            for key, t in zip(layout_keys, titles):
                if _panel_due(key):
                    inner = draw_panel(screen, layout[key], t, fonts, theme)
                else:
                    inner = _panel_inner_rect(layout[key])
                panel_rects.append(inner)

            if _panel_due('solar'):
                _t0 = _mono()
                try:
                    draw_solar(screen, panel_rects[0], data.solar or {},
                               fonts, theme, data_refresh_ts=data_ts)
                except Exception:
                    pass
                _record_panel_ms('solar', _t0)
                redrawn_this_frame.add('solar')
                _panel_due_at['solar'] = _next_due('solar', now_ts, _sched_epoch)
            if _panel_due('bands'):
                _t0 = _mono()
                try:
                    draw_bands(screen, panel_rects[1], data.bands or {}, fonts, theme)
                except Exception:
                    pass
                _record_panel_ms('bands', _t0)
                redrawn_this_frame.add('bands')
                _panel_due_at['bands'] = _next_due('bands', now_ts, _sched_epoch)
            if _panel_due('sdo'):
                # Tier 2.5: hoisted out of the try. The cadence line below
                # reads it, and a NameError there would land in the render
                # loop's consecutive_errors counter instead of this panel's
                # own except.
                sdo_surf = None
                _t0 = _mono()
                try:
                    sdo_surf = image_store.surface(data, 'solar-image')
                    draw_image(screen, panel_rects[2], sdo_surf, fonts, theme,
                               status=_image_status_text(
                                   data, 'solar-image',
                                   image_store.stamp_of('solar-image')
                                   if sdo_surf is not None else None))
                except Exception:
                    pass
                _record_panel_ms('sdo', _t0)
                redrawn_this_frame.add('sdo')
                # On the grid like every other panel. now_ts + cadence let the
                # image panels drift onto the header's whole seconds. Back on
                # the faster retry grid, not in a minute, while the picture
                # is missing OR still being prepared (see
                # _CADENCE_S_PREPARING): a panel that had just drawn would
                # otherwise hold the old one (or the placeholder) for its
                # whole minute.
                _panel_due_at['sdo'] = (
                    _next_due('sdo', now_ts, _sched_epoch)
                    if (sdo_surf is not None
                        and not image_store.in_flight('solar-image'))
                    else _next_due('sdo', now_ts, _sched_epoch,
                                   _CADENCE_S_NO_IMAGE.get('sdo')
                                   if sdo_surf is None
                                   else _CADENCE_S_PREPARING.get('sdo'),
                                   _NO_IMAGE_SHIFT_S))
            if _panel_due('geomag'):
                _t0 = _mono()
                try:
                    draw_geomag(screen, panel_rects[3], data.solar or {},
                                fonts, theme, data_refresh_ts=data_ts)
                except Exception:
                    pass
                _record_panel_ms('geomag', _t0)
                redrawn_this_frame.add('geomag')
                _panel_due_at['geomag'] = _next_due('geomag', now_ts, _sched_epoch)
            if _panel_due('xray'):
                _t0 = _mono()
                try:
                    draw_xray(screen, panel_rects[4], data.solar or {},
                              fonts, theme, data_refresh_ts=data_ts)
                except Exception:
                    pass
                _record_panel_ms('xray', _t0)
                redrawn_this_frame.add('xray')
                _panel_due_at['xray'] = _next_due('xray', now_ts, _sched_epoch)
            if _panel_due('open_bands'):
                _t0 = _mono()
                try:
                    draw_open_bands(screen, panel_rects[5], data.bands or {},
                                    fonts, theme, data_refresh_ts=data_ts,
                                    period=_ob_period)
                except Exception:
                    pass
                _record_panel_ms('open_bands', _t0)
                redrawn_this_frame.add('open_bands')
                _panel_due_at['open_bands'] = _next_due('open_bands', now_ts, _sched_epoch)

            # ---- MIDDLE COLUMN ----
            mid_rect = layout["muf"]
            if _panel_due('muf_text'):
                _t0 = _mono()
                mid_inner = draw_panel(screen, mid_rect, 'MUF MAP', fonts, theme)
                muf_surf = None
                try:
                    muf_surf = image_store.surface(data, 'muf-map')
                except Exception:
                    muf_surf = None
                # Which picture that is, for the "same map as last time"
                # test below. (Already the panel's width: no fetched_at, so
                # draw_image has nothing to scale or cache.)
                _muf_fetched = image_store.stamp_of('muf-map')
                _muf_status = _image_status_text(
                    data, 'muf-map',
                    _muf_fetched if muf_surf is not None else None)
                _muf_map = None
                try:
                    _muf_map = draw_muf_text(
                        screen, mid_inner, data.solar or {}, fonts, theme,
                        surf=muf_surf, status=_muf_status)
                except Exception:
                    pass
                _record_panel_ms('muf_text', _t0)
                redrawn_this_frame.add('muf_text')
                # This panel is 796 rows tall and the map above the numbers
                # changes once every 900 s, but the numbers redraw every
                # minute. When the map is the very one already on screen —
                # same surface, same fetch, same place, same age label — its
                # pixels are unchanged, so only the band beneath it is
                # pushed: about half the upload. (draw_panel and the map are
                # repainted into the back buffer either way; they are
                # identical to what is already displayed.)
                _sig = (id(muf_surf), _muf_fetched,
                        tuple(_muf_map) if _muf_map else None, _muf_status)
                if (_muf_map and _sig == _muf_last_sig[0]
                        and not will_full_flip):
                    _muf_push_rect = pygame.Rect(
                        mid_rect.x, _muf_map.bottom, mid_rect.w,
                        max(1, mid_rect.bottom - _muf_map.bottom))
                else:
                    _muf_push_rect = mid_rect
                _muf_last_sig[0] = _sig
                # A map still being prepared brings the panel back on the
                # image panels' faster retry grid (x.75, clear of every other
                # slot) rather than a minute later. Only then: with no map at
                # all (the feed is down) this 796-row panel keeps its minute.
                _panel_due_at['muf_text'] = (
                    _next_due('muf_text', now_ts, _sched_epoch,
                              _CADENCE_S_PREPARING.get('muf_text'),
                              _NO_IMAGE_SHIFT_S)
                    if image_store.in_flight('muf-map')
                    else _next_due('muf_text', now_ts, _sched_epoch))

            # ---- RIGHT COLUMN ----
            dx_r = layout["dx_spots"]
            if _panel_due('dx_spots'):
                _t0 = _mono()
                dx_inner = draw_panel(screen, dx_r, 'DX SPOTS', fonts, theme)
                try:
                    draw_dx_spots(screen, dx_inner, data.dxspots or [], fonts, theme)
                except Exception:
                    pass
                _record_panel_ms('dx_spots', _t0)
                redrawn_this_frame.add('dx_spots')
                _panel_due_at['dx_spots'] = _next_due('dx_spots', now_ts, _sched_epoch)

            ba_r = layout["band_activity"]
            if _panel_due('band_activity'):
                _t0 = _mono()
                ba_inner = draw_panel(screen, ba_r, 'BAND ACTIVITY', fonts, theme)
                try:
                    draw_band_activity(screen, ba_inner, data.dxspots or [], fonts, theme)
                except Exception:
                    pass
                _record_panel_ms('band_activity', _t0)
                redrawn_this_frame.add('band_activity')
                _panel_due_at['band_activity'] = _next_due('band_activity', now_ts, _sched_epoch)

            prop_r = layout["propagation"]
            if _panel_due('propagation'):
                _t0 = _mono()
                prop_inner = draw_panel(screen, prop_r, 'PROPAGATION', fonts, theme)
                _tab_h = _prop_tab_h(fonts)
                tab_bar = pygame.Rect(prop_inner.x, prop_inner.y,
                                      prop_inner.w, _tab_h)
                tab_regions = draw_tabs(screen, tab_bar, PROP_TABS,
                                        active_tab, fonts, theme)
                img_rect = _prop_image_rect(prop_inner, fonts)
                # Tier 2.5: hoisted out of the try — see the sdo panel above.
                surf = None
                key = tab_image_key.get(active_tab, 'real-drap')
                try:
                    surf = image_store.surface(data, key)
                    draw_image(screen, img_rect, surf, fonts, theme,
                               status=_image_status_text(
                                   data, key, image_store.stamp_of(key)
                                   if surf is not None else None))
                except Exception:
                    pass
                _record_panel_ms('propagation', _t0)
                redrawn_this_frame.add('propagation')
                _panel_due_at['propagation'] = (
                    _next_due('propagation', now_ts, _sched_epoch)
                    if surf is not None and not image_store.in_flight(key)
                    else _next_due('propagation', now_ts, _sched_epoch,
                                   _CADENCE_S_NO_IMAGE.get('propagation')
                                   if surf is None
                                   else _CADENCE_S_PREPARING.get('propagation'),
                                   _NO_IMAGE_SHIFT_S))

            panel_rects_map = {
                'header': header,
                'status': status,
                # The whole panel, not its inner rect: a due left-column
                # panel repaints its chrome too, and OPEN BANDS' title now
                # changes (DAY/NIGHT). Pushing only the inner rect left the
                # old title on screen until something else uploaded its rows.
                'solar': layout['solar'],
                'bands': layout['bands'],
                'sdo': layout['sdo'],
                'geomag': layout['geomag'],
                'xray': layout['xray'],
                'open_bands': layout['open_bands'],
                'muf_text': _muf_push_rect or mid_rect,
                'dx_spots': dx_r,
                'band_activity': ba_r,
                'propagation': prop_r,
            }
            # Tier 2b: present this frame. Full-flip path matches the legacy
            # _compute_dirty_rects contract (first frame, tab change, pending
            # flag). Otherwise we update only the rects of panels actually
            # redrawn this frame; if nothing was due, we present nothing.
            _present_ms = None
            _span = 0
            _flipped = False
            if (dirty_state.get('full_flip_pending')
                    or dirty_state.get('prev_active_tab') != active_tab):
                dirty_state['full_flip_pending'] = False
                dirty_state['prev_active_tab'] = active_tab
                _pt0 = _mono()
                pygame.display.flip()
                _present_ms = (_mono() - _pt0) * 1000.0
                _span, _flipped = sh, True
                _note_first_paint()
            else:
                rects = [panel_rects_map[n] for n in redrawn_this_frame
                         if n in panel_rects_map]
                if rects:
                    _pt0 = _mono()
                    pygame.display.update(rects)
                    _present_ms = (_mono() - _pt0) * 1000.0
                    _span = _dirty_span(rects)
            if _present_ms is not None:
                _record_present(_present_ms, _span, _flipped)
            # Diagnostics: one ring-buffer slot, written in place. Measures
            # the render work, not the tick() sleep that pads it out to the
            # frame budget — the question this answers is whether an ARMv6 Pi
            # can do a frame inside 100 ms, and a sleep would mask that.
            _note_slow_frame(_record_frame_ms(frame_t0), _present_ms, _span,
                             redrawn_this_frame, _flipped)
            clock.tick(10)
            consecutive_errors = 0
        except Exception as e:
            consecutive_errors += 1
            print("render loop error (%d): %s"
                  % (consecutive_errors, e), file=sys.stderr)
            backoff_ms = min(100 * consecutive_errors, 500)
            _render_recovering_overlay(screen, fonts, theme if 'theme' in dir() else THEMES["kstate"])
            # The overlay painted over the dashboard; the next good frame
            # must repaint all of it. Without this, panels returned one at a
            # time on their own cadences and the MUF map — whose rows are
            # only pushed when the map changes — stayed blank for a minute
            # on the Pi and indefinitely where SDL uploads exact rects.
            dirty_state['full_flip_pending'] = True
            _muf_last_sig[0] = None
            if consecutive_errors > 15:
                print("too many render errors — exiting for a clean restart",
                      file=sys.stderr)
                running = False
            else:
                time.sleep(backoff_ms / 1000.0)

    # A report the operator confirmed a moment before pressing Q is in flight
    # on a daemon thread, which the interpreter kills on exit. Give it a short
    # grace period rather than silently dropping it; deliberately far below
    # TELEMETRY_TIMEOUT_S so a dead uplink cannot hold up a kiosk restart.
    if report['stage'] == 'sending':
        print('[report] finishing an in-flight report before exit…',
              file=sys.stderr)
        for t in threading.enumerate():
            if t.name == 'hamclock-report':
                try:
                    t.join(timeout=3.0)
                except Exception:
                    pass

    try:
        data.stop()
    except Exception:
        pass
    try:
        image_store.prep.stop(join_timeout=2.0)
    except Exception:
        pass
    pygame.quit()


import socket


def _drop_privileges_if_root():
    """When running under sudo, drop to SERVICE_USER before writing files."""
    if os.geteuid() != 0:
        return
    if SERVICE_UID is None or SERVICE_GID is None:
        return
    try:
        os.setgroups([])
    except (PermissionError, OSError):
        pass
    try:
        os.setgid(SERVICE_GID)
        os.setuid(SERVICE_UID)
    except OSError as e:
        print("[setup] could not drop privileges: %s" % e, file=sys.stderr)


def _restart_timesyncd():
    import subprocess as _sp
    try:
        _sp.run(["systemctl", "restart", "systemd-timesyncd"], check=False)
    except FileNotFoundError:
        print("[setup] systemctl not found; skipping restart",
              file=sys.stderr)


def _apply_ntp(ntp_value, conf_path, restart):
    """Write the systemd-timesyncd drop-in, or remove it. Returns an exit code.

    Validation is by FORMAT, first, and it is what decides whether anything is
    written:

      * The old implementation's only check was socket.gethostbyname(), and
        gethostbyname("") RESOLVES — so an empty value sailed straight through
        and wrote a bare `NTP=` line, which systemd cannot parse. Empty now
        means what the operator meant by it: remove the drop-in and go back to
        the distro's default time servers.
      * systemd's NTP= takes a space-separated LIST, which is how fallbacks
        are specified; the old check passed the whole string to
        gethostbyname() and so rejected every list out of hand.
      * Resolution is now advisory and happens AFTER the file is written.
        Refusing to save an internal time server because the LAN is not up yet
        — on a machine with no RTC, at first boot, which is exactly when this
        runs — was the wrong call.
    """
    value = normalize_ntp(ntp_value)

    if not value:
        try:
            os.remove(conf_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            print("[setup] could not remove %s: %s" % (conf_path, e),
                  file=sys.stderr)
            return 2
        else:
            print("[setup] NTP cleared; removed %s (using distro defaults)"
                  % conf_path, file=sys.stderr)
            if restart:
                _restart_timesyncd()
        return 0

    ok, err = validate_ntp_list(value)
    if not ok:
        print("[setup] REFUSING invalid NTP value %r: %s" % (ntp_value, err),
              file=sys.stderr)
        return 3

    os.makedirs(os.path.dirname(conf_path) or ".", exist_ok=True)
    with open(conf_path, "w") as f:
        f.write("[Time]\nNTP=%s\n" % value)
    os.chmod(conf_path, 0o644)

    # Advisory only: worth telling the operator, never worth refusing over.
    # Skipped for IP literals, which have nothing to resolve — and on which
    # gethostbyname() would report a bogus failure for every IPv6 address.
    first = value.split()[0]
    if ":" not in first and not _NTP_DIGITS_DOTS_RE.match(first):
        try:
            socket.gethostbyname(first)
        except OSError as e:
            print("[setup] warning: NTP host %r does not resolve yet: %s"
                  % (first, e), file=sys.stderr)

    if restart:
        _restart_timesyncd()
    return 0


def _cli_main(argv):
    ap = argparse.ArgumentParser(prog="hamclock-setup")
    ap.add_argument("--setup-cli", action="store_true",
                    help="run headless settings writer")
    ap.add_argument("--callsign")
    ap.add_argument("--timezone")
    ap.add_argument("--theme", choices=WIZARD_THEMES)
    ap.add_argument("--ntp", default="")
    ap.add_argument("--apply-ntp", action="store_true",
                    help="also write /etc/systemd/timesyncd.conf.d/hamclock.conf")
    ap.add_argument("--ntp-conf-path",
                    default="/etc/systemd/timesyncd.conf.d/hamclock.conf")
    ap.add_argument("--no-restart-timesyncd", action="store_true")
    ap.add_argument("--settings-path", default=SETTINGS_PATH)
    ap.add_argument("--inject-events",
                    help="(debug only) JSON event sequence for wizard")
    args = ap.parse_args(argv)

    if args.inject_events and os.environ.get("HAMCLOCK_DEBUG") != "1":
        ap.error("--inject-events is debug builds only "
                 "(set HAMCLOCK_DEBUG=1)")

    if not args.setup_cli:
        return None  # caller falls through to dashboard main()

    if args.callsign is None or args.timezone is None or args.theme is None:
        ap.error("--callsign, --timezone, --theme are required in --setup-cli mode")

    ok, err = validate_callsign(args.callsign)
    if not ok:
        print("[setup] invalid callsign: %s" % err, file=sys.stderr)
        return 2
    ok, err = validate_timezone(args.timezone)
    if not ok:
        print("[setup] invalid timezone: %s" % err, file=sys.stderr)
        return 2
    ok, err = validate_ntp(args.ntp)
    if not ok:
        print("[setup] invalid ntp: %s" % err, file=sys.stderr)
        return 2

    d = {
        "callsign": args.callsign.upper(),
        "timezone": args.timezone,
        "theme": args.theme,
        "ntp": normalize_ntp(args.ntp),
    }
    # Re-running setup must not churn the diagnostics report id: reports from
    # this Pi should still correlate after the operator fixes a typo in their
    # callsign. Only carried through if one already exists; never created here.
    prior = load_settings(args.settings_path).get(DEVICE_ID_KEY)
    if isinstance(prior, str) and prior:
        d[DEVICE_ID_KEY] = prior

    _drop_privileges_if_root()
    write_settings(d, args.settings_path)
    # Deliberately not `and args.ntp`: an empty value is a real instruction
    # ("go back to the distro defaults"), and _apply_ntp implements it by
    # removing the drop-in. Gating on truthiness made clearing the setting
    # impossible from here.
    if args.apply_ntp:
        rc = _apply_ntp(d["ntp"], args.ntp_conf_path,
                        restart=not args.no_restart_timesyncd)
        if rc != 0:
            return rc
    return 0


if __name__ == '__main__':
    # CLI dispatch: --setup-cli short-circuits before the dashboard runs.
    rc = _cli_main(sys.argv[1:])
    if rc is not None:
        sys.exit(rc)
    main()  # existing dashboard entry point
