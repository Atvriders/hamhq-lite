"""1.0.12 guards: behaviours of the off-thread image pipeline that the rest of
the suite would not notice losing.

1.0.12 moved every image decode and scale off the render thread (see
test_1_0_12.py for the why: 425 and 448 ms frames on a 700 MHz single-core
Pi 1B, each spent decoding and scaling one propagation map inside the loop).
An adversarial review then mutated the pipeline line by line, and for each
behaviour below found a small regression that every existing test passed.
Each test in this module fails on such a mutant (named in its docstring) and
passes on the shipped code.

The tests assert on behaviour and pixels, never on source text. The ones about
threads run real threads, with generous timeouts that only bound a hang; none
of them depends on how long anything took. The render-loop scenarios run the
real _run_render_loop through tests/test_render_loop_schedule.py's harness,
imported rather than copied.
"""
import errno
import io
import os
import subprocess
import sys
import threading
import time as _real_time

import pygame
import pytest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)
import hamclock_data as hd                 # noqa: E402
import hamclock_pygame as hp               # noqa: E402
import test_render_loop_schedule as rls    # noqa: E402  (the harness)


# ------------------------------------------------------------------ fixtures

@pytest.fixture
def display():
    # Per test: a render-loop run ends the way the loop does, with no display
    # mode set, and convert() needs one.
    pygame.display.init()
    pygame.font.init()
    return pygame.display.set_mode((720, 450))


@pytest.fixture
def template(display):
    """What _new_image_prep makes: one surface in the display's format."""
    return pygame.Surface((1, 1)).convert()


@pytest.fixture(autouse=True)
def _module_state():
    saved_stats = dict(hp._image_prep_stats)
    saved_live = hp._image_prep_live[0]
    hp._decode_failed_ts.clear()
    yield
    hp._decode_failed_ts.clear()
    hp._image_prep_stats.clear()
    hp._image_prep_stats.update(saved_stats)
    hp._image_prep_live[0] = saved_live


# ------------------------------------------------------------------- helpers

def _encode(surf, ext):
    buf = io.BytesIO()
    pygame.image.save(surf, buf, 'x.' + ext)
    return buf.getvalue()


def _solid(size, rgb, ext='png'):
    s = pygame.Surface(size)
    s.fill(rgb)
    return _encode(s, ext)


def _jpeg():
    """Shaped like the Enlil feed: a 960x600 24-bit JPEG."""
    s = pygame.Surface((960, 600))
    s.fill((10, 80, 160))
    pygame.draw.circle(s, (250, 250, 0), (480, 300), 150)
    return _encode(s, 'jpg')


def _palettised_png():
    """Shaped like the D-layer map (the default propagation tab): an 850x475
    8-bit palettised PNG."""
    s = pygame.Surface((850, 475))
    s.fill((10, 80, 160))
    pygame.draw.circle(s, (250, 250, 0), (400, 200), 100)
    return _encode(s.convert(8), 'png')


def _sdl_decode(raw, hint):
    """What SDL_image itself makes of the bytes. The reference is taken here
    and not from hp._decode_image, so a decode that converted its result
    would not move the reference along with it."""
    return pygame.image.load(io.BytesIO(raw), hint)


def _near(got, want, tol=6):
    # smoothscale's shrink filter truncates in fixed point: a solid 200
    # comes out 198.
    return all(abs(a - b) <= tol
               for a, b in zip(tuple(got)[:3], tuple(want)[:3]))


def _wait_until(pred, timeout=30.0):
    """Poll `pred` until it holds or `timeout` (a hang bound, not a
    threshold) runs out. Returns whether it came to hold."""
    deadline = _real_time.monotonic() + timeout
    while not pred():
        if _real_time.monotonic() >= deadline:
            return bool(pred())
        _real_time.sleep(0.005)
    return True


class _ManualPrep(object):
    """Stands in for _ImagePrep: records each request; a result arrives only
    when the test hands it over, exactly as a worker would deliver it."""
    threaded = True

    def __init__(self):
        self.jobs = []
        self.out = []

    def request(self, *job):
        self.jobs.append(job)

    def collect(self):
        out, self.out = self.out, []
        return out

    def pending(self):
        return len(self.jobs)

    def stop(self, join_timeout=None):
        pass


def _prop_image_rect(run):
    """Where the loop draws the propagation map, computed as the loop does."""
    return hp._prop_image_rect(hp._panel_inner_rect(run.layout['propagation']),
                               run.fonts)


# ======================================================================= G3

def test_g3_the_render_thread_never_decodes_or_scales_an_image(
        tmp_path, monkeypatch):
    """The real loop, threaded as on the Pi: no image is ever decoded or
    scaled on the render thread, by any of the three image panels.

    Why: on a 700 MHz single-core Pi 1B a decode plus scale of one feed is
    ~350 ms against a 100 ms frame. 1.0.11 did it in the loop and froze the
    display three times every fifteen minutes; 1.0.12 hands every picture to
    a worker thread and the panels only blit. A panel that decodes for
    itself -- outright, or as a fallback "while the worker has nothing yet"
    -- brings the freeze back, and the threaded loop would still look right.

    The worker is held until the first paint is on screen, so every panel
    really does draw once with nothing prepared (the moment a fallback would
    fire), and is then released; every panel then draws again with its
    picture.

    Mutants: P52/P53/P61 (a panel decodes instead of asking the store);
    P52c/P53c/P61c (a panel falls back to a decode while the store has
    nothing).
    """
    monkeypatch.delenv('HAMCLOCK_IMAGE_PREP', raising=False)
    render = threading.current_thread()
    run = rls._Run(rls.SMALL, stop=40.0)
    on_render = []              # (what, seconds into the run)
    on_worker = []
    release = threading.Event()

    def spy_for(label, real, hold=False):
        def spy(*a, **kw):
            if threading.current_thread() is render:
                on_render.append((label, round(run.clock.rel, 2)))
            else:
                if hold:
                    release.wait(30)
                on_worker.append(label)
            return real(*a, **kw)
        return spy

    for name in ('_decode_image', '_prepare_image', '_smoothscale_safe'):
        monkeypatch.setattr(hp, name, spy_for(name, getattr(hp, name),
                                              hold=(name == '_prepare_image')))
    # SDL's own entry points as well, so a decode or scale that bypasses the
    # helpers above is caught too.
    for mod, label in ((pygame.image, 'pygame.image'),
                       (pygame.transform, 'pygame.transform')):
        for name in (('load', 'load_extended') if mod is pygame.image
                     else ('smoothscale',)):
            monkeypatch.setattr(mod, name, spy_for(
                '%s.%s' % (label, name), getattr(mod, name)))

    drawn = {'sdo': [], 'propagation': []}      # (seconds, had a picture)
    real_draw = hp.draw_image

    def draw_spy(screen, rect, surface, *a, **kw):
        r = pygame.Rect(rect)
        if r == hp._panel_inner_rect(run.layout['sdo']):
            drawn['sdo'].append((run.clock.rel, surface is not None))
        elif r == _prop_image_rect(run):
            drawn['propagation'].append((run.clock.rel, surface is not None))
        return real_draw(screen, rect, surface, *a, **kw)

    monkeypatch.setattr(hp, 'draw_image', draw_spy)
    drained = []

    def release_the_worker():
        release.set()
        prep = hp._image_prep_live[0]
        drained.append(prep is not None and prep.threaded
                       and _wait_until(lambda: prep.pending() == 0))

    run.at(0.5, 'first paint is up; the worker is released', release_the_worker)
    try:
        run.run(tmp_path)
    finally:
        release.set()
    assert not on_render, (
        'the render thread decoded or scaled an image: %s; first calls '
        '(function, seconds into the run): %s'
        % (sorted(set(n for n, _ in on_render)), on_render[:8]))
    run.assert_ran()
    # The run exercised what it claims.
    assert drained == [True], 'the loop ran no worker, or it never drained'
    assert '_prepare_image' in on_worker
    for panel in ('sdo', 'propagation'):
        draws = drawn[panel]
        assert draws and draws[0] == (0.0, False), (
            '%s: the first paint should have had nothing to show: %s'
            % (panel, draws[:3]))
        assert any(has for t, has in draws if t > 0.5), (
            '%s never drew its picture after the worker finished: %s'
            % (panel, draws))
    muf = [(run.frames[f][0], m) for f, _status, m in run.muf_draws]
    assert muf and muf[0] == (0.0, None), muf[:3]
    assert any(m is not None for t, m in muf if t > 0.5), (
        'the MUF panel never drew its map after the worker finished: %s'
        % (muf,))


def test_g3_a_store_that_raises_is_the_panels_problem_not_a_render_error(
        tmp_path, monkeypatch):
    """If the image store raises, each image panel falls back to its own
    `except` and its no-image retry cadence; the loop never shows the
    RECOVERING overlay.

    Why: the surface a panel blits is also read by its cadence line, OUTSIDE
    the panel's try. Bound only inside the try, a failure there leaves the
    name unbound, and the cadence line's NameError lands in the loop's
    consecutive-error counter: RECOVERING over the whole dashboard, then
    after sixteen frames an exit for a "clean restart" -- every time, for a
    fault that should have cost one blank panel.

    Mutants: the propagation panel's `surf = None` moved inside its try, so
    that `surf` is first bound by the store call that raises (and the same
    for the SDO panel's `sdo_surf`).
    """
    def broken(self, data, key):
        raise RuntimeError('injected: the image store failed')

    monkeypatch.setattr(hp._ImageStore, 'surface', broken)
    run = rls._Run(rls.SMALL, stop=20.0)
    run.run(tmp_path)
    run.assert_ran(recoveries=0)
    # Not a run that never reached the panels: the propagation panel drew at
    # first paint and again on its 15 s no-image retry.
    assert len(run.tabs) >= 2, run.tabs


def test_g3_no_decode_on_the_render_thread_while_a_refresh_is_in_flight(
        tmp_path, monkeypatch):
    """The refresh path, which is what 1.0.11 actually tripped on: the first
    showing of a picture after its feed REFRESHED. Every feed gets new bytes
    at 20 s while the worker is held, so until 90 s each panel draws its
    OLDER picture with a newer one queued. No decode or scale may run on the
    render thread then either -- a fallback that decodes only when an older
    picture is up and a newer one is in flight survived the first-load guard
    above in all three panels.

    Mutants: a render-thread _decode_image / _prepare_image gated on
    image_store.in_flight(key) in the SDO, MUF or PROPAGATION panel.
    (Adapted from the 1.0.12 guard verifier's probe.)
    """
    monkeypatch.delenv('HAMCLOCK_IMAGE_PREP', raising=False)
    render = threading.current_thread()
    run = rls._Run(rls.SMALL, stop=100.0)
    on_render = []
    release = threading.Event()

    def spy_for(label, real, hold=False):
        def spy(*a, **kw):
            if threading.current_thread() is render:
                on_render.append((label, round(run.clock.rel, 2)))
            elif hold:
                release.wait(30)
            return real(*a, **kw)
        return spy

    for name in ('_decode_image', '_prepare_image', '_smoothscale_safe'):
        monkeypatch.setattr(hp, name, spy_for(name, getattr(hp, name),
                                              hold=(name == '_prepare_image')))
    for mod, names in ((pygame.image, ('load', 'load_extended')),
                       (pygame.transform, ('smoothscale',))):
        for n in names:
            monkeypatch.setattr(mod, n, spy_for(
                '%s.%s' % (mod.__name__, n), getattr(mod, n)))

    prop_draws = []        # (t, had a picture, worker had work queued)
    real_draw = hp.draw_image

    def draw_spy(screen, rect, surface, *a, **kw):
        prop = hp._prop_image_rect(
            hp._panel_inner_rect(run.layout['propagation']), run.fonts)
        if pygame.Rect(rect) == prop:
            prep = hp._image_prep_live[0]
            prop_draws.append((round(run.clock.rel, 2), surface is not None,
                               prep is not None and prep.pending() > 0))
        return real_draw(screen, rect, surface, *a, **kw)

    monkeypatch.setattr(hp, 'draw_image', draw_spy)
    drained = []

    def release_and_drain():
        release.set()
        prep = hp._image_prep_live[0]
        drained.append(prep is not None and prep.threaded
                       and _wait_until(lambda: prep.pending() == 0))

    new_png = {}

    def hold_and_refresh():
        release.clear()
        if not new_png:
            new_png['p'] = rls._png((480, 480), (200, 40, 200))
            new_png['m'] = rls._png((720, 426), (200, 40, 200))
        d = run.data
        now = run.clock.wall()
        d.images = dict((k, new_png['m'] if k == 'muf-map' else new_png['p'])
                        for k in d.images)
        d.image_fetched_at = dict((k, now) for k in d.image_fetched_at)
        d.last_image_refresh = now

    run.at(0.5, 'release', release_and_drain)
    run.at(20.0, 'hold the worker; refresh every feed', hold_and_refresh)
    run.at(90.0, 'release again', release_and_drain)
    try:
        run.run(tmp_path)
    finally:
        release.set()
    assert not on_render, (sorted(set(n for n, _ in on_render)), on_render[:8])
    run.assert_ran()
    assert drained == [True, True], drained
    # The run exercised what it claims: the propagation panel drew an older
    # picture while a newer one was queued.
    assert any(20.0 < t < 90.0 and has and queued
               for t, has, queued in prop_draws), prop_draws


# ======================================================================= G4

_FEED_COLOURS = {
    'real-drap': (200, 40, 40),
    'drap': (40, 200, 40),
    'enlil': (40, 40, 200),
    'solar-image': (200, 200, 40),
    'muf-map': (40, 200, 200),
    'muf-map-new': (200, 40, 200),
}


def test_g4_each_propagation_tab_shows_its_own_feeds_picture(
        tmp_path, monkeypatch):
    """Every image feed gets a solid colour of its own; the tabs are switched
    by hand (three clicks) and by the automatic cycle; every picture drawn
    into the propagation map's rect must be the colour of the feed the
    active tab names (PROP_TAB_IMAGE_KEY).

    Why: the panel cycles three different maps -- D-layer absorption, aurora,
    Enlil -- a minute each, on a wall display nobody is standing at. An
    operator glancing at "aurora" to make a band decision must be looking at
    the aurora forecast, not at whichever map the store happened to key.

    Mutant: P54 (the panel asks the store for 'real-drap' on every tab).
    """
    made = {}

    def coloured_pngs():
        if not made:
            for key, rgb in _FEED_COLOURS.items():
                size = (720, 426) if key.startswith('muf-map') else (480, 480)
                made[key] = _solid(size, rgb)
        return made

    # The harness's own cache is left alone: only its accessor is replaced.
    monkeypatch.setattr(rls, '_pngs', coloured_pngs)
    run = rls._Run(rls.SMALL, stop=100.0)
    run.click_tab(2.0, 'aurora')
    run.click_tab(4.0, 'enlil')
    run.click_tab(6.0, 'drap')
    # ... and the cycle advances drap -> aurora by itself one whole cycle
    # after the last click (the first propagation slot >= 66 s: 96.25 s).
    seen = []           # (frame, frame of the tab strip, active tab, colour)
    real_draw = hp.draw_image

    def draw_spy(screen, rect, surface, *a, **kw):
        if surface is not None and pygame.Rect(rect) == _prop_image_rect(run):
            f_tabs, active, _regions = run.tabs[-1]
            w, h = surface.get_size()
            seen.append((len(run.frames) - 1, f_tabs, active,
                         tuple(surface.get_at((w // 2, h // 2)))[:3]))
        return real_draw(screen, rect, surface, *a, **kw)

    monkeypatch.setattr(hp, 'draw_image', draw_spy)
    run.run(tmp_path)
    run.assert_ran()
    assert seen, 'nothing was ever drawn into the propagation map rect'
    assert all(f == f_tabs for f, f_tabs, _, _ in seen), (
        'a map draw without its own tab strip: %s' % seen[:4])
    wrong = [(round(run.frames[f][0], 2), tab, got,
              _FEED_COLOURS[hp.PROP_TAB_IMAGE_KEY[tab]])
             for f, _, tab, got in seen
             if not _near(got, _FEED_COLOURS[hp.PROP_TAB_IMAGE_KEY[tab]])]
    assert not wrong, (
        'a tab showed another feed\'s picture (seconds, tab, colour drawn, '
        'colour of its own feed): %s' % wrong[:6])
    # The run exercised every tab, by click and by the cycle.
    assert set(tab for _, _, tab, _ in seen) == set(hp.PROP_TABS)
    clicks = set(f for f, ev in run.event_frames)
    changes = run.tab_changes()
    assert sum(1 for f, _, _ in changes if f in clicks) == 3, changes
    assert any(f not in clicks for f, _, _ in changes), (
        'the automatic cycle never advanced: %s' % changes)


# ======================================================================= G5

def test_g5_the_report_keeps_the_latest_and_the_slowest_prep_time():
    """perf.image_prep.last_ms is the most recent job's time and max_ms the
    slowest seen, whatever order the jobs come in.

    Why: these two numbers in a SEND REPORT are how anyone can tell whether
    the worker keeps up on a Pi -- "the last picture took 3 ms, the worst
    one 9" -- without a debugger on the kiosk. Swapped or stuck, they
    describe a different machine.

    Mutants: P40 (max_ms keeps the minimum); P41 (last_ms keeps the first).
    """
    hp._image_prep_live[0] = None
    hp._image_prep_stats.update(jobs=0, failed=0, last_ms=None, max_ms=None)
    for ms, failed in ((5.0, False), (9.0, True), (3.0, False)):
        hp._note_image_prep(ms, failed)
    summary = hp._image_prep_summary()
    assert summary['last_ms'] == 3.0, summary
    assert summary['max_ms'] == 9.0, summary
    assert summary['jobs'] == 3 and summary['failed'] == 1, summary


def test_g5_a_jobs_time_is_reported_in_milliseconds(monkeypatch):
    """A job whose worker clock reads 10.0 s at its start and 10.25 s at its
    end took 250 ms, and is reported as 250.0 under the *_ms keys.

    Why: in seconds, a 250 ms decode would read as 0.25 ms in the report:
    the worker would look a thousand times faster than the Pi it runs on.

    The fake clock moves only WHILE the job runs, so the two _mono() reads
    must bracket the job: a start read taken after the work (every real
    report would then say ~0 ms) fails as surely as seconds do.

    Mutants: P63 (the elapsed time is not multiplied by 1000); the start
    read moved after _prepare_image.
    """
    now = [10.0]
    monkeypatch.setattr(hp, '_mono', lambda: now[0])

    def job(*a, **kw):
        now[0] += 0.25
        return None

    monkeypatch.setattr(hp, '_prepare_image', job)
    result = hp._run_image_job(('enlil', 1.0, 'contain', (10, 10), b'x'), None)
    key, stamp, policy, box, surf, ms = result
    assert (key, stamp, surf) == ('enlil', 1.0, None)
    assert ms == pytest.approx(250.0), ms


def test_g5_the_report_counts_the_job_running_and_the_job_queued(monkeypatch):
    """With one job on the worker and another queued behind it, the report
    says two are pending, and that a worker thread is in use.

    Why: `pending` is the one number that shows a backlog building up on a
    slow Pi (pictures arriving faster than the worker can prepare them). A
    report that always said 0 would hide exactly that.

    Mutant: P42 (pending is always 0).
    """
    gate, started = threading.Event(), threading.Event()

    def held(*a, **kw):
        started.set()
        gate.wait(30)
        return None

    monkeypatch.setattr(hp, '_prepare_image', held)
    prep = hp._ImagePrep(threaded=True)
    saved_live = hp._image_prep_live[0]
    hp._image_prep_live[0] = prep           # the prep the report describes
    try:
        prep.request('enlil', 1.0, 'contain', (50, 50), b'x')
        assert started.wait(30), 'the worker never started the first job'
        prep.request('drap', 1.0, 'contain', (50, 50), b'y')
        summary = hp._image_prep_summary()
    finally:
        hp._image_prep_live[0] = saved_live
        gate.set()
        prep.stop(join_timeout=10.0)
    assert summary['threaded'] is True, summary
    assert summary['pending'] == 2, summary


# ======================================================================= G6

_TIMESYNC_DIR = '/run/systemd/timesync'
_TIMESYNC_FILE = '/run/systemd/timesync/synchronized'
_NOW = 1_800_000_000.0


class _FsView(object):
    """hamclock_pygame's view of `os`: the real module, except that the
    filesystem holds exactly the timesyncd paths the test says exist, by
    their literal names. Nothing else exists, so the answer cannot depend on
    the machine running the suite."""

    def __init__(self, present, mtime=None):
        self._present = frozenset(present)
        self._mtime = mtime
        self.path = _FsPathView(self._present)

    def stat(self, p, *a, **kw):
        if p in self._present:
            if p == _TIMESYNC_FILE:
                # atime and ctime far from mtime: only st_mtime gives the
                # age the test expects.
                return os.stat_result((0o100644, 0, 0, 1, 0, 0, 0,
                                       self._mtime - 5000.0, self._mtime,
                                       self._mtime - 7000.0))
            return os.stat_result((0o040755, 0, 0, 2, 0, 0, 0, 0, 0, 0))
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), p)

    lstat = stat

    def access(self, p, mode, *a, **kw):
        return p in self._present

    def __getattr__(self, name):
        return getattr(os, name)


class _FsPathView(object):
    def __init__(self, present):
        self._present = present

    def exists(self, p):
        return p in self._present

    lexists = exists

    def isdir(self, p):
        return p == _TIMESYNC_DIR and p in self._present

    def isfile(self, p):
        return p == _TIMESYNC_FILE and p in self._present

    def __getattr__(self, name):
        return getattr(os.path, name)


class _FrozenTime(object):
    """hamclock_pygame's view of `time`, with the wall clock stopped."""

    def __init__(self, now):
        self._now = now

    def time(self):
        return self._now

    def __getattr__(self, name):
        return getattr(_real_time, name)


@pytest.mark.parametrize('present,synced,age', [
    ((_TIMESYNC_DIR, _TIMESYNC_FILE), True, 100.0),
    ((_TIMESYNC_DIR,), False, None),
    ((), None, None),
], ids=['synchronised', 'timesyncd-not-yet-synced', 'no-timesyncd'])
def test_g6_time_sync_is_read_from_timesyncds_own_file(
        monkeypatch, present, synced, age):
    """systemd-timesyncd keeps /run/systemd/timesync/ and touches
    /run/systemd/timesync/synchronized on every clock adjustment. With both
    present (the file's mtime 100 s ago) the report says synced, last sync
    100 s ago; with only the directory, not synced and no age; with
    neither, not a timesyncd system: None and None.

    Why: a Pi has no RTC. The Oct and Nov 2026 reports caught ~10 s backward
    clock steps, and the sync age is what says whether timesyncd stopped
    syncing. Read from any other path (a one-letter misspelling is enough),
    every healthy Pi reports "not synced, age unknown" and the evidence is
    gone. The other tests point the constant at a temp file, so they follow
    a misspelt constant wherever it goes; this one names the real path.

    Mutant: N04 (the path misspelt 'synchronised').
    """
    monkeypatch.setattr(hp, 'os', _FsView(present, mtime=_NOW - 100.0))
    monkeypatch.setattr(hp, 'time', _FrozenTime(_NOW))
    assert hp._ntp_synced() is synced
    got = hp._ntp_last_sync_age_s()
    if age is None:
        assert got is None, got
    else:
        assert got == pytest.approx(age, abs=0.05), got


# ======================================================================= G7

class _LockSpy(object):
    """HamClockData's own lock, wrapped so the test can see another thread
    start waiting for it -- the test then knows sync() is blocked on the lock
    without timing anything."""

    def __init__(self, inner):
        self._inner = inner
        self._test_thread = threading.get_ident()
        self.waited_for = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        if threading.get_ident() != self._test_thread:
            self.waited_for.set()
        return self._inner.acquire(blocking, timeout)

    def release(self):
        self._inner.release()

    def locked(self):
        return self._inner.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def test_g7_sync_waits_for_the_real_data_layers_lock():
    """With a real HamClockData's lock held, _ImageStore.sync on another
    thread waits for it, and completes -- requesting the payload at its
    stamp -- once the lock is released.

    Why: the data thread publishes a fetch as three separate assignments
    (bytes, fetch stamps, change stamps), under that lock. Read without it,
    sync can see one fetch's bytes beside another fetch's stamps; depending
    on the order of the reads the Pi then either decodes a picture twice
    (hundreds of ms of worker time each) or files the previous map under the
    new map's stamp and keeps showing it until the feed next changes. The
    other lock test uses a stand-in with its own lock(), so it cannot see the
    real method go missing; sync then degrades silently to a lock-free read.

    Mutant: D07 (HamClockData.lock renamed get_lock).
    """
    d = hd.HamClockData()
    d.images = {'enlil': b'payload'}
    d.image_fetched_at = {'enlil': 1000.0}
    d.image_changed_at = {'enlil': 1000.0}
    spy = _LockSpy(d._lock)
    d._lock = spy
    prep = _ManualPrep()
    store = hp._ImageStore(prep)
    done = threading.Event()
    errors = []

    def render_side():
        try:
            store.sync(d, {'enlil': ('contain', (100, 80))})
        except BaseException as e:          # reported below, not lost
            errors.append(e)
        finally:
            done.set()

    t = threading.Thread(target=render_side, daemon=True)
    spy.acquire()
    try:
        t.start()
        _wait_until(lambda: spy.waited_for.is_set() or done.is_set())
        # Half a second, not an instant: a timed try-lock that gives up and
        # reads lock-free anyway would pass a check made as acquire() is
        # entered. One-sided: correct code cannot finish here, so this
        # cannot flake; it only costs the wait.
        finished_while_held = done.wait(0.5)
        waited = spy.waited_for.is_set()
    finally:
        spy.release()
    assert not finished_while_held, (
        'sync() finished while HamClockData\'s lock was held: it read the '
        'bytes and stamps without it')
    assert waited, 'sync() neither waited for the lock nor finished'
    assert done.wait(30), 'sync() never finished once the lock was released'
    t.join(30)
    assert not errors, errors
    assert [(j[0], j[1]) for j in prep.jobs] == [('enlil', 1000.0)], prep.jobs


# ======================================================================= G8

def test_g8_a_palettised_picture_is_in_the_display_format_before_it_is_scaled(
        template, monkeypatch):
    """The D-layer map decodes as an 8-bit palettised PNG. _prepare_image
    converts it to the display's own format BEFORE scaling it, so what
    reaches _smoothscale_safe already has the template's depth and masks.

    Why: smoothscale cannot take 8 bits. Converting straight to the display
    format is a palette lookup -- measured 2.5x cheaper than the convert(24)
    _smoothscale_safe would otherwise do -- and leaves nothing to convert
    after the scale. Both conversions hold the GIL, so on the Pi's one core
    the render thread stalls for each; the D-layer map is the DEFAULT tab.

    Mutant: P13 (the pre-convert applies only below 8 bits, i.e. never).
    """
    raw = _palettised_png()
    assert _sdl_decode(raw, 'x.png').get_bitsize() == 8, \
        'premise: SDL_image decodes the fixture at 8 bpp'
    seen = []
    real = hp._smoothscale_safe

    def spy(surf, size):
        seen.append((surf.get_bitsize(), surf.get_masks()))
        return real(surf, size)

    monkeypatch.setattr(hp, '_smoothscale_safe', spy)
    out = hp._prepare_image(raw, 'contain', (488, 254), template)
    assert out is not None
    assert out.get_size() == hp._fit_contain(850, 475, 488, 254)
    want = (template.get_bitsize(), template.get_masks())
    assert seen and all(s == want for s in seen), (
        'smoothscale was handed %s; the display format is %s' % (seen, want))


def test_g8_a_jpeg_is_scaled_while_still_in_its_decoded_24_bit_format(
        template, monkeypatch):
    """A 24-bit JPEG reaches _smoothscale_safe exactly as SDL_image decoded
    it -- full size, 24 bits -- and only the panel-sized result is converted
    to the display format.

    Why: on the worker thread, decode and smoothscale release the GIL and
    convert() does not. Measured on one core: the render thread kept within
    3 ms of its wake-ups through a 112 ms smoothscale on the worker, and fell
    69 ms behind through a 73 ms full-size convert(). Converting first is
    1.0.11's order, and on the Pi it stalls the render thread for the whole
    conversion of a 960x600 picture.

    Mutants: an unconditional `img = img.convert(template)` before the
    scale; _decode_image converting what it decodes.
    """
    raw = _jpeg()
    ref = _sdl_decode(raw, 'x.jpg')
    assert ref.get_bitsize() == 24 and template.get_bitsize() != 24, (
        'premise: a 24-bit decode and a display format that is not 24-bit')
    seen = []
    real = hp._smoothscale_safe

    def spy(surf, size):
        seen.append((surf.get_size(), surf.get_bitsize(), surf.get_masks()))
        return real(surf, size)

    monkeypatch.setattr(hp, '_smoothscale_safe', spy)
    out = hp._prepare_image(raw, 'contain', (488, 254), template)
    want = (ref.get_size(), ref.get_bitsize(), ref.get_masks())
    assert seen and all(s == want for s in seen), (
        'smoothscale was handed %s; SDL_image decoded %s' % (seen, want))
    assert out is not None
    assert out.get_size() == hp._fit_contain(960, 600, 488, 254)
    assert (out.get_bitsize(), out.get_masks()) == (
        template.get_bitsize(), template.get_masks())


# ======================================================================= G9

class _StoppedClock(object):
    """hamclock_data's `time`: a wall clock that moves only when told."""

    def __init__(self, t):
        self.t = t

    def time(self):
        return self.t

    def sleep(self, secs):
        pass


def test_g9_a_superseded_decode_failure_never_drops_the_newer_payload(
        monkeypatch):
    """The real data layer: a payload that will not decode is queued, a good
    one replaces it before the worker gets there, and THEN the worker
    reports the first one as undecodable. The good bytes must stay, and the
    feed must not be charged a failure.

    Why: mark_image_undecodable drops the key's bytes and puts the feed on
    the retry backoff. Run for a payload that has already been replaced, it
    throws away the good picture that has just arrived: the panel says
    "fetching" until the retry instead of showing the new map. On the Pi the
    worker is slow enough (hundreds of ms a picture, five feeds queued at
    boot) for a refetch to land while an older payload's job is still
    queued or running.

    Two independent protections hold this now: the store drops a
    superseded result before it reports anything (P34, a failed result
    skipping that check, is caught by test_1_0_12.py's
    test_a_superseded_failure_does_not_drop_the_newer_payload), and
    mark_image_undecodable(stamp=) ignores a verdict on bytes it no longer
    holds (test_a_stale_failure_verdict_drops_nothing). This guard pins
    the end-to-end outcome against the real data layer.
    """
    clock = _StoppedClock(1000.0)
    monkeypatch.setattr(hd, 'time', clock)
    junk = b'<html><body>503 Service Temporarily Unavailable</body></html>'
    good = _solid((96, 60), (40, 200, 40), 'jpg')
    wire = {'/api/enlil': junk}
    d = hd.HamClockData()
    monkeypatch.setattr(d, '_fetch_binary', lambda path: wire.get(path))
    prep = _ManualPrep()
    store = hp._ImageStore(prep)
    boxes = {'enlil': ('contain', (100, 80))}

    d.refresh_images(['enlil'])         # the bad payload arrives ...
    store.update(d, boxes, 0.0)         # ... and is queued
    clock.t = 1003.0
    wire['/api/enlil'] = good
    d.refresh_images(['enlil'])         # a good one replaces it ...
    store.update(d, boxes, 0.1)         # ... and is queued as well
    assert [(j[0], j[1]) for j in prep.jobs] == [('enlil', 1000.0),
                                                 ('enlil', 1003.0)], prep.jobs
    stale, fresh = prep.jobs
    streak = d.image_fail_streak.get('enlil')

    prep.out = [tuple(stale[:4]) + (None, 5.0)]     # the bad one failed
    store.update(d, boxes, 0.2)
    assert d.images.get('enlil') == good, (
        'a failure of the superseded payload dropped the newer bytes')
    assert d.image_fail_streak.get('enlil') == streak, (
        'a failure of the superseded payload was charged to the feed: '
        'streak %r -> %r' % (streak, d.image_fail_streak.get('enlil')))
    # The newer payload's own result is still wanted, and is served.
    picture = pygame.Surface((96, 60))
    prep.out = [tuple(fresh[:4]) + (picture, 5.0)]
    store.update(d, boxes, 0.3)
    assert store.surface(d, 'enlil') is picture


# ====================================================================== G11

def test_g11_a_byte_identical_muf_refetch_still_pushes_only_beneath_the_map(
        tmp_path):
    """The loop with image_changed_at kept as HamClockData keeps it. At 40 s
    the MUF map is refetched byte for byte unchanged: its fetch stamp moves,
    its change stamp does not. Every MUF panel redraw after that must still
    push only the band beneath the map, not the whole panel.

    Why: the centre panel is 796 rows tall at 1440x900, and SDL under KMSDRM
    uploads the full-width band of whatever is pushed. The map changes every
    900 s while the numbers beneath it redraw every minute, so pushing only
    the numbers halves that upload. Every image is refetched every 900 s;
    the Nov 2026 report caught two of five refetches byte-identical. The
    panel must key "same map as last time" on the picture it drew, not on
    when the bytes were last fetched.

    Mutant: P51b (the panel keys on data.image_fetched_at['muf-map']).
    """
    run = rls._Run(rls.SMALL, stop=100.0)
    stamps = {}

    def keep_change_stamps():
        run.data.image_changed_at = dict(run.data.image_fetched_at)

    def identical_refetch():
        d = run.data
        now = run.clock.wall()
        stamps['before'] = (d.image_fetched_at['muf-map'],
                            d.image_changed_at['muf-map'])
        fetched = dict(d.image_fetched_at)
        fetched['muf-map'] = now
        d.image_fetched_at = fetched            # the fetch stamp moves ...
        d.last_image_refresh = now              # ... the bytes do not

    run.at(0.0, 'image_changed_at, as HamClockData keeps it',
           keep_change_stamps)
    run.at(40.0, 'byte-identical MUF refetch', identical_refetch)
    run.run(tmp_path)
    run.assert_ran()
    assert run.data.images['muf-map'] is run.png['muf-map']
    assert run.data.image_fetched_at['muf-map'] != stamps['before'][0]
    assert run.data.image_changed_at['muf-map'] == stamps['before'][1]
    muf = run.layout['muf']
    maps = dict((f, m) for f, _status, m in run.muf_draws)
    pushes = []
    for p in run.presents:
        if p.flip or 'muf_text' not in p.names or p.rel < 40.0:
            continue
        r, = [r for r in p.rects if muf.contains(r)]
        m = maps.get(p.frame)
        pushes.append((round(p.rel, 2),
                       'beneath' if (m is not None and r.top == m.bottom
                                     and r.bottom == muf.bottom)
                       else 'panel' if r == muf else tuple(r)))
    assert pushes, 'the MUF panel never redrew after the refetch'
    assert all(what == 'beneath' for _, what in pushes), (
        'MUF panel pushes after a byte-identical refetch (seconds, what): %s'
        % pushes)


# ====================================================================== G12

def test_g12_the_image_prep_worker_is_a_daemon_thread(monkeypatch):
    """The thread that runs image jobs is a daemon thread.

    Why: the kiosk wrapper restarts the client when its process exits. The
    loop's teardown (which stops the worker) is not in a `finally`, and the
    loop absorbs only Exception, so if a SystemExit or KeyboardInterrupt
    escapes it, a non-daemon worker idling for its next job keeps the
    interpreter alive: a frozen dashboard that never restarts. The next test
    shows that end to end.

    Mutant: P65 (daemon=False).
    """
    ran_on = []

    def job(*a, **kw):
        ran_on.append(threading.current_thread())
        return None

    monkeypatch.setattr(hp, '_prepare_image', job)
    prep = hp._ImagePrep(threaded=True)
    try:
        prep.request('enlil', 1.0, 'contain', (50, 50), b'x')
        assert _wait_until(lambda: ran_on), 'the job never ran'
    finally:
        prep.stop(join_timeout=10.0)
    worker = ran_on[0]
    assert worker is not threading.current_thread(), 'the job ran inline'
    assert worker.daemon, (
        'image jobs run on non-daemon thread %r: it keeps the process alive '
        'after the render loop is gone' % worker.name)


_DIES_WITHOUT_TEARDOWN = r'''
import os, sys, time
sys.path.insert(0, sys.argv[1])
import hamclock_pygame as hp
assert os.path.dirname(os.path.abspath(hp.__file__)) == sys.argv[1], hp.__file__
prep = hp._ImagePrep(threaded=True)
prep.request('enlil', 1.0, 'contain', (32, 32), b'not an image')
deadline = time.monotonic() + 30
while prep.pending() and time.monotonic() < deadline:
    time.sleep(0.01)
print('worker idle: %s' % (prep.pending() == 0), flush=True)
# Something escaped the render loop: its teardown (prep.stop()) never ran.
raise SystemExit(3)
'''


def test_g12_a_client_whose_loop_dies_before_its_teardown_still_exits(tmp_path):
    """A process that has used the threaded prep and then dies without
    stopping it (SystemExit escaping the loop) still exits, with its own
    exit code.

    Why: see the test above. This is the consequence itself: a hung process
    is what the kiosk would be left with.

    Mutant: P65 (daemon=False): the interpreter waits forever for the idle
    worker at shutdown.
    """
    env = dict(os.environ, SDL_VIDEODRIVER='dummy',
               PYGAME_HIDE_SUPPORT_PROMPT='1')
    proc = subprocess.Popen(
        [sys.executable, '-c', _DIES_WITHOUT_TEARDOWN, ROOT],
        cwd=str(tmp_path), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        out, _ = proc.communicate(timeout=60)
        hung = False
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        hung = True
    text = out.decode('utf-8', 'replace')
    assert not hung, (
        'the process was still running 60 s after its main thread exited: '
        'the image-prep worker held it up\n%s' % text)
    assert 'worker idle: True' in text, text
    assert proc.returncode == 3, (proc.returncode, text)


# ====================================================================== G13

def test_g13_a_jpeg_is_never_converted_at_full_size(template, monkeypatch):
    """Structural, where the GIL test in test_1_0_12.py is timing: no
    convert() of any kind is ever called on the full-size decoded JPEG,
    anywhere in _prepare_image or what it calls.

    The decoded picture is handed over as a Surface subclass that records
    every convert()/convert_alpha() made on it; the panel-sized result of the
    scale is a new surface and is converted as designed.

    Why: the premise of 1.0.12 on a single-core Pi: convert() holds the GIL,
    so a full-size conversion on the worker stalls the render thread for its
    whole length. That includes one hidden inside _smoothscale_safe (a
    `convert(24)` of a picture that is already 24-bit), which the input
    check in G8 cannot see.

    Mutants: an unconditional convert before the scale; _smoothscale_safe
    converting 24-bit input.
    """
    raw = _jpeg()
    decoded = _sdl_decode(raw, 'x.jpg')
    converted = []

    class _Watched(pygame.Surface):
        def convert(self, *a, **kw):
            converted.append(('convert', self.get_size()))
            return pygame.Surface.convert(self, *a, **kw)

        def convert_alpha(self, *a, **kw):
            converted.append(('convert_alpha', self.get_size()))
            return pygame.Surface.convert_alpha(self, *a, **kw)

    watched = _Watched(decoded.get_size(), 0, decoded)
    watched.blit(decoded, (0, 0))
    assert watched.get_bitsize() == 24, 'premise: the stand-in is 24-bit'
    monkeypatch.setattr(hp, '_decode_image', lambda data_bytes: watched)
    out = hp._prepare_image(raw, 'contain', (488, 254), template)
    assert converted == [], (
        'the full-size %dx%d picture was converted: %s'
        % (decoded.get_width(), decoded.get_height(), converted))
    assert out is not None
    assert out.get_size() == hp._fit_contain(960, 600, 488, 254)
    assert (out.get_bitsize(), out.get_masks()) == (
        template.get_bitsize(), template.get_masks())
