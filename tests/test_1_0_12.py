"""1.0.12: images are prepared off the render thread, a byte-identical refetch
is not prepared again, and the report says when time sync last worked.

The Nov 2026 report from 1.0.11 had two frames of 425 and 448 ms a minute
apart, each drawing nothing but the PROPAGATION panel (352 ms of panel time).
The first showing of a tab after its image refreshed decoded the JPEG,
convert()ed it and smoothscaled it inside the render loop. Every image now goes
through _ImagePrep: one worker thread decodes it and fits it to the rect its
panel draws it into, and the loop only blits.

That only helps on a ONE-core Pi if the worker's heavy steps release the GIL.
Measured with pygame 2.6.1, pinned to one core: decode and smoothscale do,
convert() does not. So _prepare_image never converts the full-size picture
(bar the palettised case, which it converts the cheapest way there is):
test_the_render_thread_keeps_running_while_the_worker_prepares pins that no
other full-size step holds the GIL, and test_1_0_12_guards.py's G8 pins the
palettised case's order.

The same report showed two of five images refetched byte-for-byte unchanged
and prepared again anyway: HamClockData now keeps image_changed_at beside
image_fetched_at, and _image_stamp keys on it.
"""
import io
import os
import random
import sys
import threading
import time as _real_time

import pygame
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import hamclock_data as hd       # noqa: E402
import hamclock_pygame as hp     # noqa: E402

_tobytes = getattr(pygame.image, 'tobytes', None) or pygame.image.tostring


# ------------------------------------------------------------------ fixtures

@pytest.fixture
def display():
    # Per test, not per module: the render-loop test below ends the way the
    # loop does, with no display mode set, and convert() needs one.
    pygame.display.init()
    pygame.font.init()
    return pygame.display.set_mode((720, 450))


@pytest.fixture
def template(display):
    """What _new_image_prep makes: one surface in the display's format."""
    return pygame.Surface((1, 1)).convert()


@pytest.fixture(autouse=True)
def _clean_module_state():
    hp._decode_failed_ts.clear()
    saved = dict(hp._image_prep_stats)
    live = hp._image_prep_live[0]
    yield
    hp._decode_failed_ts.clear()
    hp._image_prep_stats.clear()
    hp._image_prep_stats.update(saved)
    hp._image_prep_live[0] = live


def _scene(size, seed=1):
    s = pygame.Surface(size)
    s.fill((20, 40, 90))
    rnd = random.Random(seed)
    for _ in range(80):
        c = (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
        pygame.draw.circle(s, c, (rnd.randrange(size[0]), rnd.randrange(size[1])),
                           rnd.randrange(3, max(4, size[1] // 5)))
    return s


def _encode(surf, ext):
    buf = io.BytesIO()
    pygame.image.save(surf, buf, 'x.' + ext)
    return buf.getvalue()


_IMG = {}


def _img(kind):
    """Payloads shaped like the Pi's own (sizes from the live feeds)."""
    if kind not in _IMG:
        if kind == 'jpeg':          # enlil: 960x600 24-bit JPEG
            _IMG[kind] = _encode(_scene((960, 600), 1), 'jpg')
        elif kind == 'jpeg2':       # the same feed, a new picture
            _IMG[kind] = _encode(_scene((960, 600), 2), 'jpg')
        elif kind == 'png8':        # real-drap: 850x475 palettised PNG
            _IMG[kind] = _encode(_scene((850, 475), 3).convert(8), 'png')
        elif kind == 'rgba':        # muf-map: rsvg's 720x426 RGBA PNG
            s = pygame.Surface((720, 426), pygame.SRCALPHA, 32)
            s.blit(_scene((720, 426), 4), (0, 0))
            pygame.draw.rect(s, (255, 255, 255, 90), (100, 100, 300, 120))
            _IMG[kind] = _encode(s, 'png')
        elif kind == 'small':       # SDO: 256x256, smaller than some rects
            _IMG[kind] = _encode(_scene((256, 256), 5), 'jpg')
    return _IMG[kind]


def _inline_store():
    return hp._ImageStore(hp._ImagePrep(threaded=False))


class _Data(object):
    """The HamClockData read surface the store uses."""

    def __init__(self, images=None, fetched=None, changed=None, refresh=1.0):
        self.images = dict(images or {})
        self.image_fetched_at = dict(fetched or {})
        if changed is not None:
            self.image_changed_at = dict(changed)
        self.last_image_refresh = refresh
        self.marked = []

    def mark_image_undecodable(self, key, retry_in=None):
        self.marked.append(key)


def _drain(prep, timeout=20.0):
    """Collect results from a threaded prep until it is idle."""
    got = []
    deadline = _real_time.monotonic() + timeout
    while _real_time.monotonic() < deadline:
        got.extend(prep.collect())
        if prep.pending() == 0 and not prep._done:
            return got
        _real_time.sleep(0.005)
    raise AssertionError('the prep thread never went idle: %d pending'
                         % prep.pending())


# ------------------------------------------------------------- the fit maths

_SIZES = [(1, 1), (7, 5), (256, 256), (480, 480), (800, 800), (850, 475),
          (960, 600), (720, 426), (1526, 905), (3, 2000)]
_BOXES = [(272, 133), (488, 254), (632, 770), (128, 53), (3, 2), (1000, 1000),
          (1, 1)]


def test_fit_contain_is_the_1_0_11_draw_image_arithmetic():
    for iw, ih in _SIZES:
        for bw, bh in _BOXES:
            scale = min(bw / iw, bh / ih)
            nw, nh = max(1, int(iw * scale)), max(1, int(ih * scale))
            if nw > bw or nh > bh:
                want = None
            else:
                want = (iw, ih) if scale >= 1.0 else (nw, nh)
            assert hp._fit_contain(iw, ih, bw, bh) == want, (iw, ih, bw, bh)


def test_a_fitted_size_fits_its_own_box_unchanged():
    """The hand-off: draw_image, given what _prepare_image made for a rect,
    must compute that very size again and blit it unscaled."""
    for iw, ih in _SIZES:
        for bw, bh in _BOXES:
            fit = hp._fit_contain(iw, ih, bw, bh)
            if fit is not None:
                assert hp._fit_contain(fit[0], fit[1], bw, bh) == fit


def test_fit_width_is_draw_muf_text_arithmetic():
    for iw, ih in _SIZES:
        for bw in (632, 316, 720, 2000, 1):
            draw_w = min(bw, iw)
            want = (draw_w, max(1, int(ih * (draw_w / float(iw)))))
            assert hp._fit_width(iw, ih, bw) == want
    assert hp._fit_width(0, 10, 100) is None
    assert hp._fit_width(10, 10, 0) is None
    assert hp._fit_contain(0, 10, 100, 100) is None


# ------------------------------------------------------- _prepare_image

def test_the_palettised_fixture_really_is_palettised(display):
    """Premise of the 8-bit cases below: real-drap decodes at 8 bpp."""
    assert hp._decode_image(_img('png8')).get_bitsize() == 8
    assert hp._decode_image(_img('jpeg')).get_bitsize() == 24
    assert hp._decode_image(_img('rgba')).get_flags() & pygame.SRCALPHA


@pytest.mark.parametrize('kind', ['jpeg', 'png8', 'rgba', 'small'])
def test_a_prepared_surface_is_panel_sized_and_in_the_display_format(
        display, template, kind):
    box = (488, 254)
    s = hp._prepare_image(_img(kind), 'contain', box, template)
    assert s is not None
    iw, ih = hp._decode_image(_img(kind)).get_size()
    assert s.get_size() == hp._fit_contain(iw, ih, *box)
    assert s.get_bitsize() == display.get_bitsize()
    assert s.get_masks() == display.get_masks()
    assert not s.get_flags() & pygame.SRCALPHA, (
        'a per-pixel-alpha surface blends instead of copying: every panel '
        'has always blitted opaque')


@pytest.mark.parametrize('kind', ['jpeg', 'png8', 'rgba', 'small'])
def test_the_prepared_surface_paints_exactly_what_1_0_11_painted(
        display, template, kind):
    """1.0.11 decoded, convert()ed the full picture, then smoothscaled it in
    draw_image. 1.0.12 scales first and converts the small result. The
    pixels on screen must not change by a single value."""
    raw = _img(kind)
    rect = pygame.Rect(10, 20, 488, 254)
    old = display.copy()
    new = display.copy()
    old.fill((0, 0, 0))
    new.fill((0, 0, 0))
    hp.draw_image(old, rect, hp._decode_image(raw).convert())
    hp.draw_image(new, rect, hp._prepare_image(raw, 'contain', rect.size,
                                                template))
    assert _tobytes(old, 'RGB') == _tobytes(new, 'RGB')
    assert old.get_at(rect.center)[:3] != (0, 0, 0), 'nothing was painted'


def test_the_muf_map_is_fitted_to_the_panel_width_and_never_upscaled(
        display, template):
    raw = _img('rgba')
    s = hp._prepare_image(raw, 'width', (632, 770), template)
    assert s.get_size() == (632, int(426 * (632 / 720.0)))
    wide = hp._prepare_image(raw, 'width', (900, 770), template)
    assert wide.get_size() == (720, 426)
    # The pixels are a plain smoothscale of the decoded map to that size.
    # (Not 1.0.11's pixels: that fitted the map a second time through
    # draw_image and drew it 630 px wide inside this 632 px rect. 1.0.12
    # fills the rect; see _fit_width.)
    ref = pygame.transform.smoothscale(hp._decode_image(raw).convert(),
                                       s.get_size())
    assert _tobytes(s, 'RGB') == _tobytes(ref, 'RGB')


def test_drawing_a_prepared_surface_never_scales_on_the_render_thread(
        display, template, monkeypatch):
    fonts = hp._make_fonts((720, 450))
    theme = hp.THEMES['kstate']
    prop = hp._prepare_image(_img('jpeg'), 'contain', (488, 254), template)
    muf = hp._prepare_image(_img('rgba'), 'width', (632, 770), template)
    calls = []
    real = hp._smoothscale_safe
    monkeypatch.setattr(hp, '_smoothscale_safe',
                        lambda s, size: (calls.append(size), real(s, size))[1])
    screen = pygame.Surface((800, 800))
    hp.draw_image(screen, pygame.Rect(0, 0, 488, 254), prop, fonts, theme)
    r = hp.draw_muf_text(screen, pygame.Rect(0, 0, 632, 770), {}, fonts,
                         theme, surf=muf)
    assert r is not None and r.size == muf.get_size()
    assert calls == [], 'the render thread rescaled a prepared surface'


@pytest.mark.parametrize('payload', [b'', None, b'\x00\x01\x02garbage',
                                     b'<svg xmlns="x"></svg>'])
def test_undecodable_bytes_prepare_to_none(display, template, payload):
    assert hp._prepare_image(payload, 'contain', (100, 100), template) is None


def test_draw_image_centres_an_image_smaller_than_its_rect(display):
    """1.0.11 centred a small image as if it had been scaled up to fill the
    rect (it computed the offset from the upscaled size, then blitted the
    original): a 100 px image in a 300x120 rect landed 10 px left of and
    10 px above centre. _fit_contain returns the image's own size there."""
    src = pygame.Surface((100, 100))
    src.fill((255, 0, 0))
    screen = pygame.Surface((300, 120))
    screen.fill((0, 0, 0))
    hp.draw_image(screen, pygame.Rect(0, 0, 300, 120), src)
    assert screen.get_at((100, 10))[:3] == (255, 0, 0)
    assert screen.get_at((199, 109))[:3] == (255, 0, 0)
    assert screen.get_at((99, 60))[:3] == (0, 0, 0)
    assert screen.get_at((200, 60))[:3] == (0, 0, 0)


# ------------------------------------------------------------ _ImagePrep

def test_inline_prep_runs_the_job_inside_request(display, template):
    prep = hp._ImagePrep(threaded=False, template=template)
    prep.request('enlil', 5.0, 'contain', (100, 80), _img('jpeg'))
    (key, stamp, policy, box, surf, ms), = prep.collect()
    assert (key, stamp, policy, box) == ('enlil', 5.0, 'contain', (100, 80))
    assert surf is not None and surf.get_size() == (100, 62)
    assert ms >= 0.0
    assert prep._thread is None and prep.collect() == ()


def test_threaded_prep_delivers_every_job(display, template):
    prep = hp._ImagePrep(threaded=True, template=template)
    try:
        prep.request('enlil', 1.0, 'contain', (100, 80), _img('jpeg'))
        prep.request('real-drap', 2.0, 'contain', (100, 80), _img('png8'))
        prep.request('muf-map', 3.0, 'width', (200, 500), _img('rgba'))
        got = dict((r[0], r) for r in _drain(prep))
        assert set(got) == {'enlil', 'real-drap', 'muf-map'}
        assert got['muf-map'][4].get_size() == (200, int(426 * 200 / 720.0))
        assert all(r[4] is not None for r in got.values())
        assert prep.pending() == 0
    finally:
        prep.stop()


def test_a_newer_request_replaces_one_that_has_not_started(
        display, template, monkeypatch):
    gate = threading.Event()
    started = threading.Event()
    real = hp._prepare_image

    def slow(raw, policy, box, tmpl=None):
        started.set()
        gate.wait(10)
        return real(raw, policy, box, tmpl)

    monkeypatch.setattr(hp, '_prepare_image', slow)
    prep = hp._ImagePrep(threaded=True, template=template)
    try:
        prep.request('enlil', 1.0, 'contain', (50, 50), _img('jpeg'))
        assert started.wait(10)
        prep.request('enlil', 2.0, 'contain', (50, 50), _img('jpeg'))
        prep.request('enlil', 3.0, 'contain', (50, 50), _img('jpeg'))
        assert prep.pending() == 2          # the busy one and ONE queued
        gate.set()
        stamps = [r[1] for r in _drain(prep)]
        assert stamps == [1.0, 3.0], 'stamp 2.0 was superseded before it began'
    finally:
        gate.set()
        prep.stop()


def test_the_worker_runs_below_the_render_thread(display, template):
    if not sys.platform.startswith('linux'):
        pytest.skip('per-thread nice is a Linux feature')
    main = os.getpriority(os.PRIO_PROCESS, threading.get_native_id())
    if main > 9:
        pytest.skip('the test process already runs at nice %d' % main)
    prep = hp._ImagePrep(threaded=True, template=template)
    try:
        prep.request('enlil', 1.0, 'contain', (50, 50), _img('jpeg'))
        _drain(prep)
        worker = os.getpriority(os.PRIO_PROCESS, prep.worker_tid)
        assert worker == main + 10, (
            'worker at nice %d, render thread at %d' % (worker, main))
        # And the render thread kept its own (conftest checks every test).
        assert os.getpriority(os.PRIO_PROCESS,
                              threading.get_native_id()) == main
    finally:
        prep.stop()


def test_a_prep_that_cannot_start_a_thread_decodes_inline(
        display, template, monkeypatch):
    class NoThreads(object):
        def __init__(self, *a, **kw):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(hp.threading, 'Thread', NoThreads)
    prep = hp._ImagePrep(threaded=True, template=template)
    prep.request('enlil', 1.0, 'contain', (50, 50), _img('jpeg'))
    assert prep.threaded is False
    (result,) = prep.collect()
    assert result[4] is not None


def test_stop_ends_the_worker(display, template):
    prep = hp._ImagePrep(threaded=True, template=template)
    prep.request('enlil', 1.0, 'contain', (50, 50), _img('jpeg'))
    _drain(prep)
    prep.stop()
    prep._thread.join(5)
    assert not prep._thread.is_alive()


# ----------------------------------------------- the GIL, on one core

_BIG = {}


def _big_jpeg():
    if 'jpeg' not in _BIG:
        _BIG['jpeg'] = _encode(_scene((5000, 3500), 9), 'jpg')
    return _BIG['jpeg']


def _lateness_while(fn):
    """Run fn on a thread; meanwhile sleep 5 ms at a time on this one and
    return (fn's ms, this thread's worst wake-up lateness in ms, the sum of
    its lateness in ms).

    The worst lateness is the longest single stall: one GIL hold. The sum is
    all the time this thread lost, which also counts holds that come one
    after another in separate calls: the GIL changes hands between calls, so
    two back-to-back holds show up as two stalls, the worst no longer than
    the longer of them.

    The worker waits for `go`, set only once this thread is in its loop:
    started straight away, a GIL-holding fn stalls this thread inside
    Thread.start() — before it has measured anything — and the stall reads
    as no lateness at all."""
    go = threading.Event()
    done = threading.Event()
    took = []

    def work():
        go.wait(10)
        t = _real_time.perf_counter()
        try:
            fn()
        finally:
            took.append((_real_time.perf_counter() - t) * 1000.0)
            done.set()

    th = threading.Thread(target=work)
    th.start()
    worst = total = 0.0
    go.set()
    while not done.is_set():
        t = _real_time.perf_counter()
        _real_time.sleep(0.005)
        late = (_real_time.perf_counter() - t - 0.005) * 1000.0
        worst = max(worst, late)
        total += max(0.0, late)
    th.join()
    return took[0], worst, total


def _quiet_cpu(cpus):
    """The allowed CPU that was idlest over a tenth of a second, by
    /proc/stat, ties broken by this process's pid; the lowest one when that
    cannot be read. /proc/stat counts idle time in 10 ms ticks, so over that
    tenth two idle CPUs can read a tick apart by rounding alone: CPUs within
    a tick of the idlest count as tied. Every session used to pin itself to
    the lowest CPU, so concurrent test runs measured one another's GIL
    tests."""
    def idle():
        out = {}
        with open('/proc/stat') as f:
            for line in f:
                v = line.split()
                if v and v[0].startswith('cpu') and v[0][3:].isdigit():
                    out[int(v[0][3:])] = int(v[4]) + int(v[5])
        return out
    try:
        before = idle()
        _real_time.sleep(0.1)
        after = idle()
        gained = dict((c, after.get(c, 0) - before.get(c, 0)) for c in cpus)
        top = max(gained.values())
        return random.Random(os.getpid()).choice(
            sorted(c for c in gained if gained[c] >= top - 1))
    except Exception:
        return min(cpus)


def _big(kind):
    """Big enough that a full-size convert() of it takes tens of ms here."""
    if kind not in _BIG:
        if kind == 'jpeg':
            _BIG[kind] = _big_jpeg()
        elif kind == 'rgba':
            s = pygame.Surface((4000, 2800), pygame.SRCALPHA, 32)
            s.blit(_scene((4000, 2800), 10), (0, 0))
            _BIG[kind] = _encode(s, 'png')
        elif kind == 'png8':
            _BIG[kind] = _encode(_scene((4000, 2800), 11).convert(8), 'png')
    return _BIG[kind]


# Preps per case, each between two calibrations; see the test's docstring.
_GIL_PREPS = 4


@pytest.mark.parametrize('kind,policy,box', [
    ('jpeg', 'contain', (1600, 1100)),      # Enlil / aurora / SDO
    ('rgba', 'width', (1600, 1100)),        # the MUF map
    ('png8', 'contain', (1600, 1100)),      # the D-layer map
])
def test_the_render_thread_keeps_running_while_the_worker_prepares(
        display, template, kind, policy, box):
    """The premise of the whole change, on one core like the Pi's, for each
    kind of picture the panels get, measured against what one full-size
    convert() of that very picture costs the render thread: the GIL hold
    _prepare_image is built to avoid. The harness sees a hold for its full
    length, so a prep that converted the full-size picture would leave this
    thread that far behind, where the shipped prep leaves it a few ms behind.

    The palettised path keeps ONE full-size hold by design: the 8-to-32-bit
    lookup that makes it scalable at all (0.22 ms for the real 850x475 D-RAP
    map here, ~15 ms on the Pi; tens of ms at this test's 11 MP), which is
    that picture's full-size convert(). Any other full-size convert, a
    convert(24) or a second convert(), is a hold of about the same length in
    a call of its own; the GIL changes hands between calls, so the worst
    stall cannot tell one hold from two. For png8 the measure is therefore
    all the time this thread lost, against the lookup's own, plus a few ms
    for the prep's other stalls, which do not shrink with the lookup (with
    huge pages the lookup takes ~16 ms here, not ~33).

    On a shared machine: the test pins itself to an idle CPU and runs a
    calibration before and after every prep (the one after a prep is the one
    before the next). A prep counts only when the calibrations on either
    side of it agree within a quarter, and it is judged against their mean.
    Load from another process that stays is in both calibrations and in the
    prep, so it scales the bound and the prep together; load that starts or
    stops for good during a prep shows as a mismatch between them, and that
    prep does not count. Load that drops out for some or all of a prep and
    is back by the calibration after it does not show: that prep ran lighter
    than its bound assumes, so a broken prep can pass it (another session's
    0.1 s sleep in _quiet_cpu is enough). So two preps that count must be
    within their bounds, or the only one when just one counts. A step that
    holds the GIL fails every prep measured under steady load, and it takes
    such a drop-out in two preps of one case (in the only one that counts)
    to pass it; a stall from elsewhere that lands on a prep fails that prep
    alone, and it takes stalls on all but one of the preps that count (on
    the only one) to fail correct code. With no prep that counts, the test
    skips as too busy to measure.

    (The first version's bound, a quarter of the prep's own time, let decode
    and scale time hide a full-size convert of the MUF map and never caught a
    second full-size step on the palettised path.)"""
    if not hasattr(os, 'sched_setaffinity'):
        pytest.skip('needs CPU affinity to emulate a single core')
    raw = _big(kind)
    decoded = hp._decode_image(raw)
    png8 = kind == 'png8'

    def calibrate():
        """(what the bound is built from, the worst single stall)."""
        _ms, worst, total = _lateness_while(lambda: decoded.convert(template))
        return (total if png8 else worst), worst

    saved = os.sched_getaffinity(0)
    os.sched_setaffinity(0, {_quiet_cpu(saved)})
    preps = []          # (calibration before, prep, calibration after, ms)
    try:
        before = calibrate()
        for _prep in range(_GIL_PREPS):
            prep_ms, prep_worst, prep_total = _lateness_while(
                lambda: hp._prepare_image(raw, policy, box, template))
            after = calibrate()
            preps.append((before, prep_total if png8 else prep_worst, after,
                          prep_ms))
            before = after
    finally:
        os.sched_setaffinity(0, saved)
    hold = min(min(b[1], a[1]) for b, _prep, a, _ms in preps)
    if hold < 10.0:
        pytest.skip('a full-size convert of the %s stalls the render thread '
                    'only %.1f ms here: too little to tell from the stalls '
                    'the prep is allowed' % (kind, hold))
    steady = [((b[0] + a[0]) / 2.0, prep, ms) for b, prep, a, ms in preps
              if max(b[0], a[0]) <= 1.25 * min(b[0], a[0])]
    if not steady:
        pytest.skip('too busy to measure: no prep had calibrations that '
                    'agreed on both sides of it')

    def bound(cal):
        return cal * 1.5 + 8.0 if png8 else cal * 0.5 + 2.0

    # Two preps that count must be within their bounds, or the only one when
    # just one counts (the docstring says why): judge the need-th best, by
    # how far inside its bound it came.
    need = min(2, len(steady))
    cal, prep, prep_ms = sorted(
        steady, key=lambda p: p[1] - bound(p[0]))[need - 1]
    assert prep < bound(cal), (
        ('the render thread lost %.0f ms during a %.0f ms palettised prep; '
         'its one full-size lookup costs %.0f ms, so another full-size step '
         'is holding the GIL') if png8 else
        ('the render thread fell %.0f ms behind during a %.0f ms prep: a step '
         'in _prepare_image is holding the GIL (a full-size convert() of this '
         'picture costs %.0f ms of it here)')) % (prep, prep_ms, cal)


# ------------------------------------------------------------ _ImageStore

_BOXES_SMALL = {'enlil': ('contain', (100, 80)),
                'muf-map': ('width', (200, 400)),
                'real-drap': ('contain', (100, 80))}


def test_the_store_serves_nothing_until_a_job_lands(display):
    store = hp._ImageStore(hp._ImagePrep(threaded=True))
    d = _Data(images={'enlil': _img('jpeg')}, fetched={'enlil': 1.0})
    try:
        store.sync(d, _BOXES_SMALL)
        # Results are filed only by collect(), on the render thread: until it
        # runs there is nothing to serve, however fast the worker was.
        assert store.surface(d, 'enlil') is None
        deadline = _real_time.monotonic() + 20
        while store.surface(d, 'enlil') is None:
            assert _real_time.monotonic() < deadline
            store.collect(d)
            _real_time.sleep(0.005)
        assert store.surface(d, 'enlil').get_size() == (100, 62)
        assert store.stamp_of('enlil') == 1.0
    finally:
        store.prep.stop()


def test_a_superseded_result_is_dropped(display):
    class Manual(object):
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
            return 0

    prep = Manual()
    store = hp._ImageStore(prep)
    d = _Data(images={'enlil': _img('jpeg')}, fetched={'enlil': 1.0})
    store.sync(d, _BOXES_SMALL)
    d.images = {'enlil': _img('jpeg2')}
    d.image_fetched_at = {'enlil': 2.0}
    store.sync(d, _BOXES_SMALL)
    assert [j[1] for j in prep.jobs] == [1.0, 2.0]
    old = pygame.Surface((100, 62))
    new = pygame.Surface((100, 62))
    prep.out = [('enlil', 1.0, 'contain', (100, 80), old, 9.0)]
    store.collect(d)
    assert store.surface(d, 'enlil') is None, 'a stale result was filed'
    prep.out = [('enlil', 2.0, 'contain', (100, 80), new, 9.0)]
    store.collect(d)
    assert store.surface(d, 'enlil') is new


class _ManualPrep(object):
    """A prep whose results arrive only when a test hands them over."""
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


def test_a_job_in_flight_is_not_requested_again(display):
    """Threaded, a result lands frames after its request, and the store
    resyncs every second meanwhile; each resync must not queue the same
    payload again (the worker would decode it twice)."""
    prep = _ManualPrep()
    store = hp._ImageStore(prep)
    d = _Data(images={'enlil': _img('jpeg')}, fetched={'enlil': 1.0})
    boxes = {'enlil': ('contain', (100, 80))}
    for t in range(6):
        store.update(d, boxes, float(t))
    assert len(prep.jobs) == 1


def test_a_payload_that_already_failed_is_not_handed_to_a_new_store(display):
    hp._decode_failed_ts['enlil'] = 1.0
    prep = _ManualPrep()
    store = hp._ImageStore(prep)
    d = _Data(images={'enlil': b'junk'}, fetched={'enlil': 1.0})
    store.sync(d, {'enlil': ('contain', (100, 80))})
    assert prep.jobs == []
    d.image_fetched_at = {'enlil': 2.0}             # a new payload: try it
    store.sync(d, {'enlil': ('contain', (100, 80))})
    assert [j[1] for j in prep.jobs] == [2.0]


def test_a_superseded_failure_does_not_drop_the_newer_payload(display):
    """mark_image_undecodable DROPS the key's bytes. Run for a payload that
    has already been replaced, it would throw away the good one."""
    prep = _ManualPrep()
    store = hp._ImageStore(prep)
    d = _Data(images={'enlil': b'junk'}, fetched={'enlil': 1.0})
    store.sync(d, _BOXES_SMALL)
    d.images = {'enlil': _img('jpeg')}
    d.image_fetched_at = {'enlil': 2.0}
    store.sync(d, _BOXES_SMALL)
    prep.out = [('enlil', 1.0, 'contain', (100, 80), None, 5.0)]
    store.collect(d)
    assert d.marked == [], 'a superseded failure reported the newer payload'
    assert 'enlil' not in hp._decode_failed_ts
    assert store.in_flight('enlil')
    good = pygame.Surface((100, 62))
    prep.out = [('enlil', 2.0, 'contain', (100, 80), good, 5.0)]
    store.collect(d)
    assert store.surface(d, 'enlil') is good
    assert not store.in_flight('enlil')


def test_a_box_that_changes_back_mid_job_keeps_the_right_picture(display):
    prep = _ManualPrep()
    store = hp._ImageStore(prep)
    d = _Data(images={'enlil': _img('jpeg')}, fetched={'enlil': 1.0})
    small = {'enlil': ('contain', (100, 80))}
    big = {'enlil': ('contain', (300, 300))}
    store.sync(d, small)
    first = pygame.Surface((100, 62))
    prep.out = [('enlil', 1.0, 'contain', (100, 80), first, 5.0)]
    store.collect(d)
    store.sync(d, big)                      # a job for the big box starts
    store.sync(d, small)                    # ... and the box changes back
    assert len(prep.jobs) == 2
    prep.out = [('enlil', 1.0, 'contain', (300, 300),
                 pygame.Surface((300, 187)), 5.0)]
    store.collect(d)
    assert store.surface(d, 'enlil') is first, (
        'the in-flight big-box result replaced the picture the panel uses')
    assert not store.in_flight('enlil')


def test_in_flight_tracks_the_newest_request(display):
    prep = _ManualPrep()
    store = hp._ImageStore(prep)
    d = _Data(images={'enlil': b'junk'}, fetched={'enlil': 1.0})
    assert not store.in_flight('enlil')
    store.sync(d, _BOXES_SMALL)
    assert store.in_flight('enlil')
    prep.out = [('enlil', 1.0, 'contain', (100, 80), None, 5.0)]
    store.collect(d)
    assert not store.in_flight('enlil'), 'a failed job is not still in flight'


def test_stop_waits_for_a_job_in_flight(display, template, monkeypatch):
    gate = threading.Event()
    started = threading.Event()
    real = hp._prepare_image

    def slow(raw, policy, box, tmpl=None):
        started.set()
        gate.wait(10)
        return real(raw, policy, box, tmpl)

    monkeypatch.setattr(hp, '_prepare_image', slow)
    prep = hp._ImagePrep(threaded=True, template=template)
    prep.request('enlil', 1.0, 'contain', (50, 50), _img('jpeg'))
    assert started.wait(10)
    threading.Timer(0.2, gate.set).start()
    t0 = _real_time.monotonic()
    prep.stop(join_timeout=10.0)
    assert not prep._thread.is_alive(), 'stop() returned with the job running'
    assert _real_time.monotonic() - t0 >= 0.15


def _solid_png(rgb, size=(120, 80)):
    s = pygame.Surface(size)
    s.fill(rgb)
    return _encode(s, 'png')


@pytest.mark.parametrize('seed', [1, 2, 3])
def test_threaded_store_settles_on_the_last_bytes_whatever_the_interleaving(
        display, seed):
    """The real worker and the real data layer, a data thread refetching
    random payloads (same, new, undecodable) while the render side syncs,
    collects, and now and then changes boxes. When the data goes quiet,
    every key must show the colour of its LAST good payload at the CURRENT
    box — or be memoised as failed at its current stamp. Adapted from the
    1.0.12 review's stress script."""
    rnd = random.Random(seed)
    colours = [(200, 0, 0), (0, 200, 0), (0, 0, 200)]
    pays = [_solid_png(c) for c in colours] + [b'garbage-not-an-image']
    keys = ['enlil', 'drap', 'real-drap', 'muf-map', 'solar-image']
    paths = dict((k, hd.HamClockData._IMAGE_ENDPOINTS[k]) for k in keys)
    boxsets = [dict((k, ('width' if k == 'muf-map' else 'contain', (60, 40)))
                    for k in keys),
               dict((k, ('width' if k == 'muf-map' else 'contain', (90, 50)))
                    for k in keys)]
    d = hd.HamClockData()
    current = {}
    d._fetch_binary = lambda path: current.get(path)
    prep = hp._ImagePrep(threaded=True,
                         template=pygame.Surface((1, 1)).convert())
    store = hp._ImageStore(prep)
    boxes = boxsets[0]
    mono = [0.0]
    stop = threading.Event()
    drng = random.Random(seed + 100)

    def data_thread():
        while not stop.is_set():
            k = drng.choice(keys)
            current[paths[k]] = drng.choice(pays)
            d.refresh_images([k])
            _real_time.sleep(drng.random() * 0.004)

    t = threading.Thread(target=data_thread)
    t.start()
    try:
        for _ in range(300):
            if rnd.random() < 0.03:
                boxes = boxsets[rnd.randrange(2)]
            mono[0] += 0.1
            store.update(d, boxes, mono[0])
            for k in keys:
                store.surface(d, k)
            _real_time.sleep(rnd.random() * 0.003)
    finally:
        stop.set()
        t.join()
    final = {}
    for k in keys:
        final[k] = rnd.randrange(3)
        current[paths[k]] = pays[final[k]]
    d.refresh_images(keys)
    deadline = _real_time.monotonic() + 30
    try:
        while True:
            assert _real_time.monotonic() < deadline, 'never settled'
            mono[0] += 0.1
            store.update(d, boxes, mono[0])
            if (prep.pending() == 0 and not prep._done
                    and not any(store.in_flight(k) for k in keys)):
                break
            _real_time.sleep(0.005)
        for k in keys:
            s = store.surface(d, k)
            assert s is not None, '%s served nothing' % k
            policy, box = boxes[k]
            fit = (hp._fit_width(120, 80, box[0]) if policy == 'width'
                   else hp._fit_contain(120, 80, box[0], box[1]))
            assert s.get_size() == fit, (k, s.get_size(), fit)
            got = tuple(s.get_at((s.get_width() // 2, s.get_height() // 2)))[:3]
            # smoothscale's shrink filter truncates in fixed point (a solid
            # 200 comes out 198); the payload colours are 200 apart.
            assert all(abs(a - b) <= 6 for a, b in zip(got, colours[final[k]])), (
                '%s shows %s, its last payload is %s'
                % (k, got, colours[final[k]]))
    finally:
        prep.stop(join_timeout=5.0)


def test_a_map_drawn_while_still_being_prepared_comes_back_in_15_s(
        tmp_path, monkeypatch):
    """The real loop with a worker whose jobs finish only when this test
    says. The MUF panel first paints with the map still in flight; once the
    map is ready it must come back on the image panels' 15 s grid (x.75)
    with the map — not wait out its 60 s slot as 1.0.11's schedule would."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import test_render_loop_schedule as rls

    class Held(object):
        threaded = True

        def __init__(self):
            self.jobs = []
            self.out = []
            self.template = None

        def request(self, *job):
            self.jobs.append(job)

        def collect(self):
            out, self.out = self.out, []
            return out

        def pending(self):
            return len(self.jobs)

        def stop(self, join_timeout=None):
            pass

        def finish(self):
            for job in self.jobs:
                self.out.append(hp._run_image_job(job, self.template))
            self.jobs = []

    held = Held()

    def make():
        held.template = pygame.Surface((1, 1)).convert()
        hp._image_prep_live[0] = held
        return held

    monkeypatch.setattr(hp, '_new_image_prep', make)
    run = rls._Run(rls.SMALL, stop=40.0)
    run.at(3.0, 'jobs finish', held.finish)
    run.run(tmp_path)
    run.assert_ran()
    draws = [(run.frames[f][1] - run.epoch, rect) for f, _st, rect in run.muf_draws]
    assert draws[0][1] is None, 'the first paint already had a map'
    with_map = [(t, r) for t, r in draws if r is not None]
    assert with_map, 'the map never reached the panel: %r' % (draws,)
    t = with_map[0][0]
    slot = hp._next_due('muf_text', run.epoch + 3.0, run.epoch,
                        hp._CADENCE_S_PREPARING['muf_text'],
                        hp._NO_IMAGE_SHIFT_S) - run.epoch
    assert slot < 20.0
    assert slot <= t < slot + rls.MAX_FRAME_S + 1e-6, (
        'the map came back at %.2f s; its 15 s slot was %.2f s' % (t, slot))


def test_the_preparing_retries_have_slots_of_their_own():
    """_CADENCE_S_PREPARING brings a panel back on a 15 s grid at x.75. No
    two of those slots may coincide (two slow panels in one upload), and
    none may be slower than the panel's own cadence; x.75 keeps them off
    every 60 s panel's x.25, the header's whole second and the status bar's
    half second."""
    prep = hp._CADENCE_S_PREPARING
    assert set(prep) == {'sdo', 'propagation', 'muf_text'}
    for name, cad in prep.items():
        assert 0 < cad < hp._CADENCE_S[name]
    # Every actual slot over ten minutes, from _next_due itself: comparing
    # phases alone misses two different cadences meeting on a later slot.
    owner = {}
    for name, cad in prep.items():
        t = 0.0
        while t < 600.0:
            t = hp._next_due(name, t, 0.0, cad, hp._NO_IMAGE_SHIFT_S)
            assert abs((t % 1.0) - 0.75) < 1e-9, (name, t)
            key = round(t, 6)
            assert key not in owner, (
                '%s and %s both retry at %.2f s' % (owner[key], name, t))
            owner[key] = name


def test_a_byte_identical_refetch_is_not_prepared_again(display, monkeypatch):
    """End to end through the real data layer: a refetch that brings the
    same bytes moves image_fetched_at but not image_changed_at, and the
    store asks for nothing; different bytes are prepared at once."""
    clock = [1000.0]

    class T(object):
        @staticmethod
        def time():
            return clock[0]

        sleep = staticmethod(_real_time.sleep)

    monkeypatch.setattr(hd, 'time', T)
    payload = {'/api/enlil': _img('jpeg')}
    d = hd.HamClockData()
    monkeypatch.setattr(d, '_fetch_binary', lambda path: payload.get(path))
    calls = []
    real = hp._prepare_image
    monkeypatch.setattr(hp, '_prepare_image',
                        lambda *a, **kw: (calls.append(a[1:3]),
                                          real(*a, **kw))[1])
    store = _inline_store()
    boxes = {'enlil': ('contain', (100, 80))}

    d.refresh_images(['enlil'])
    store.update(d, boxes, 0.0)
    first = store.surface(d, 'enlil')
    assert first is not None and len(calls) == 1

    clock[0] = 1900.0
    # Equal bytes in a NEW object, as every real fetch returns: bytes(b) is b
    # in CPython, so only a copy through bytearray tests the comparison.
    payload['/api/enlil'] = bytes(bytearray(_img('jpeg')))
    assert payload['/api/enlil'] is not d.images['enlil']
    d.refresh_images(['enlil'])
    assert d.image_fetched_at['enlil'] == 1900.0
    assert d.image_changed_at['enlil'] == 1000.0
    store.update(d, boxes, 1.0)
    store.update(d, boxes, 5.0)                     # past the 1 s resync too
    assert len(calls) == 1, 'identical bytes were decoded again'
    assert store.surface(d, 'enlil') is first

    clock[0] = 2800.0
    payload['/api/enlil'] = _img('jpeg2')
    d.refresh_images(['enlil'])
    assert d.image_changed_at['enlil'] == 2800.0
    store.update(d, boxes, 6.0)
    assert len(calls) == 2
    assert store.surface(d, 'enlil') is not first


def test_a_new_box_is_prepared_and_the_old_size_is_not_served(display):
    store = _inline_store()
    d = _Data(images={'enlil': _img('jpeg')}, fetched={'enlil': 1.0})
    store.sync(d, {'enlil': ('contain', (100, 80))})
    store.collect(d)
    assert store.surface(d, 'enlil').get_size() == (100, 62)
    store.boxes = {'enlil': ('contain', (300, 300))}
    assert store.surface(d, 'enlil') is None
    store.sync(d, {'enlil': ('contain', (300, 300))})
    store.collect(d)
    assert store.surface(d, 'enlil').get_size() == (300, 187)


def test_update_only_resyncs_on_change_or_once_a_second(display, monkeypatch):
    store = _inline_store()
    d = _Data(images={'enlil': _img('jpeg')}, fetched={'enlil': 1.0})
    syncs = []
    real = hp._ImageStore.sync
    monkeypatch.setattr(hp._ImageStore, 'sync',
                        lambda self, *a: (syncs.append(1), real(self, *a))[1])
    boxes = {'enlil': ('contain', (100, 80))}
    store.update(d, boxes, 10.0)
    for t in (10.1, 10.2, 10.5, 10.9):
        store.update(d, boxes, t)
    assert len(syncs) == 1
    store.update(d, boxes, 11.0)
    assert len(syncs) == 2
    d.images = dict(d.images)                       # what refresh_images does
    store.update(d, boxes, 11.1)
    assert len(syncs) == 3
    store.update(d, dict(boxes), 11.2)              # a new layout
    assert len(syncs) == 4


def test_sync_reads_bytes_and_stamps_under_the_data_lock(display):
    """The data thread swaps images and its two stamp dicts as separate
    assignments; sync must read all three inside data.lock()."""
    class Locked(_Data):
        held = False
        checking = False

        def lock(self):
            outer = self

            class Ctx(object):
                def __enter__(self):
                    outer.held = True

                def __exit__(self, *exc):
                    outer.held = False

            return Ctx()

        def __getattribute__(self, name):
            if (name in ('images', 'image_fetched_at', 'image_changed_at')
                    and object.__getattribute__(self, 'checking')
                    and not object.__getattribute__(self, 'held')):
                raise AssertionError('%s read without the lock' % name)
            return object.__getattribute__(self, name)

    d = Locked(images={'enlil': _img('jpeg')}, fetched={'enlil': 1.0},
               changed={'enlil': 1.0})
    store = _inline_store()
    d.checking = True
    try:
        store.sync(d, {'enlil': ('contain', (100, 80))})
    finally:
        d.checking = False
    store.collect(d)
    assert store.surface(d, 'enlil') is not None


def test_a_failed_payload_is_reported_once_and_not_retried_at_its_stamp(
        display, monkeypatch):
    calls = []
    real = hp._decode_image
    monkeypatch.setattr(hp, '_decode_image',
                        lambda b: (calls.append(1), real(b))[1])
    store = _inline_store()
    d = _Data(images={'enlil': b'not an image'}, fetched={'enlil': 7.0})
    for t in range(12):
        store.update(d, {'enlil': ('contain', (100, 80))}, float(t))
    assert len(calls) == 1
    assert d.marked == ['enlil']
    assert hp._decode_failed_ts['enlil'] == 7.0
    assert hp._image_prep_stats['failed'] >= 1


def test_status_text_compares_the_failure_memo_with_the_changed_stamp(display):
    """The memo is stamped with _image_stamp, which is now when the bytes
    CHANGED; comparing it with image_fetched_at would hide the 'not
    readable' line after any byte-identical refetch."""
    d = _Data(images={'drap': b'x'}, fetched={'drap': 500.0},
              changed={'drap': 100.0}, refresh=500.0)
    hp._decode_failed_ts['drap'] = 100.0
    assert 'not readable' in hp._image_status_text(d, 'drap')


def test_image_stamp_prefers_the_changed_stamp_and_degrades_gracefully():
    assert hp._image_stamp(_Data(fetched={'k': 9.0}, changed={'k': 3.0}), 'k') == 3.0
    assert hp._image_stamp(_Data(fetched={'k': 9.0}, changed={}), 'k') == 9.0
    assert hp._image_stamp(_Data(fetched={'k': 9.0}), 'k') == 9.0
    d = _Data(fetched={'k': 9.0}, refresh=4.0)
    d.image_changed_at = 'not a dict'
    assert hp._image_stamp(d, 'k') == 9.0
    assert hp._image_stamp(_Data(refresh=4.0), 'k') == 4.0


def test_the_image_boxes_are_the_rects_the_loop_draws_into(display):
    for size in ((720, 450), (1440, 900)):
        fonts = hp._make_fonts(size)
        layout = hp._get_layout(size)
        boxes = hp._image_boxes(layout, fonts)
        sdo = hp._panel_inner_rect(layout['sdo'])
        muf = hp._panel_inner_rect(layout['muf'])
        inner = hp._panel_inner_rect(layout['propagation'])
        tab_h = max(20, fonts['panel'].get_height() + 6)
        prop = (inner.w, inner.h - tab_h - 4)
        assert boxes['solar-image'] == ('contain', sdo.size)
        assert boxes['muf-map'] == ('width', muf.size)
        for tab in hp.PROP_TABS:
            assert boxes[hp.PROP_TAB_IMAGE_KEY[tab]] == ('contain', prop)


# ----------------------------------------------------------- the data layer

def test_changed_at_moves_only_when_the_bytes_do(monkeypatch):
    clock = [100.0]

    class T(object):
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(hd, 'time', T)
    payload = {'/api/drap': b'one'}
    d = hd.HamClockData()
    assert d.image_changed_at == {}
    monkeypatch.setattr(d, '_fetch_binary', lambda path: payload.get(path))
    d.refresh_images(['drap'])
    assert d.image_changed_at == {'drap': 100.0}
    clock[0] = 200.0
    payload['/api/drap'] = bytes(bytearray(b'one'))     # equal, new object
    assert payload['/api/drap'] is not d.images['drap']
    d.refresh_images(['drap'])
    assert d.image_fetched_at['drap'] == 200.0
    assert d.image_changed_at['drap'] == 100.0
    clock[0] = 300.0
    payload['/api/drap'] = b'two'
    d.refresh_images(['drap'])
    assert d.image_changed_at['drap'] == 300.0
    # A payload the client could not decode is dropped. The same bytes
    # arriving again within one slow interval are a failed attempt: not
    # published, not decoded again, and the backoff climbs. After the
    # interval they are tried once more (the failure may not have been the
    # bytes' fault), and then they are a new payload with a new stamp.
    d.mark_image_undecodable('drap')
    clock[0] = 400.0
    payload['/api/drap'] = bytes(bytearray(b'two'))
    d.refresh_images(['drap'])
    assert 'drap' not in d.images
    assert d.image_changed_at['drap'] == 300.0
    assert d.image_fail_streak['drap'] == 2
    clock[0] = 300.0 + d._image_interval + 1.0
    d.refresh_images(['drap'])
    assert d.images['drap'] == b'two'
    assert d.image_changed_at['drap'] == clock[0]


def test_refresh_images_publishes_the_bytes_before_their_stamps(monkeypatch):
    order = []

    class Spy(hd.HamClockData):
        def __setattr__(self, name, value):
            if name in ('images', 'image_fetched_at', 'image_changed_at'):
                order.append(name)
            object.__setattr__(self, name, value)

    d = Spy()
    monkeypatch.setattr(d, '_fetch_binary', lambda path: b'bytes')
    del order[:]
    d.refresh_images(['enlil'])
    assert order == ['images', 'image_fetched_at', 'image_changed_at']


# --------------------------------------------------------- the render loop

def test_the_render_loop_never_prepares_an_image_on_its_own_thread(
        tmp_path, monkeypatch):
    """The real loop, threaded as on the Pi: every _prepare_image call comes
    from the worker, and once the worker has drained, the image panels that
    had nothing to show at first paint show their pictures."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import test_render_loop_schedule as rls
    monkeypatch.delenv('HAMCLOCK_IMAGE_PREP', raising=False)
    callers = []
    real = hp._prepare_image

    def spy(*a, **kw):
        callers.append(threading.current_thread().name)
        return real(*a, **kw)

    monkeypatch.setattr(hp, '_prepare_image', spy)
    drawn = []
    real_draw = hp.draw_image

    def draw_spy(screen, rect, surface, *a, **kw):
        drawn.append((run.clock.rel, pygame.Rect(rect), surface is not None))
        return real_draw(screen, rect, surface, *a, **kw)

    monkeypatch.setattr(hp, 'draw_image', draw_spy)
    # Past the first 60 s redraw of every slow panel, so each image panel
    # draws again after the drain whether or not the worker happened to beat
    # the first paint.
    run = rls._Run(rls.SMALL, stop=65.0)

    def drain():
        prep = hp._image_prep_live[0]
        assert prep is not None and prep.threaded
        deadline = _real_time.monotonic() + 30
        while prep.pending() and _real_time.monotonic() < deadline:
            _real_time.sleep(0.005)
        assert prep.pending() == 0

    run.at(1.0, 'drain', drain)
    run.run(tmp_path)
    run.assert_ran()
    assert callers, 'nothing was prepared'
    assert set(callers) == {'hamclock-imgprep'}, set(callers)
    fonts = hp._make_fonts(rls.SMALL)
    layout = hp._get_layout(rls.SMALL)
    prop = hp._prop_image_rect(hp._panel_inner_rect(layout['propagation']),
                               fonts)
    sdo = hp._panel_inner_rect(layout['sdo'])
    for rect in (prop, sdo):
        late = [ok for rel, r, ok in drawn if r == rect and rel > 1.5]
        assert late and all(late), (
            'after the worker drained, %s drew without its image' % (rect,))


# ------------------------------------------------------------- the report

def test_ntp_last_sync_age_reads_timesyncds_stamp(tmp_path, monkeypatch):
    f = tmp_path / 'synchronized'
    f.write_text('')
    now = _real_time.time()
    os.utime(str(f), (now - 123.4, now - 123.4))
    monkeypatch.setattr(hp, '_TIMESYNC_SYNCED', str(f))
    age = hp._ntp_last_sync_age_s()
    assert 123.0 <= age <= 126.0


def test_ntp_last_sync_age_is_none_without_timesyncd(tmp_path, monkeypatch):
    monkeypatch.setattr(hp, '_TIMESYNC_SYNCED', str(tmp_path / 'absent'))
    assert hp._ntp_last_sync_age_s() is None


def test_a_negative_sync_age_means_the_clock_went_back_after_the_sync(
        tmp_path, monkeypatch):
    f = tmp_path / 'synchronized'
    f.write_text('')
    now = _real_time.time()
    os.utime(str(f), (now + 9.5, now + 9.5))
    monkeypatch.setattr(hp, '_TIMESYNC_SYNCED', str(f))
    assert hp._ntp_last_sync_age_s() < -9.0


def test_the_report_carries_the_sync_age_and_the_prep_stats(
        display, tmp_path, monkeypatch):
    f = tmp_path / 'synchronized'
    f.write_text('')
    monkeypatch.setattr(hp, '_TIMESYNC_SYNCED', str(f))
    store = _inline_store()
    hp._image_prep_live[0] = store.prep
    hp._image_prep_stats.update(jobs=0, failed=0, last_ms=None, max_ms=None)
    d = _Data(images={'enlil': _img('jpeg'), 'drap': b'junk'},
              fetched={'enlil': 1.0, 'drap': 1.0})
    store.update(d, {'enlil': ('contain', (100, 80)),
                     'drap': ('contain', (100, 80))}, 0.0)
    payload = hp._collect_telemetry(
        display, d, settings={'device_id': '0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0'},
        settings_path=str(tmp_path / 's.json'), screenshot=False,
        defer_server=True)
    age = payload['host']['ntp_last_sync_age_s']
    assert isinstance(age, float) and -1.0 <= age < 60.0
    ip = payload['perf']['image_prep']
    assert set(ip) == {'threaded', 'jobs', 'failed', 'pending', 'last_ms',
                       'max_ms'}
    assert ip['threaded'] is False and ip['pending'] == 0
    assert ip['jobs'] == 2 and ip['failed'] == 1
    assert isinstance(ip['last_ms'], float) and isinstance(ip['max_ms'], float)


def test_a_tab_shown_while_its_new_picture_is_prepared_comes_back_in_15_s(
        tmp_path, monkeypatch):
    """The review's case: a tab's picture changes, and the tab comes up while
    the new one is still being prepared. The panel shows the previous
    picture — and must come back on the faster retry grid with the new one,
    not hold the old one until its next 60 s slot."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import test_render_loop_schedule as rls

    class Held(object):
        threaded = True

        def __init__(self):
            self.jobs = []
            self.out = []
            self.template = None

        def request(self, *job):
            self.jobs.append(job)

        def collect(self):
            out, self.out = self.out, []
            return out

        def pending(self):
            return len(self.jobs)

        def stop(self, join_timeout=None):
            pass

        def finish(self):
            for job in self.jobs:
                self.out.append(hp._run_image_job(job, self.template))
            self.jobs = []

    held = Held()

    def make():
        held.template = pygame.Surface((1, 1)).convert()
        hp._image_prep_live[0] = held
        return held

    monkeypatch.setattr(hp, '_new_image_prep', make)
    red = rls._png((480, 480), rls.RED)
    # The first advance is the first propagation grid slot TAB_CYCLE_S on
    # (96.25 s here, not 60): run well past it.
    epoch = float(int(rls.WALL0))
    advance = hp._next_tab_at(epoch, epoch, hp.TAB_CYCLE_S) - epoch
    run = rls._Run(rls.SMALL, stop=advance + 30.0)
    fonts = hp._make_fonts(rls.SMALL)
    layout = hp._get_layout(rls.SMALL)
    prop = hp._prop_image_rect(hp._panel_inner_rect(layout['propagation']),
                               fonts)
    seen = []                                   # (sched s, centre colour)
    real_draw = hp.draw_image

    def draw_spy(screen, rect, surface, *a, **kw):
        if pygame.Rect(rect) == prop and surface is not None:
            c = surface.get_at((surface.get_width() // 2,
                                surface.get_height() // 8))[:3]
            seen.append((run.clock.wall() - run.epoch, tuple(c)))
        return real_draw(screen, rect, surface, *a, **kw)

    monkeypatch.setattr(hp, 'draw_image', draw_spy)

    def new_aurora_picture():
        d = run.data
        images = dict(d.images)
        images['drap'] = red                    # the AURORA tab's feed
        stamps = dict(d.image_fetched_at)
        stamps['drap'] = run.clock.wall()
        d.images, d.image_fetched_at = images, stamps
        d.last_image_refresh = run.clock.wall()

    assert run.epoch == epoch
    run.at(3.0, 'first pictures ready', held.finish)
    run.at(advance - 10.0, 'aurora refetched', new_aurora_picture)
    run.at(advance + 5.0, 'new aurora ready', held.finish)
    run.run(tmp_path)
    run.assert_ran()
    assert hp.PROP_TABS[1] == 'aurora' and hp.PROP_TAB_IMAGE_KEY['aurora'] == 'drap'
    def near(c, ref):
        # smoothscale's shrink filter truncates (90 comes out 88).
        return all(abs(a - b) <= 6 for a, b in zip(c, tuple(ref)[:3]))

    at_advance = [c for t, c in seen if advance <= t < advance + 1.0]
    assert at_advance and near(at_advance[0], rls.GREEN), (
        'the tab came up with %r; the new picture was still in flight, so it '
        'should have shown the previous one' % (at_advance,))
    retry = hp._next_due('propagation', run.epoch + advance + 5.0, run.epoch,
                         hp._CADENCE_S_PREPARING['propagation'],
                         hp._NO_IMAGE_SHIFT_S) - run.epoch
    reds = [t for t, c in seen if near(c, rls.RED)]
    assert reds, 'the new AURORA picture never reached the panel: %r' % seen
    assert retry <= reds[0] < retry + rls.MAX_FRAME_S + 1e-6, (
        'the new picture arrived at %.2f s; the retry slot was %.2f s (the '
        'next 60 s slot would be much later)' % (reds[0], retry))


# ---------------------------------- an undecodable feed, end to end (review)

def test_a_feed_that_turns_to_junk_keeps_its_last_picture_and_backs_off(
        display, monkeypatch):
    """The real data layer and the real store through an upstream fault: the
    local server starts handing out a body that is not an image (an HTML
    error page cached as one). 1.0.11 kept the last good picture up,
    labelled 'no data yet' (its decoder dropped the bytes before the label
    was worked out); 1.0.12 as first written blanked the panel and refetched
    and re-decoded the junk every ~5 s, each 'successful' fetch resetting
    the backoff. Now: the picture stays, the label says why, identical junk is a
    failed attempt (no publish, no decode, the backoff climbs), and the next
    real picture replaces it."""
    clock = [1000.0]

    class T(object):
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(hd, 'time', T)
    junk = b'<html><body>503 Service Unavailable</body></html>'
    payload = {'/api/enlil': _img('jpeg')}
    d = hd.HamClockData()
    monkeypatch.setattr(d, '_fetch_binary', lambda path: payload.get(path))
    preps = []
    real = hp._prepare_image
    monkeypatch.setattr(hp, '_prepare_image',
                        lambda *a, **kw: (preps.append(1), real(*a, **kw))[1])
    store = _inline_store()
    boxes = {'enlil': ('contain', (100, 80))}
    mono = [0.0]

    def frame():
        mono[0] += 1.1                      # past the 1 s resync every time
        store.update(d, boxes, mono[0])

    d.refresh_images(['enlil'])
    frame()
    good = store.surface(d, 'enlil')
    assert good is not None and len(preps) == 1

    clock[0] = 1900.0                       # the feed turns to junk
    payload['/api/enlil'] = junk
    d.refresh_images(['enlil'])
    frame()
    assert len(preps) == 2
    assert 'enlil' not in d.images, 'the data layer keeps undecodable bytes'
    assert store.surface(d, 'enlil') is good, (
        'the panel went blank instead of keeping its last good picture')
    assert 'not readable' in hp._image_status_text(d, 'enlil')
    assert d.image_fail_streak['enlil'] == 1
    assert d.image_next_due['enlil'] == 1900.0 + hd.HamClockData.IMAGE_RETRY_BACKOFF[0]

    for n in range(2, 6):                   # the same junk, refetched
        clock[0] = d.image_next_due['enlil']
        payload['/api/enlil'] = bytes(bytearray(junk))     # a new object
        d.refresh_images(['enlil'])
        frame()
        assert 'enlil' not in d.images, 'identical junk was published again'
        assert d.image_fail_streak['enlil'] == n
        backoff = hd.HamClockData.IMAGE_RETRY_BACKOFF
        assert d.image_next_due['enlil'] == clock[0] + backoff[min(n, len(backoff)) - 1]
        assert store.surface(d, 'enlil') is good
    assert len(preps) == 2, 'identical junk was handed to the decoder again'

    clock[0] = d.image_next_due['enlil']    # the feed recovers
    payload['/api/enlil'] = _img('jpeg2')
    d.refresh_images(['enlil'])
    frame()
    new = store.surface(d, 'enlil')
    assert new is not None and new is not good and len(preps) == 3
    assert d.image_fail_streak['enlil'] == 0
    assert 'not readable' not in (hp._image_status_text(d, 'enlil') or '')
    assert d._undecodable == {}


def test_a_stale_failure_verdict_drops_nothing(monkeypatch):
    """mark_image_undecodable with the stamp of a payload that has since been
    replaced must leave the new bytes, the streak and the schedule alone."""
    clock = [500.0]

    class T(object):
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(hd, 'time', T)
    payload = {'/api/drap': b'first'}
    d = hd.HamClockData()
    monkeypatch.setattr(d, '_fetch_binary', lambda path: payload.get(path))
    d.refresh_images(['drap'])
    old_stamp = d.image_changed_at['drap']
    clock[0] = 600.0
    payload['/api/drap'] = b'second'
    d.refresh_images(['drap'])
    due = d.image_next_due['drap']
    d.mark_image_undecodable('drap', stamp=old_stamp)
    assert d.images['drap'] == b'second'
    assert d.image_fail_streak['drap'] == 0
    assert d.image_next_due['drap'] == due
    # The current payload's own verdict still counts.
    d.mark_image_undecodable('drap', stamp=d.image_changed_at['drap'])
    assert 'drap' not in d.images and d.image_fail_streak['drap'] == 1


def test_the_tab_cycle_keeps_a_tab_whose_last_picture_is_still_shown():
    class D(object):
        images = {'real-drap': b'x', 'enlil': b'y'}     # aurora's bytes dropped

    tabs, keys = hp.PROP_TABS, hp.PROP_TAB_IMAGE_KEY
    assert hp._next_cycle_tab('drap', tabs, keys, D()) == 'enlil'
    assert hp._next_cycle_tab('drap', tabs, keys, D(),
                              has_picture=lambda k: k == 'drap') == 'aurora'
    assert hp._next_cycle_tab('drap', tabs, keys, D(),
                              has_picture=lambda k: 1 / 0) == 'enlil'


def test_a_lock_free_reader_never_files_old_bytes_under_a_new_stamp(display):
    """refresh_images publishes bytes, then stamps. A reader that reads the
    stamps FIRST can at worst pair new bytes with an old stamp (one extra
    job); read the other way round, a publish between the two reads files
    the OLD picture under the NEW stamp, and it stays until the bytes next
    change. This stand-in has no lock(), and publishes new bytes and stamps
    the moment `images` has been read once."""
    red, blue = _solid_png((200, 0, 0)), _solid_png((0, 0, 200))

    class Racy(object):
        def __init__(self):
            self._images = {'enlil': red}
            self.image_changed_at = {'enlil': 1.0}
            self.image_fetched_at = {'enlil': 1.0}
            self.last_image_refresh = 1.0
            self.armed = False

        @property
        def images(self):
            out = self._images
            if self.armed:
                self.armed = False          # publish, bytes then stamps
                self._images = {'enlil': blue}
                self.image_fetched_at = {'enlil': 2.0}
                self.image_changed_at = {'enlil': 2.0}
            return out

        def mark_image_undecodable(self, key, retry_in=None, stamp=None):
            pass

    d = Racy()
    store = _inline_store()
    boxes = {'enlil': ('contain', (100, 80))}
    store.update(d, boxes, 0.0)
    # sync() directly: update() reads `images` itself for its change gate,
    # which would spring the publish before _snapshot ever looked.
    d.armed = True
    store.sync(d, boxes)
    store.collect(d)
    assert not d.armed, 'the publish never happened inside _snapshot'
    for t in range(1, 6):
        store.update(d, boxes, float(t) * 1.1)
    s = store.surface(d, 'enlil')
    got = tuple(s.get_at((s.get_width() // 2, s.get_height() // 2)))[:3]
    assert store.stamp_of('enlil') == 2.0
    assert all(abs(a - b) <= 6 for a, b in zip(got, (0, 0, 200))), (
        'the store holds the OLD picture %r under the NEW stamp' % (got,))


@pytest.mark.parametrize('host,want', [
    ({'ntp_last_sync_age_s': 720.0, 'ntp_synced': True, 'clock_step_s': 0},
     'time sync 12m ago'),
    ({'ntp_last_sync_age_s': 30.0, 'ntp_synced': True, 'clock_step_s': -9.5},
     'time sync 30s ago - stepped -9.5 s while running'),
    ({'ntp_last_sync_age_s': -4.0, 'ntp_synced': True, 'clock_step_s': 0},
     'stepped back since its last time sync'),
    ({'ntp_last_sync_age_s': None, 'ntp_synced': False, 'clock_step_s': 0},
     'time sync running, not synced yet'),
    # Not "time sync not running": both fields come from timesyncd's files,
    # and a Pi that keeps time with chrony or ntpd has neither (Debian removes
    # timesyncd when either is installed) while its clock is in sync.
    ({'ntp_last_sync_age_s': None, 'ntp_synced': None, 'clock_step_s': None},
     'timesyncd not running, sync status unknown'),
    ({'ntp_last_sync_age_s': None, 'ntp_synced': None, 'clock_step_s': -9.5},
     'timesyncd not running, sync status unknown - stepped -9.5 s while '
     'running'),
])
def test_the_confirm_box_says_what_the_clock_fields_say(host, want):
    lines = [t for t, _c in hp._report_confirm_lines({'host': host})]
    clock = [t for t in lines if t.strip().startswith('Clock')]
    assert clock == ['  Clock       ' + want], lines


def test_a_failure_collected_after_new_bytes_landed_drops_nothing(
        display, monkeypatch):
    """The narrow window the review found: the worker's verdict on junk is
    waiting to be collected, and before the store next syncs, the data
    thread publishes good bytes. The store still thinks the junk is current
    (asked has not moved), so it reports the failure — with the junk's
    stamp, which the data layer no longer holds, so nothing is dropped."""
    clock = [100.0]

    class T(object):
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(hd, 'time', T)
    payload = {'/api/enlil': b'<html>junk</html>'}
    d = hd.HamClockData()
    monkeypatch.setattr(d, '_fetch_binary', lambda path: payload.get(path))
    prep = _ManualPrep()
    store = hp._ImageStore(prep)
    d.refresh_images(['enlil'])
    store.sync(d, _BOXES_SMALL)
    (job,) = prep.jobs
    clock[0] = 200.0                       # good bytes land, no sync yet
    payload['/api/enlil'] = _img('jpeg')
    d.refresh_images(['enlil'])
    prep.out = [hp._run_image_job(job, None)]
    assert prep.out[0][4] is None          # the junk really did fail
    store.collect(d)
    assert d.images.get('enlil') == _img('jpeg'), 'the good bytes were dropped'
    assert d.image_fail_streak.get('enlil', 0) == 0


# ------------------------------ junk, then an outage (delta review, 1.0.12)

def test_junk_then_an_outage_reports_the_outage_not_the_junk(
        display, monkeypatch):
    """The delta review's case. A feed turns to junk and the junk is dropped;
    then the requests themselves start failing (a 503 for that key, or the
    server down). The junk is no longer the latest news, so the panel must
    stop showing the pre-junk picture under a bare 'not readable' (as it did
    for as long as the outage lasted, with no age and no 'feed down') and
    report the outage: nothing drawn, 'no data yet', then 'feed down', with
    the retry (1.0.11's words for it too, though it kept the old picture up
    under 'no data yet' for a while first). The same junk coming back puts
    the old picture and 'not readable' back, with that picture's age; the
    next real picture replaces both."""
    base = _real_time.time()        # hp's own clock: its ages and ETAs read it
    clock = [base - 3 * 3600.0 - 900.0]

    class T(object):
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(hd, 'time', T)
    junk = b'<html><body>503 Service Unavailable</body></html>'
    payload = {'/api/enlil': _img('jpeg')}
    d = hd.HamClockData()
    monkeypatch.setattr(d, '_fetch_binary', lambda path: payload.get(path))
    preps = []
    real = hp._prepare_image
    monkeypatch.setattr(hp, '_prepare_image',
                        lambda *a, **kw: (preps.append(1), real(*a, **kw))[1])
    store = _inline_store()
    boxes = {'enlil': ('contain', (100, 80))}
    mono = [0.0]

    def frame():
        mono[0] += 1.1                      # past the 1 s resync every time
        store.update(d, boxes, mono[0])

    def panel():
        # What the render loop draws: the surface, and the status it passes.
        s = store.surface(d, 'enlil')
        return s, hp._image_status_text(
            d, 'enlil', store.stamp_of('enlil') if s is not None else None)

    d.refresh_images(['enlil'])             # a good picture, 3 h 15 m ago
    frame()
    good, status = panel()
    assert good is not None and status == 'Enlil 3h old'

    clock[0] = base - 120.0                 # the feed turns to junk
    payload['/api/enlil'] = junk
    d.refresh_images(['enlil'])
    frame()
    assert 'enlil' not in d.images and d.image_fetch_failed['enlil'] is False
    assert panel() == (good, 'Enlil: image data\nnot readable, 3h old')
    assert len(preps) == 2

    del payload['/api/enlil']               # now every request fails
    for n in range(2, 6):
        clock[0] = d.image_next_due['enlil']
        d.refresh_images(['enlil'])
        frame()
        assert d.image_fetch_failed['enlil'] is True
        assert d.image_fail_streak['enlil'] == n
        pic, status = panel()
        assert pic is None, (
            'attempt %d failed outright and the pre-junk picture is still up '
            'under %r' % (n, status))
        head = ('Enlil: feed down' if n >= hp._IMAGE_DOWN_AFTER_FAILS
                else 'Enlil: no data yet')
        assert status.startswith(head + '\nretry '), (n, status)
    assert len(preps) == 2

    clock[0] = d.image_next_due['enlil']    # the same junk is back
    payload['/api/enlil'] = bytes(bytearray(junk))
    d.refresh_images(['enlil'])
    frame()
    assert d.errors['/api/enlil'] == 'undecodable payload, unchanged'
    assert d.image_fetch_failed['enlil'] is False
    assert panel() == (good, 'Enlil: image data\nnot readable, 3h old')
    assert len(preps) == 2, 'the refused junk was decoded again'

    clock[0] = d.image_next_due['enlil']    # the feed recovers
    payload['/api/enlil'] = _img('jpeg2')
    d.refresh_images(['enlil'])
    frame()
    pic, status = panel()
    assert pic is not None and pic is not good and status is None
    assert len(preps) == 3


def test_junk_at_boot_then_an_outage_says_feed_down(display, monkeypatch):
    """With no earlier picture the panel is blank either way, and its label
    must still move from 'not readable' to the outage once the requests
    themselves fail (it said 'not readable' for the whole outage)."""
    clock = [_real_time.time() - 100.0]

    class T(object):
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(hd, 'time', T)
    payload = {'/api/drap': b'<html>junk</html>'}
    d = hd.HamClockData()
    monkeypatch.setattr(d, '_fetch_binary', lambda path: payload.get(path))
    store = _inline_store()
    boxes = {'drap': ('contain', (100, 80))}
    d.refresh_images(['drap'])
    store.update(d, boxes, 1.1)
    assert store.surface(d, 'drap') is None
    assert hp._image_status_text(d, 'drap') == 'Aurora: image data\nnot readable'
    payload.clear()
    for n in range(2, hp._IMAGE_DOWN_AFTER_FAILS + 1):
        clock[0] = d.image_next_due['drap']
        d.refresh_images(['drap'])
        store.update(d, boxes, 1.1 * (n + 1))
        assert store.surface(d, 'drap') is None
    assert hp._image_status_text(d, 'drap').startswith(
        'Aurora: feed down\nretry ')


def test_not_readable_says_how_old_the_picture_under_it_is():
    """The label over a dropped payload's last good picture gives that
    picture's age once it is an hour old, read from the picture's own stamp
    (passed in by the panel): the junk's stamp is a minute old and says
    nothing about the picture. Odd stamps are never an age."""
    now = _real_time.time()
    d = _Data(images={}, fetched={'drap': now - 60.0},
              changed={'drap': now - 60.0})
    hp._decode_failed_ts['drap'] = now - 60.0
    f = hp._image_status_text
    plain = 'Aurora: image data\nnot readable'
    assert f(d, 'drap') == plain
    assert f(d, 'drap', now - 600.0) == plain
    assert f(d, 'drap', now - 3 * 3600.0 - 5.0) == plain + ', 3h old'
    assert f(d, 'drap', now - 2 * 86400.0 - 5.0) == plain + ', 2d old'
    for odd in ('yesterday', True, float('nan'), float('inf'),
                float('-inf'), -5.0, 0, object()):
        assert f(d, 'drap', odd) == plain, odd


def test_not_readable_gives_way_once_a_request_fails():
    now = _real_time.time()
    d = _Data(images={}, fetched={'drap': now - 60.0},
              changed={'drap': now - 60.0})
    d.image_fail_streak = {'drap': 5}
    d.image_next_due = {'drap': now + 30.0}
    hp._decode_failed_ts['drap'] = now - 60.0
    f = hp._image_status_text
    d.image_fetch_failed = {'drap': False}      # the junk came back again
    assert f(d, 'drap').startswith('Aurora: image data\nnot readable')
    d.image_fetch_failed = {'drap': True}       # the request itself failed
    assert f(d, 'drap').startswith('Aurora: feed down\nretry ')
    # Bad bytes still held (a data layer that does not drop them): they are
    # what the label describes, whatever happened to the request since.
    d.images = {'drap': b'junk'}
    assert f(d, 'drap').startswith('Aurora: image data\nnot readable')
    d.images = {}
    for odd in ('yes', 1, [True], None):
        d.image_fetch_failed = {'drap': odd}
        assert f(d, 'drap').startswith('Aurora: image data\nnot readable'), odd

    class Hostile(dict):
        def get(self, *a):
            raise RuntimeError('hostile')

    d.image_fetch_failed = Hostile()
    assert hp._fetch_failed(d, 'drap') is False
    d.image_fetch_failed = 'nope'
    assert hp._fetch_failed(d, 'drap') is False


def test_fetch_failed_says_whether_the_latest_attempt_got_a_payload(
        monkeypatch):
    clock = [100.0]

    class T(object):
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(hd, 'time', T)
    payload = {}
    d = hd.HamClockData()
    monkeypatch.setattr(d, '_fetch_binary', lambda path: payload.get(path))
    d.refresh_images(['drap'])                      # nothing listening
    assert d.image_fetch_failed == {'drap': True}
    clock[0] = d.image_next_due['drap']
    payload['/api/drap'] = b'junk'
    d.refresh_images(['drap'])                      # a payload
    assert d.image_fetch_failed == {'drap': False}
    d.mark_image_undecodable('drap', stamp=d.image_changed_at['drap'])
    assert d.image_fetch_failed == {'drap': False}
    clock[0] = d.image_next_due['drap']
    payload['/api/drap'] = bytes(bytearray(b'junk'))
    d.refresh_images(['drap'])                      # the same junk, refused
    assert d.errors['/api/drap'] == 'undecodable payload, unchanged'
    assert d.image_fetch_failed == {'drap': False}, (
        'refused junk is still a payload: the junk is still the news')

    def boom(path):
        raise MemoryError('escapes _fetch_binary')

    monkeypatch.setattr(d, '_fetch_binary', boom)
    clock[0] = d.image_next_due['drap']
    with pytest.raises(MemoryError):
        d.refresh_images(['drap'])
    assert d.image_fetch_failed == {'drap': True}


def test_fetch_failed_is_published_with_the_bytes_not_before_them(
        monkeypatch):
    """refresh_images fetches its keys one after another. A key whose new
    bytes are in hand but not yet published must not already read 'got a
    payload': for a panel reporting an outage that followed junk, that would
    put the junk's last good picture back up under 'not readable' for as long
    as the later keys take."""
    order = []

    class Spy(hd.HamClockData):
        def __setattr__(self, name, value):
            if name in ('images', 'image_fetched_at', 'image_changed_at',
                        'image_fetch_failed'):
                order.append(name)
            object.__setattr__(self, name, value)

    d = Spy()
    d.image_fetch_failed = {'enlil': True, 'drap': True}
    seen = []

    def fetch(path):
        if path == '/api/drap':
            seen.append(d.image_fetch_failed.get('enlil'))
            return None
        return b'bytes'

    monkeypatch.setattr(d, '_fetch_binary', fetch)
    del order[:]
    d.refresh_images(['enlil', 'drap'])
    assert seen == [True], 'enlil read "got a payload" before its bytes landed'
    assert order == ['images', 'image_fetched_at', 'image_changed_at',
                     'image_fetch_failed']
    assert d.image_fetch_failed == {'enlil': False, 'drap': True}


class _Resp(object):
    """What urlopen returns, as far as _fetch_binary reads it."""

    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# Each image panel's own call site: (feed key, what the panel calls it, are
# all its draws from 60 s on (fail_at + 10) of that feed). The propagation
# panel's are not: it moves on to its other tabs, so what is checked there is
# the rotation (DRAP left out after junk and a 503, back with its picture in
# a plain outage).
_OUTAGE_PANELS = {
    'sdo': ('solar-image', 'SDO', True),
    'muf': ('muf-map', 'MUF map', True),
    'prop': ('real-drap', 'D-layer', False),
}
# How old each feed's picture is when the run starts, in hours: a different
# age per feed, so a panel that labelled its picture with ANOTHER feed's stamp
# would show the wrong age.
_OUTAGE_AGE_H = {'solar-image': 3, 'muf-map': 5, 'real-drap': 7, 'enlil': 9,
                 'drap': 11}


def _loop_run(tmp_path, panel, answer, first_due, seeded=True, stop=200.0):
    """Run the real _run_render_loop on the schedule harness's fake clock
    with the REAL HamClockData behind it (its _request faked per key, its 1 s
    fetch tick driven from the frames), checking both emulated displays (the
    Pi's full-width band and an X11 desktop's exact rects) against the back
    buffer after every present.

    Every picture was fetched hours before the run, each feed's a different
    number of hours (_OUTAGE_AGE_H); the panel's own feed only if `seeded`.
    That feed is first due `first_due` s into the run, and answer(rel) says
    what each request for it gets: 'good', 'junk' (an undecodable 200 body)
    or '503'. Every other feed stays good and the JSON side keeps answering.

    Returns the finished run. Its .draws holds (rel, picture drawn, texts
    drawn, active tab) for each draw of the panel: the status lines and the
    MUF footer as blitted, not the arguments the panel was handed (the MUF
    panel used to be handed 'feed down' and draw '(map loading)'); the tab
    for the propagation panel only."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import test_render_loop_schedule as rls
    import urllib.error

    feed = _OUTAGE_PANELS[panel][0]
    assert hp.PROP_TAB_IMAGE_KEY[hp.PROP_TABS[0]] == 'real-drap'
    assert set(_OUTAGE_AGE_H) == set(rls.IMAGE_KEYS)
    body = b'<html><body><h1>503 Service Unavailable</h1></body></html>'

    class RealData(hd.HamClockData):
        def __init__(self, harness):
            hd.HamClockData.__init__(self)
            self._harness = harness
            w = harness.wall0
            self._key_of = dict((v, k) for k, v in self._IMAGE_ENDPOINTS.items())
            self.solar = dict(rls.SOLAR)
            self.bands = dict((k, dict(v)) for k, v in rls.BANDS.items())
            self.dxspots = list(rls.SPOTS)
            self.health = {'solar_age': 30, 'bands_age': 30, 'dx_age': 20}
            png = rls._pngs()
            keys = [k for k in rls.IMAGE_KEYS if seeded or k != feed]
            self.images = dict((k, png[k]) for k in keys)
            stamps = dict((k, w - _OUTAGE_AGE_H[k] * 3600.0) for k in keys)
            self.image_fetched_at = dict(stamps)
            self.image_changed_at = dict(stamps)
            self.image_next_due = dict((k, w + 5000.0) for k in rls.IMAGE_KEYS)
            self.image_next_due[feed] = w + first_due
            self.image_fail_streak = dict((k, 0) for k in rls.IMAGE_KEYS)
            self.last_image_refresh = min(stamps.values())
            self.last_data_refresh = self.last_contact = w - 5.0
            self.health_at = w - 5.0

        def start_background(self, *a, **kw):
            pass

        def stop(self):
            pass

        def _request(self, path, timeout):
            key = self._key_of[path]
            what = answer(self._harness.clock.rel) if key == feed else 'good'
            if what == 'junk':
                return _Resp(body)
            if what == '503':
                raise urllib.error.HTTPError(self.server_url + path, 503,
                                             'Service Unavailable', {}, None)
            return _Resp(rls._pngs()[key])

        def tick(self):
            now = hd.time.time()
            due = self._due_image_keys(now)
            if due:
                self.refresh_images(due)
            self.last_data_refresh = self.last_contact = self.health_at = now

    class Run(rls._Run):
        def __init__(self):
            rls._Run.__init__(self, rls.SMALL, stop=stop, emulate=True)
            self.draws = []         # (rel, picture drawn, texts drawn, tab)
            self.texts = None       # collecting while the panel draws

        def _make_data(self):
            self.data = RealData(self)
            return self.data

        def _patch(self, mp, tmp_dir):
            rls._Run._patch(self, mp, tmp_dir)
            mp.setattr(hd, 'time', rls._FakeTime(self.clock))
            run = self
            real_lines, real_fit = hp._draw_status_lines, hp._blit_fit

            def draw_status_lines(screen, rect, text, *a, **kw):
                if run.texts is not None:
                    run.texts.append(text)
                return real_lines(screen, rect, text, *a, **kw)

            def blit_fit(screen, font, text, *a, **kw):
                if run.texts is not None:
                    run.texts.append(text)
                return real_fit(screen, font, text, *a, **kw)

            mp.setattr(hp, '_draw_status_lines', draw_status_lines)
            mp.setattr(hp, '_blit_fit', blit_fit)

            def collect(real, picture):
                def draw(*a, **kw):
                    if not picture(a, kw):
                        return real(*a, **kw)
                    run.texts = []
                    try:
                        out = real(*a, **kw)
                    finally:
                        texts, run.texts = run.texts, None
                    shown = (out is not None if panel == 'muf'
                             else a[2] is not None)
                    # draw_tabs runs just before the panel's draw_image.
                    tab = (run.tabs[-1][1] if panel == 'prop' and run.tabs
                           else None)
                    run.draws.append((run.clock.rel, shown, texts, tab))
                    return out
                return draw

            if panel == 'muf':
                # The harness's own spy: the map is drawn when it returns a
                # rect.
                mp.setattr(hp, 'draw_muf_text',
                           collect(hp.draw_muf_text, lambda a, kw: True))
                return
            where = 'sdo' if panel == 'sdo' else 'propagation'
            mp.setattr(hp, 'draw_image', collect(
                hp.draw_image,
                # run.layout is set once the loop starts, after _patch.
                lambda a, kw: run.layout[where].contains(pygame.Rect(a[1]))))

        def _frames(self):
            last = None
            for events in rls._Run._frames(self):
                s = int(self.clock.rel)
                if s != last:
                    last = s
                    self.data.tick()
                yield events

    run = Run()
    run.run(tmp_path)
    run.assert_ran()
    assert run.compared == len(run.presents) > 0
    assert run.mismatch_count == {'span': 0, 'exact': 0}, run.mismatches
    return run


@pytest.mark.parametrize('junk', [True, False], ids=['junk', 'no-junk'])
@pytest.mark.parametrize('panel', sorted(_OUTAGE_PANELS))
def test_the_loop_reports_an_outage_that_follows_junk(tmp_path, panel, junk):
    """The delta review's reproduction, kept and run for every image panel
    through _loop_run: from 20 s the server answers the panel's feed with an
    undecodable 200 body, from 50 s with a 503.

    1.0.12 as first written kept the old picture up under a bare 'not
    readable' through the whole outage. Now a draw while the junk is the
    latest news shows that picture with ITS age. On the SDO and MUF panels
    every draw from 10 s after the first 503 on shows no picture and says the
    feed is down (the MUF panel in its footer, where 1.0.11 said '(map
    loading)'); 1.0.11 took the picture down too, later, having kept it up
    under 'no data yet' through the junk. The propagation panel's later
    draws are its other tabs: DRAP's next turn goes to the tab after it, the
    feed being down (run past that turn, at ~216 s). Without the junk the
    picture stays up with its age, as before, and DRAP comes round again
    with it. And every one of those draws reached the screen: with no map
    the MUF footer is the panel's only word on the outage, and the suite's
    other display-checked run always has a map up."""
    feed, name, redraws = _OUTAGE_PANELS[panel]
    hours = _OUTAGE_AGE_H[feed]
    junk_at, fail_at = 20.0, 50.0

    def answer(rel):
        if rel < junk_at:
            return 'good'
        return 'junk' if junk and rel < fail_at else '503'

    run = _loop_run(tmp_path, panel, answer, first_due=junk_at,
                    stop=240.0 if panel == 'prop' else 200.0)
    early = [x for x in run.draws if junk_at <= x[0] < fail_at]
    late = [x for x in run.draws if x[0] >= fail_at + 10.0]
    assert early and late, run.draws
    not_readable = '%s: image data\nnot readable, %dh old' % (name, hours)
    aged = '%s %dh old' % (name, hours)
    tabs = [tab for _t, _p, _x, tab in late]
    if junk:
        assert all(pic and not_readable in texts
                   for _t, pic, texts, _tab in early), early
        if panel == 'muf':
            assert all(not pic and 'MUF(3000)km  ·  map: feed down' in texts
                       and not any('map loading' in t for t in texts)
                       for _t, pic, texts, _tab in late), late
        elif panel == 'sdo':
            assert all(not pic and any(t.startswith(
                '%s: feed down\nretry ' % name) for t in texts)
                for _t, pic, texts, _tab in late), late
        else:
            # The rotation leaves DRAP out: its turn, after ENLIL, goes to
            # AURORA (click DRAP to see why).
            assert 'drap' not in tabs and ['enlil', 'aurora'] in [
                tabs[i:i + 2] for i in range(len(tabs) - 1)], late
    else:
        checked = early + late if redraws else early
        assert all(pic and aged in texts
                   for _t, pic, texts, _tab in checked), run.draws
        if panel == 'prop':
            assert any(tab == 'drap' and pic and aged in texts
                       for _t, pic, texts, tab in late), late


@pytest.mark.parametrize('panel,how', [
    ('sdo', 'down-from-boot'), ('muf', 'down-from-boot'),
    ('prop', 'down-from-boot'), ('prop', 'lost-in-place')])
def test_every_redraw_of_a_panel_without_its_picture_reaches_the_screen(
        tmp_path, panel, how):
    """Every redraw of an image panel without its picture must reach the
    screen, through _loop_run, which checks both emulated displays after
    every present. The outage test above cannot show it for two panels: its
    MUF panel loses its map once and then says the same thing to the end,
    and its propagation panel never draws without a picture (the tab moves
    on first). So a push that dropped a LATER map-less MUF redraw, or all or
    part of a picture-less propagation redraw, passed it and the rest of the
    suite.

    'down-from-boot': no picture of the feed on disk and a 503 from its
    first request on. The panel redraws with no picture while what it says
    changes, 'no data yet' and then 'feed down' (the MUF panel in its
    footer; the SDO and D-layer panels with their retry countdown, on a 15 s
    grid). 'lost-in-place': the DRAP map is up when the feed sends junk at
    20 s and a 503 from 28 s, and the panel goes on redrawing that tab
    without it, so the old map must not stay on screen around the new
    status.

    Stops before the propagation panel's first tab advance, which leaves a
    feed that is down out of the rotation."""
    feed, name, _redraws = _OUTAGE_PANELS[panel]
    if how == 'down-from-boot':
        run = _loop_run(tmp_path, panel, lambda rel: '503', first_due=0.0,
                        seeded=False, stop=95.0)
        bare = run.draws
    else:
        run = _loop_run(tmp_path, panel, lambda rel: (
            'good' if rel < 20.0 else 'junk' if rel < 28.0 else '503'),
            first_due=20.0, stop=95.0)
        pics = [pic for _t, pic, _x, _tab in run.draws]
        # The map first, then the same tab without it to the end.
        assert pics[0] and not pics[-1] and \
            pics == sorted(pics, reverse=True), run.draws
        bare = [x for x in run.draws if not x[1]]
    assert bare and not any(pic for _t, pic, _x, _tab in bare), run.draws
    if panel == 'prop':
        assert all(tab == hp.PROP_TABS[0] for _t, _p, _x, tab in run.draws), \
            run.draws
    said = [t for _t, _p, texts, _tab in bare for t in texts]
    if panel == 'muf':
        want = ['MUF(3000)km  ·  map: no data yet',
                'MUF(3000)km  ·  map: feed down']
        assert all(w in said for w in want), run.draws
    else:
        for state in ('no data yet', 'feed down'):
            assert any(t.startswith('%s: %s\nretry ' % (name, state))
                       for t in said), run.draws


@pytest.mark.parametrize('status,problem', [
    (None, None),
    ('', None),
    ('MUF map: fetching...', None),
    ('MUF map: no data yet\nretry 5s', 'no data yet'),
    ('MUF map: feed down\nretry 40s', 'feed down'),
    ('MUF map: feed down', 'feed down'),
    ('MUF map: image data\nnot readable', 'image data not readable'),
    ('MUF map 3h old', None),       # bytes in hand, still being prepared
    ('SDO: feed down\nretry 5s', None),
    (b'MUF map: feed down', None),
    (42, None),
])
def test_the_muf_footer_names_what_is_wrong_with_the_map(status, problem):
    """Without the retry countdown: the MUF panel redraws once a minute."""
    assert hp._muf_map_problem(status) == problem


def test_a_muf_panel_without_a_map_says_why_in_its_footer(display,
                                                          monkeypatch):
    """draw_muf_text drew `status` only over a map, so with no map it was
    thrown away and the footer said '(map loading)' through an outage of any
    length (the round-3 review). Checked on what is blitted."""
    size = (720, 450)
    fonts = hp._make_fonts(size)
    theme = list(hp.THEMES.values())[0]
    rect = hp._panel_inner_rect(hp._get_layout(size)['muf'])
    drawn = []
    real = hp._blit_fit

    def blit_fit(screen, font, text, *a, **kw):
        drawn.append(text)
        return real(screen, font, text, *a, **kw)

    monkeypatch.setattr(hp, '_blit_fit', blit_fit)

    def footer(status, surf=None):
        del drawn[:]
        hp.draw_muf_text(display, rect, {}, fonts, theme, surf=surf,
                         status=status)
        return [t for t in drawn if t.startswith('MUF(3000)km')]

    loading = ['MUF(3000)km  ·  prop.kc2g.com  (map loading)']
    assert footer(None) == loading
    assert footer('MUF map: fetching...') == loading
    assert footer('MUF map: no data yet\nretry 5s') == [
        'MUF(3000)km  ·  map: no data yet']
    assert footer('MUF map: feed down\nretry 40s') == [
        'MUF(3000)km  ·  map: feed down']
    longest = 'MUF(3000)km  ·  map: image data not readable'
    assert footer('MUF map: image data\nnot readable') == [longest]
    # With a map the status is drawn over it, and the footer credits the
    # source as before.
    assert footer('MUF map 3h old', surf=pygame.Surface((300, 150))) == [
        'MUF(3000)km  ·  prop.kc2g.com']
    # The longest note fits whole at the smallest layout (no ellipsis).
    lab_x = rect.x + int(rect.w * 0.06)
    assert fonts['small'].size(longest)[0] <= rect.right - lab_x
