"""1.0.13: a picture its source keeps re-sending is as old as it is, and the
display client's log reaches the journal.

Both come from the Dec 13 2026 field report. Its screenshot shows a D-RAP map
NOAA had stamped 'Product Valid At : 2026-12-13 09:35 UTC' at 18:21 UTC, with
no age on it. NOAA had gone on answering 200 with the same picture (its
Last-Modified is a mirror-sync stamp, so it never says 304), and the server
stamped every one of those as a new picture. The label itself worked: a week
earlier a MUF map, whose source does answer 304, was labelled '17h old'.

And when a later report did not arrive, the Pi's journal could not have said
why: the client logs to stderr, which the kiosk unit left on /dev/tty7, behind
the display.
"""
import calendar
import email.utils
import io
import json
import os
import re
import sys
import time as _real_time
import urllib.error

import pygame
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import hamclock_data as hd       # noqa: E402
import hamclock_pygame as hp     # noqa: E402
import server                    # noqa: E402

HOUR = 3600.0
POLL = 900.0        # the server's image cadence
VALID_AT = calendar.timegm((2026, 12, 13, 9, 35, 0))
REPORT_AT = calendar.timegm((2026, 12, 13, 18, 21, 39))

# product -> (fetcher, how its URLs are recognised, CACHE key, /api/health age)
PRODUCTS = {
    'real_drap': ('fetch_real_drap', 'd-rap', 'real_drap_image',
                  'real_drap_age'),
    'drap': ('fetch_drap', 'aurora', 'drap_image', 'drap_age'),
    'enlil': ('fetch_enlil', 'enlil', 'enlil_image', 'enlil_age'),
    'sdo': ('fetch_sdo', 'sdo.gsfc', 'solar_image', 'sdo_age'),
    'muf': ('fetch_muf', 'kc2g', 'muf_image_png', 'muf_age'),
}


def _png(rgb):
    surface = pygame.Surface((85, 48))
    surface.fill(rgb)
    out = io.BytesIO()
    pygame.image.save(surface, out, 'x.png')
    return out.getvalue()


FEEDS = {'hamqsl.com': 'hamqsl_solarxml.xml', 'hamqth.com': 'hamqth_dxc.csv'}


def _feed(name):
    with open(os.path.join(ROOT, 'tests', 'data', 'feeds', name), 'rb') as f:
        return f.read()


OLD, NEW = _png((40, 0, 90)), _png((0, 120, 40))
NEXT = _png((200, 80, 0))
JUNK = b'<html>try later</html>'
SVG_OLD, SVG_NEW = b'<svg>old</svg>', b'<svg>new</svg>'
SVG_NEXT = b'<svg>next</svg>'


class _Clock(object):
    """server.time, with a wall clock an NTP step can move on its own."""

    def __init__(self, wall):
        self.wall, self.mono = float(wall), 5000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def sleep(self, s):
        self.tick(s)

    def strftime(self, *a):
        return _real_time.strftime(*a)

    def tick(self, s):
        self.wall += s
        self.mono += s

    def step(self, s):
        self.wall += s


class _Resp(object):
    def __init__(self, body, headers):
        self.body, self.headers = body, headers

    def read(self, *a):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Server(object):
    """The real server.py on a fake clock, its upstreams scripted."""

    def __init__(self, clock):
        self.clock = clock
        self.answers = {}       # product -> bytes, 304, or an exception

    def urlopen(self, req, timeout=None):
        url = req.full_url
        for host, name in FEEDS.items():
            if host in url:
                return _Resp(_feed(name), {})
        for name, (_f, mark, _c, _a) in PRODUCTS.items():
            if mark in url:
                answer = self.answers[name]
                if answer == 304:
                    raise urllib.error.HTTPError(url, 304, 'Not Modified',
                                                 {}, None)
                if isinstance(answer, Exception):
                    raise answer
                # As NOAA does: a Last-Modified that is always just now.
                return _Resp(answer, {'Last-Modified': email.utils.formatdate(
                    self.clock.time(), usegmt=True)})
        raise AssertionError('unscripted upstream %s' % url)

    def poll(self, product, answer, times=1):
        self.answers[product] = answer
        for _ in range(times):
            self.clock.tick(POLL)
            getattr(server, PRODUCTS[product][0])()

    def get(self, path):
        """(status, body) from the real request handler."""
        got = {'status': None, 'body': b''}
        handler = server.Handler.__new__(server.Handler)
        handler.path, handler.command, handler.headers = path, 'GET', {}
        handler.send_response = lambda code, *a: got.update(status=code)
        handler.send_error = lambda code, *a: got.update(status=code)
        handler.send_header = lambda *a: None
        handler.end_headers = lambda: None

        class W(object):
            def write(self, data):
                got['body'] += data
        handler.wfile = W()
        handler.do_GET()
        return got['status'], got['body']

    def health(self):
        status, body = self.get('/api/health')
        assert status == 200
        return json.loads(body.decode('utf-8'))

    def age(self, product):
        return self.health()[PRODUCTS[product][3]]

    def restart(self, monkeypatch):
        """A new process on the same disk cache."""
        _fresh_state(monkeypatch)
        server._load_persisted()


def _fresh_state(monkeypatch):
    cache = dict(server.CACHE)
    for _f, _m, key, _a in PRODUCTS.values():
        cache[key] = None
        cache[server._PERSIST_KEYS[key][1]] = 0
    cache['muf_image'], cache['muf_image_updated'] = None, 0
    monkeypatch.setattr(server, 'CACHE', cache)
    monkeypatch.setattr(server, '_PERSIST_LAST', {})
    monkeypatch.setattr(server, '_HTTP_LAST_MODIFIED', {})
    monkeypatch.setattr(server, '_MUF_PNG_SOURCE', 'none')
    monkeypatch.setattr(server, '_NEW_AT', {}, raising=False)
    monkeypatch.setattr(server, '_SEEN', {}, raising=False)
    monkeypatch.setattr(server, '_IDS', {}, raising=False)
    monkeypatch.setattr(server, '_STAMPED_AT', {}, raising=False)
    monkeypatch.setattr(server, '_FETCH_STATS', dict(
        (n, server._new_fetch_stat()) for n in server._FETCH_NAMES))
    monkeypatch.setattr(server, '_FIRST_OK_S',
                        dict.fromkeys(server._FETCH_NAMES))


@pytest.fixture
def srv(monkeypatch, tmp_path):
    clock = _Clock(VALID_AT - POLL)
    run = _Server(clock)
    monkeypatch.setattr(server, 'time', clock)
    monkeypatch.setattr(server, 'urlopen', run.urlopen)
    monkeypatch.setattr(server, 'CACHE_DIR', str(tmp_path))
    monkeypatch.setattr(os, 'fsync', lambda fd: None)     # days of saves
    _fresh_state(monkeypatch)
    # One PNG per SVG, as rsvg renders it, and a count of the renders.
    run.renders = []

    def rasterize(svg):
        run.renders.append(svg)
        # The real one cannot draw an error page either.
        return {SVG_OLD: OLD, SVG_NEW: NEW, SVG_NEXT: NEXT}.get(svg)
    monkeypatch.setattr(server, '_rasterize_muf', rasterize)
    return run


# ------------------------------------------- the same picture, sent again

@pytest.mark.parametrize('product', ['real_drap', 'drap', 'sdo'])
def test_a_picture_sent_again_unchanged_keeps_its_age(srv, product):
    """Nine hours of 200s with one picture make it nine hours old, the same
    as nine hours of 304s would; the next new picture is new."""
    srv.poll(product, OLD)
    assert srv.age(product) == 0
    srv.poll(product, OLD, times=36)
    assert srv.age(product) == 9 * HOUR
    srv.poll(product, NEW)
    assert srv.age(product) == 0
    assert server.CACHE[PRODUCTS[product][2]] == NEW


def test_a_muf_map_sent_again_unchanged_keeps_its_age(srv):
    """And is not rendered again: 13 s of the Pi's one core each time."""
    srv.poll('muf', SVG_OLD)
    srv.poll('muf', SVG_OLD, times=36)
    assert srv.age('muf') == 9 * HOUR
    assert len(srv.renders) == 1
    # Without a PNG the SVG in hand is rendered after all, at its own age.
    server.CACHE['muf_image_png'] = None
    srv.poll('muf', SVG_OLD)
    assert len(srv.renders) == 2 and server.CACHE['muf_image_png'] == OLD
    assert srv.age('muf') == 9 * HOUR + POLL
    srv.poll('muf', SVG_NEW)
    assert srv.age('muf') == 0 and server.CACHE['muf_image_png'] == NEW


@pytest.mark.parametrize('product', ['real_drap', 'drap', 'sdo', 'muf'])
def test_a_restart_does_not_make_an_old_picture_new(
        srv, monkeypatch, product):
    """The Pi reboots during the stall: the picture restored from disk keeps
    the age it was saved with when its source sends it once more. The MUF
    map's SVG is not saved, only its PNG, so there it is the re-rendered
    PNG that is recognised."""
    body = SVG_OLD if product == 'muf' else OLD
    srv.poll(product, body, times=21)
    assert srv.age(product) == 5 * HOUR
    srv.restart(monkeypatch)
    srv.poll(product, body)
    assert srv.age(product) == 5 * HOUR + POLL


ALL = ['real_drap', 'drap', 'sdo', 'muf']


def _pair(product):
    return (SVG_OLD, SVG_NEW) if product == 'muf' else (OLD, NEW)


@pytest.mark.parametrize('again', ['200', '304'])
@pytest.mark.parametrize('product', ALL)
def test_a_restart_remembers_whichever_picture_stalled(
        srv, monkeypatch, product, again):
    """Not only the first of the hour, which is always saved: the disk write
    is throttled, so a picture that arrived soon after one was saved has to
    be saved at a later poll, whatever that poll answers."""
    old, new = _pair(product)
    srv.poll(product, new)
    srv.poll(product, old)
    srv.poll(product, old if again == '200' else 304, times=20)
    assert srv.age(product) == 5 * HOUR
    srv.restart(monkeypatch)
    srv.poll(product, old)
    assert srv.age(product) == 5 * HOUR + POLL


@pytest.mark.parametrize('product', ALL)
def test_a_restart_after_a_day_long_stall_remembers_it(
        srv, monkeypatch, product):
    """Too old to restore, so nothing is shown until it is fetched, but then
    it is as old as it is."""
    old, _new = _pair(product)
    srv.poll(product, old, times=101)
    srv.restart(monkeypatch)
    assert server.CACHE[PRODUCTS[product][2]] is None
    srv.poll(product, old)
    assert srv.age(product) == 25 * HOUR + POLL


@pytest.mark.parametrize('odd', ['fallback', 'error page'])
@pytest.mark.parametrize('product', ALL)
def test_one_odd_answer_does_not_make_the_stalled_picture_new(
        srv, product, odd):
    """For one poll the main URL fails and the fallback's other picture is
    taken, or an error page comes with a 200. The stalled picture is then back
    at the next poll, and as old as it was."""
    old, new = _pair(product)
    srv.poll(product, old, times=21)
    srv.poll(product, new if odd == 'fallback' else JUNK)
    srv.poll(product, old)
    assert srv.age(product) == 5 * HOUR + 2 * POLL
    srv.poll(product, old, times=2)
    assert srv.age(product) == 6 * HOUR
    srv.poll(product, SVG_NEXT if product == 'muf' else NEXT)
    assert srv.age(product) == 0


@pytest.mark.parametrize('product', ALL + ['enlil'])
@pytest.mark.parametrize('hours', [5, 72])
def test_a_power_cut_does_not_make_new_pictures_old(srv, product, hours):
    """The Pi has no battery clock. It boots `hours` slow and fetches before
    NTP has set the time; the clock then jumps, and the fetch loop, which
    runs on it, polls everything again at once and gets the same pictures."""
    old, _new = _pair(product)
    srv.clock.step(-hours * HOUR)
    srv.poll(product, old)
    srv.clock.tick(20)
    srv.clock.step(hours * HOUR)
    srv.clock.tick(10 - POLL)
    srv.poll(product, old)
    assert srv.age(product) == (0 if product == 'enlil' else 30)
    # And a stall that is real is still timed, from when the picture came.
    srv.poll(product, old, times=12)
    assert srv.age(product) == (0 if product == 'enlil' else 3 * HOUR + 30)


@pytest.mark.parametrize('product', ALL)
def test_nor_do_two_different_ones_in_a_row(srv, product):
    """The fallback's own map moves on while the main URL is down."""
    old, new = _pair(product)
    srv.poll(product, old, times=21)
    srv.poll(product, new)
    srv.poll(product, SVG_NEXT if product == 'muf' else NEXT)
    srv.poll(product, old)
    assert srv.age(product) == 5 * HOUR + 3 * POLL


@pytest.mark.parametrize('product', ALL)
def test_nor_one_on_the_first_poll_after_a_restart(srv, monkeypatch, product):
    old, new = _pair(product)
    srv.poll(product, old, times=101)
    srv.restart(monkeypatch)
    srv.poll(product, new)
    srv.poll(product, old)
    assert srv.age(product) == 25 * HOUR + 2 * POLL


@pytest.mark.parametrize('hours', [-1, 5, 72])
def test_setting_the_clock_changes_no_age(srv, hours):
    """At once, not at the next poll: after a power cut NTP often sets the
    clock while the first fetches are still running, and what was fetched
    before that is not polled again for up to 15 minutes."""
    srv.clock.step(-hours * HOUR)
    server.fetch_hamqsl()
    server.fetch_dx()
    for product in PRODUCTS:
        srv.answers[product] = _pair(product)[0]
        getattr(server, PRODUCTS[product][0])()
    srv.clock.step(hours * HOUR)
    srv.clock.tick(40)
    ages = dict((k, v) for k, v in srv.health().items() if k.endswith('_age'))
    assert ages == dict.fromkeys(
        ['solar_age', 'bands_age', 'dx_age', 'muf_age', 'sdo_age',
         'enlil_age', 'drap_age', 'real_drap_age'], 40)
    muf = server._diagnostics_snapshot()['muf']
    assert muf['svg_age_s'] == muf['png_age_s'] == 40


def test_a_picture_restored_without_a_date_counts_from_now(srv):
    """A manifest with no epoch must not leave its age unknown for good."""
    server.CACHE['real_drap_image'] = OLD
    assert srv.age('real_drap') == -1
    srv.poll('real_drap', OLD)
    assert srv.age('real_drap') == 0
    srv.poll('real_drap', OLD, times=8)
    assert srv.age('real_drap') == 2 * HOUR


def test_the_report_shows_a_stalled_source(srv):
    """The diagnostics report's cache block: full downloads all along, and
    still the picture's real age. Dec 13's said 452 s."""
    srv.poll('real_drap', OLD, times=37)
    snap = server._diagnostics_snapshot()['cache']['real_drap_image']
    assert snap['http_full'] == 37 and snap['http_304'] == 0
    assert snap['age_s'] == 9 * HOUR


# --------------------------------------------------------- Enlil's schedule

@pytest.mark.parametrize('again', ['200', '304'])
def test_enlil_stays_current_between_its_daily_runs(srv, again):
    """SWPC runs WSA-Enlil once a day, at 00Z, and more often only for a CME.
    A picture its source confirms is current for a day and a half; past that
    the run is overdue and the picture as old as it is."""
    same = OLD if again == '200' else 304
    srv.poll('enlil', OLD)
    for _ in range(143):                                # to 35.75 h
        srv.poll('enlil', same)
        assert srv.age('enlil') == 0
    srv.poll('enlil', same)
    assert srv.age('enlil') == 36 * HOUR
    srv.poll('enlil', same, times=8)
    assert srv.age('enlil') == 38 * HOUR
    srv.poll('enlil', urllib.error.URLError('down'), times=4)
    assert srv.age('enlil') == 39 * HOUR
    # The next run is a new picture, with a day and a half of its own.
    srv.poll('enlil', NEW)
    srv.poll('enlil', NEW if again == '200' else 304, times=8)
    assert srv.age('enlil') == 0


def test_an_enlil_source_that_stops_answering_still_ages_the_picture(srv):
    """Within the day and a half too, as before: nothing confirms it."""
    srv.poll('enlil', OLD, times=8)
    srv.poll('enlil', urllib.error.URLError('down'), times=20)
    assert srv.age('enlil') == 5 * HOUR


def test_an_overdue_enlil_run_stays_overdue_through_a_restart(
        srv, monkeypatch):
    """And one that is not overdue does not become so."""
    srv.poll('enlil', OLD, times=81)                    # 20 h: current
    srv.restart(monkeypatch)
    srv.poll('enlil', OLD, times=4)
    assert srv.age('enlil') == 0
    srv.poll('enlil', NEW)
    srv.poll('enlil', NEW, times=148)                   # 37 h: overdue
    assert srv.age('enlil') == 37 * HOUR
    srv.restart(monkeypatch)
    srv.poll('enlil', NEW)
    assert srv.age('enlil') == 37 * HOUR + POLL


def test_an_ntp_step_does_not_make_a_new_enlil_picture_old(srv):
    """The Pi has no RTC. Unplugged for three days, it fetches before NTP has
    set the clock, and the clock then jumps: the picture it just got must not
    read three days old until the next daily run."""
    srv.poll('enlil', OLD)
    srv.clock.step(3 * 24 * HOUR)
    srv.poll('enlil', OLD)
    assert srv.age('enlil') == 0


# -------------------------------------------- what the operator is shown

class _Client(hd.HamClockData):
    """The real client data layer, talking to the real request handler."""

    def __init__(self, srv):
        hd.HamClockData.__init__(self)
        self._srv = srv

    def _request(self, path, timeout):
        status, body = self._srv.get(path)
        if status != 200:
            raise urllib.error.HTTPError(path, status, 'x', {}, None)
        return _Resp(body, {})


def _poll_client(client, srv, monkeypatch):
    def urlopen(req, timeout=None):
        path = getattr(req, 'full_url', req).split('localhost:8080', 1)[1]
        status, body = srv.get(path)
        if status != 200:
            raise urllib.error.HTTPError(path, status, 'x', {}, None)
        return _Resp(body, {})
    monkeypatch.setattr(hd, 'urlopen', urlopen)
    client.refresh_data()
    client.refresh_images()


def test_the_dec_13_drap_map_is_labelled_with_its_age(srv, monkeypatch):
    """The report's own situation, end to end: NOAA's map of 09:35 UTC, sent
    again every 15 minutes, on the panel at 18:21 UTC."""
    srv.answers['drap'] = NEW
    srv.poll('real_drap', OLD)
    while srv.clock.time() + POLL <= REPORT_AT:
        srv.poll('real_drap', OLD)
        srv.answers['drap'] = _png((srv.clock.wall // POLL % 250, 9, 9))
        server.fetch_drap()                 # the aurora feed keeps moving
    srv.clock.wall = float(REPORT_AT)
    client = _Client(srv)
    _poll_client(client, srv, monkeypatch)
    assert hp._image_status_text(client, 'real-drap') == 'D-layer 8h old'
    assert hp._image_status_text(client, 'drap') is None


def test_the_old_map_never_outlives_its_label(srv, monkeypatch):
    """When the stall ends, the health poll that takes the label off also
    makes the picture due, instead of leaving the old one up, unlabelled, for
    the rest of its 15 minutes."""
    monkeypatch.setattr(hd, 'time', srv.clock)
    monkeypatch.setattr(hp, 'time', srv.clock)
    srv.poll('real_drap', OLD, times=37)
    client = _Client(srv)
    _poll_client(client, srv, monkeypatch)

    def due():
        return 'real-drap' in (client._due_image_keys(srv.clock.time()) or ())
    assert hp._image_status_text(client, 'real-drap') == 'D-layer 9h old'
    assert not due()
    srv.clock.tick(60 - POLL)
    srv.poll('real_drap', NEW)
    client.refresh_data()
    assert hp._image_status_text(client, 'real-drap') is None
    assert due()
    client.refresh_images(['real-drap'])
    assert client.images['real-drap'] == NEW
    # Once, not at every poll from here on; nor for a server that is down,
    # whose last ages no longer describe anything.
    for _ in range(5):
        srv.clock.tick(60)
        client.refresh_data()
        assert not due()
    monkeypatch.setattr(hd, 'urlopen', _refuse)
    srv.clock.tick(300)
    client.refresh_data()
    assert not due()


def test_the_server_names_the_picture_it_serves(srv):
    """The client works the same name out of the bytes it is sent. If the two
    ever disagreed, every picture would be fetched again every minute."""
    for product, (fetcher, _mark, _key, age) in PRODUCTS.items():
        srv.answers[product] = _pair(product)[0]
        assert srv.health()[age.replace('_age', '_id')] is None
        getattr(server, fetcher)()
    health = srv.health()
    for key, name in hd.HamClockData.IMAGE_HEALTH.items():
        path = hd.HamClockData._IMAGE_ENDPOINTS[key]
        assert health[name + '_id'] == hd.picture_id(srv.get(path)[1])


def _client_of(srv, monkeypatch):
    monkeypatch.setattr(hd, 'time', srv.clock)
    client = _Client(srv)
    _poll_client(client, srv, monkeypatch)
    return client, lambda: 'real-drap' in (
        client._due_image_keys(srv.clock.time()) or ())


def test_a_picture_filed_while_ours_was_on_its_way_is_not_missed(
        srv, monkeypatch):
    """The server files a new map after answering our request and before the
    rest of our batch is in: ours is then stamped later than the newer one."""
    srv.poll('real_drap', OLD)
    client, due = _client_of(srv, monkeypatch)
    ask = client._request

    def slow(path, timeout):
        answer = ask(path, timeout)
        if path == client._IMAGE_ENDPOINTS['real-drap']:
            srv.poll('real_drap', NEW)
            srv.clock.tick(5)
        return answer
    client._request = slow
    client.refresh_images(['real-drap'])
    client._request = ask
    assert client.images['real-drap'] == OLD and not due()
    srv.clock.tick(60)
    client.refresh_data()
    assert due()


def test_a_clock_set_back_does_not_refetch_every_minute(srv, monkeypatch):
    srv.poll('real_drap', OLD)
    srv.clock.step(-HOUR)
    client, due = _client_of(srv, monkeypatch)
    for _ in range(10):
        srv.clock.tick(60)
        client.refresh_data()
        assert not due()


def test_an_undecodable_picture_keeps_its_backoff(srv, monkeypatch):
    """Dropped, it is still the server's latest: nothing new to fetch until
    the server has another."""
    srv.poll('real_drap', OLD)
    client, due = _client_of(srv, monkeypatch)
    client.mark_image_undecodable('real-drap', retry_in=600)
    assert 'real-drap' not in client.images
    srv.clock.tick(60)
    client.refresh_data()
    assert not due()
    srv.poll('real_drap', NEW)
    srv.clock.tick(60 - POLL)
    client.refresh_data()
    assert due()


def _refuse(req, timeout=None):
    raise urllib.error.URLError('connection refused')


# ------------------------------------------------ the client's log

def _pygame_kiosk(script):
    """(the hamclock-kiosk unit, kiosk.sh) the installer writes for the
    pygame display."""
    with io.open(os.path.join(ROOT, script), encoding='utf-8') as f:
        text = f.read()
    units = re.findall(
        r'tee /etc/systemd/system/hamclock-kiosk\.service[^\n]*<<EOF\n'
        r'(.*?)\nEOF\n', text, re.S)
    units = [u for u in units
             if '\nExecStart=/opt/hamclock-lite/kiosk.sh\n' in u + '\n']
    launchers = [s for s in re.findall(
        r"<<\s*'KIOSKEOF'\n(.*?)\nKIOSKEOF\n", text, re.S)
        if 'hamclock_pygame.py' in s]
    assert len(units) == 1 and launchers, (script, len(units))
    return units[0], launchers


@pytest.mark.parametrize('script', ['kiosk-install.sh', 'offline-install.sh'])
def test_the_display_clients_log_reaches_the_journal(script):
    """The unit's output is /dev/tty7, which the display needs, and stderr
    follows it unless told otherwise (systemd.exec(5): StandardError defaults
    to inherit). _log() and every failure the client prints go to stderr."""
    unit, launchers = _pygame_kiosk(script)
    # The [Service] section: systemd ignores the line anywhere else.
    lines = re.search(r'^\[Service\]\n(.*?)(?=^\[)', unit, re.S | re.M)
    lines = lines.group(1).split('\n')
    assert 'StandardInput=tty' in lines and 'StandardOutput=tty' in lines
    assert [ln for ln in lines if ln.startswith('StandardError')] == [
        'StandardError=journal']
    # And nothing between the client and the unit takes it away first.
    for launcher in launchers:
        starts = [ln.strip() for ln in launcher.split('\n')
                  if 'hamclock_pygame.py' in ln and not
                  ln.lstrip().startswith('#')]
        assert starts == ['python3 /opt/hamclock-lite/hamclock_pygame.py']
