"""1.0.14: the project is called HamHQ, and its site is hamhq.app.

The Pi asks the site for updates and sends its reports there, so its address
is not decoration: with one that is dead, as the old one was for some hours on
the day of the move, a Pi can do neither. Files, folders, services and settings
keep the names they have on the Pis already installed; only what a person
reads, and where it connects, changes.
"""
import os
import re
import sys
import time

import pygame
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'scripts'))
import hamclock_pygame as hp      # noqa: E402
import make_version_manifest      # noqa: E402
import server                     # noqa: E402

SITE = 'https://hamhq.app'


def _read(name):
    with open(os.path.join(ROOT, name), encoding='utf-8') as f:
        return f.read()


SHIPPED = ['server.py', 'index.html', 'hamclock_data.py', 'hamclock_pygame.py',
           'hamclock_tkinter.py', 'install.sh', 'kiosk-install.sh',
           'offline-install.sh']
SHIPPED += [os.path.join(d, n) for d in ('scripts', 'systemd')
            for n in sorted(os.listdir(os.path.join(ROOT, d)))
            if n.endswith(('.sh', '.py', '.service', '.path', '.timer'))]
DOCS = ['README.md', os.path.join('docs', 'versioning.md')]


@pytest.mark.parametrize('name', SHIPPED + DOCS)
def test_nothing_points_at_the_old_address(name):
    assert 'hamclock-reborn.org' not in _read(name)


def test_reports_updates_and_the_manifest_use_the_same_site():
    assert hp.TELEMETRY_URL == SITE + '/api/telemetry'
    assert make_version_manifest.DEFAULT_BASE_URL == SITE
    for name in ('scripts/hamclock-update.sh', 'offline-install.sh'):
        assert 'BASE_URL="%s"\n' % SITE in _read(name), name
    assert 'curl -sL %s/downloads/pi1-install.sh | bash' % SITE in (
        _read('README.md'))


# The class names are code, and the tests and the embedded copies share them.
OLD_NAME = re.compile(r'HamClock(?!Data\b|TkApp\b)|HAMCLOCK (?:LITE|SET)')


@pytest.mark.parametrize('name', SHIPPED)
def test_no_text_still_says_the_old_name(name):
    found = [line.strip() for line in _read(name).splitlines()
             if OLD_NAME.search(line)]
    assert not found, found[:5]


def test_the_header_says_the_new_name(monkeypatch):
    pygame.init()
    size = (1440, 900)
    drawn = []
    real = hp._blit_fit

    def spy(screen, font, text, *a, **kw):
        drawn.append(str(text))
        return real(screen, font, text, *a, **kw)
    monkeypatch.setattr(hp, '_blit_fit', spy)
    hp.draw_header(pygame.Surface(size), hp._get_layout(size)['header'],
                   'W1AW', hp._make_fonts(size), hp.THEMES['kstate'])
    assert drawn[:2] == ['HamHQ Lite', 'W1AW']


def test_what_the_pi_tells_other_sites_carries_no_old_name():
    assert 'hamclock' not in server.UA.lower()
    assert '/json/hamclock' not in _read('server.py')


def test_the_updater_follows_the_site_when_it_moves_but_only_over_https():
    """1.0.13 and older cannot: their curl stops at a redirect, so moving the
    site cut them off. Every download has to have both flags."""
    calls = re.findall(r'curl -f[^\n]*(?:MANIFEST_URL|INSTALLER_URL)[^\n]*',
                       _read('scripts/hamclock-update.sh'))
    assert len(calls) == 2, calls
    for call in calls:
        assert re.search(r'\s-[a-zA-Z]*L\b', call), call
        assert "--proto '=https'" in call, call


def test_a_reading_being_stamped_never_looks_old_for_a_moment(monkeypatch):
    """The Pi starts with its clock hours behind. A stamp made then is dated by
    the monotonic clock, unless the two halves of a new stamp disagree; then it
    is read off the wall clock. So the visible half has to come first, or for
    an instant the OLD stamp is read that way, and is as old as the step."""
    seen = []

    class _Watched(dict):
        def __setitem__(self, key, value):
            dict.__setitem__(self, key, value)
            if key == 'solar_updated':
                seen.append(server._age_of('solar_updated', time.time()))

    before_ntp = time.time() - 6 * 3600.0
    monkeypatch.setattr(server, 'CACHE', _Watched(server.CACHE))
    monkeypatch.setattr(server, '_STAMPED_AT', _Watched())
    server.CACHE['solar_updated'] = before_ntp
    server._STAMPED_AT['solar_updated'] = (before_ntp, time.monotonic())
    del seen[:]
    server._stamp('solar_updated')
    assert len(seen) == 2 and max(seen) <= 1, seen
