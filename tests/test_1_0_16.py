"""1.0.16: a backup for the DX spots that exists.

The stand-in for HamQTH was a page that had been taken down long ago, so
whenever HamQTH was away the Pi got no new spots. It asks hamhq.app now, which
collects its spots elsewhere, and turns them into what HamQTH would have sent.
"""
import copy
import json
import os
import sys

import pygame
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import hamclock_pygame as hp      # noqa: E402
import server                     # noqa: E402

MAIN, BACKUP = 'www.hamqth.com', 'hamhq.app'

# The same two spots in the words of either source
HAMQTH = (b'W1AW^7035.0^DL0HQ^CW CQ^2258 2026-12-23^L^E^EU^40M^Germany^230\n'
          b'K1ABC^1830.5^W1AW/7^^0003 2026-12-24^^^NA^160M^United States^291\n')
HAMHQ = [
    {'id': 'W1AW-DL0HQ-7035', 'spotter': 'W1AW', 'dx': 'DL0HQ',
     'frequency': 7035, 'band': '40M', 'mode': 'CW', 'comment': 'CW CQ',
     'time': '2026-12-23T22:58:00.000Z'},
    {'id': 'K1ABC-W1AW/7-1830.5', 'spotter': 'K1ABC', 'dx': 'W1AW/7',
     'frequency': 1830.5, 'band': '160M', 'mode': '', 'comment': '',
     'time': '2026-12-24T00:03:00.000Z'},
]


class _Response(object):
    def __init__(self, body):
        self._body = body
        self.headers = {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def ask(monkeypatch):
    """ask(main, backup) runs one fetch; an answer is bytes, or an exception.
    Returns (hosts asked, spots). Nothing of it stays behind in the server."""
    for name in ('CACHE', '_STAMPED_AT', '_FETCH_STATS', '_FIRST_OK_S'):
        monkeypatch.setattr(server, name, copy.deepcopy(getattr(server, name)))
    for key in ('dxspots', 'dxspots_bytes'):
        server.CACHE[key] = None

    def run(main, backup):
        asked, answers = [], {MAIN: main, BACKUP: backup}

        def urlopen(req, timeout=None):
            host = req.full_url.split('/')[2]
            asked.append(host)
            if isinstance(answers[host], Exception):
                raise answers[host]
            return _Response(answers[host])
        monkeypatch.setattr(server, 'urlopen', urlopen)
        server.fetch_dx()
        return asked, server.CACHE['dxspots']
    return run


DOWN = OSError('away')


def _json(value):
    return json.dumps(value).encode('utf-8')


def test_the_backup_gives_exactly_what_hamqth_would_have(ask):
    asked, usual = ask(HAMQTH, DOWN)
    assert asked == [MAIN], 'nobody else is asked while HamQTH answers'
    assert len(usual) == 2
    body = server.CACHE['dxspots_bytes']
    server.CACHE['dxspots'] = server.CACHE['dxspots_bytes'] = None
    asked, instead = ask(DOWN, _json(HAMHQ))
    assert asked == [MAIN, BACKUP]
    assert instead == usual
    assert server.CACHE['dxspots_bytes'] == body


@pytest.mark.parametrize('main', [DOWN, b'', b'<html>back soon</html>\n'],
                         ids=['away', 'empty', 'a web page'])
def test_it_steps_in_whatever_is_wrong_with_hamqth(ask, main):
    asked, spots = ask(main, _json(HAMHQ))
    assert asked == [MAIN, BACKUP]
    assert [s['dx'] for s in spots] == ['DL0HQ', 'W1AW/7']


@pytest.mark.parametrize('backup', [
    DOWN, b'[]', b'<html>back soon</html>', b'{"error":"no"}', b'[1, null]',
], ids=['away', 'no spots', 'a web page', 'an error', 'not spots'])
def test_with_both_away_the_last_spots_stay_and_keep_their_age(ask, backup):
    _, before = ask(HAMQTH, DOWN)
    stamp = server.CACHE['dx_updated']
    errors = server._FETCH_STATS['dx']['errors']
    asked, after = ask(DOWN, backup)
    assert asked == [MAIN, BACKUP]
    assert after == before
    assert server.CACHE['dx_updated'] == stamp
    assert server._FETCH_STATS['dx']['errors'] == errors + 1


def test_an_entry_that_is_no_use_is_left_out(ask):
    bare = {'dx': ' DL0HQ ', 'frequency': '7035', 'spotter': None}
    odd = {'dx': 'W1AW', 'frequency': 14025, 'time': 5, 'comment': 7}
    _, spots = ask(DOWN, _json([
        None, 'text', 7, [], {}, {'dx': 'W1AW'}, {'frequency': 7035},
        {'dx': '', 'frequency': 7035}, {'dx': 5, 'frequency': 7035},
        {'dx': 'W1AW', 'frequency': 'abc'}, {'dx': 'W1AW', 'frequency': None},
        {'dx': 'W1AW', 'frequency': float('nan')},
        {'dx': 'W1AW', 'frequency': float('inf')},
        {'dx': 'W1AW', 'frequency': -7035}, bare, odd]))
    assert [(s['dx'], s['frequency'], s['band'], s['spotter'], s['time'],
             s['comment']) for s in spots] == [
        ('DL0HQ', '7035.0', '40m', '', '', ''),
        ('W1AW', '14025.0', '20m', '', '', '7')]


def test_it_takes_as_many_as_hamqth_is_asked_for(ask):
    many = [dict(HAMHQ[0], dx='K%dABC' % i) for i in range(30)]
    _, spots = ask(DOWN, _json(many))
    assert 'limit=15' in server.DX_URL
    assert [s['dx'] for s in spots] == ['K%dABC' % i for i in range(15)]


def test_a_row_on_the_screen_looks_the_same_from_either_source(
        ask, monkeypatch):
    pygame.init()
    size = (1440, 900)
    fonts, theme = hp._make_fonts(size), hp.THEMES['kstate']
    rect = hp._get_layout(size)['dx_spots']
    real, rows = hp._blit_fit, []

    def spy(screen, font, text, *a, **kw):
        rows[-1].append(str(text))
        return real(screen, font, text, *a, **kw)
    monkeypatch.setattr(hp, '_blit_fit', spy)
    for answers in ((HAMQTH, DOWN), (DOWN, _json(HAMHQ))):
        server.CACHE['dxspots'] = server.CACHE['dxspots_bytes'] = None
        ask(*answers)
        rows.append([])
        hp.draw_dx_spots(pygame.Surface(size), rect,
                         json.loads(server.CACHE['dxspots_bytes']),
                         fonts, theme)
    assert rows[0] == rows[1]
    assert rows[1][5:] == ['7035.0', '40m', 'DL0HQ', 'W1AW', '2258',
                           '1830.5', '160m', 'W1AW/7', 'K1ABC', '0003']


@pytest.mark.parametrize('name', ['server.py', 'offline-install.sh',
                                  'README.md'])
def test_nobody_is_sent_to_the_page_that_is_gone(name):
    with open(os.path.join(ROOT, name), encoding='utf-8') as f:
        assert 'ha8tks' not in f.read().lower()
