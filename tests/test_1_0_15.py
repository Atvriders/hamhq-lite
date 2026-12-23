"""1.0.15: the project is on GitHub as hamhq-lite, the Pi says who it is.

Everything the Pi asks for comes from people who offer it for free. A name that
leads to somebody lets them say when a Pi misbehaves, before they block it.
"""
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import server                     # noqa: E402

NAME = 'HamHQ-Lite/1.0 (+https://hamhq.app)'


def _read(name):
    with open(os.path.join(ROOT, name), encoding='utf-8') as f:
        return f.read()


def test_every_source_is_told_who_asks(monkeypatch):
    """Runs every fetcher that leaves the house against a dead network, and
    looks at what each would have sent."""
    asked = []

    def nobody_home(req, *a, **kw):
        asked.append((req.full_url, req.get_header('User-agent')))
        raise OSError('no network in tests')
    monkeypatch.setattr(server, 'urlopen', nobody_home)
    fetchers = sorted(n for n in dir(server) if n.startswith('fetch_'))
    assert len(fetchers) >= 5, fetchers
    for name in fetchers:
        try:
            getattr(server, name)()
        except Exception:         # a fetcher may pass the failure on
            pass
    server.lookup_callsign('W1AW')

    hosts = {re.match(r'https://([^/]+)/', url).group(1) for url, _ in asked}
    for host in ('www.hamqsl.com', 'www.hamqth.com', 'www.ha8tks.hu',
                 'services.swpc.noaa.gov', 'prop.kc2g.com', 'callook.info',
                 'api.hamdb.org'):
        assert host in hosts, (host, sorted(hosts))
    assert {ua for _, ua in asked} == {NAME}


def test_hamdb_gets_the_program_name_it_asks_for_in_the_address():
    assert "https://api.hamdb.org/{call}/json/hamhq-lite'" in _read('server.py')


NAMED = ['README.md', 'offline-install.sh', 'install.sh', 'kiosk-install.sh',
         'server.py', 'index.html', 'hamclock_pygame.py']
NAMED += [os.path.join('scripts', n)
          for n in sorted(os.listdir(os.path.join(ROOT, 'scripts')))
          if n.endswith(('.sh', '.py'))]


@pytest.mark.parametrize('name', NAMED)
def test_nothing_sends_people_to_the_old_repository(name):
    text = _read(name)
    assert 'Atvriders/hamclock-pi1' not in text
    assert not re.search(r'cd \S*hamclock-pi1', text)


def test_the_readme_clones_and_enters_the_same_folder():
    text = _read('README.md')
    assert 'git clone https://github.com/Atvriders/hamhq-lite.git\n' in text
    # /opt/hamclock-lite, where the installer puts things, is another matter
    entered = set(re.findall(r'^cd (?:~/)?([^/~\s]\S*)', text, re.M))
    assert entered == {'hamhq-lite'}


SETUP = re.compile(
    r"^# Install the hamhq-setup command.*?\n(.*?^sudo ln [^\n]*\n)",
    re.M | re.S)


@pytest.mark.parametrize('name', ['kiosk-install.sh', 'offline-install.sh'])
def test_the_setup_command_works_under_both_names(name, tmp_path):
    """Runs the installer's own lines with /usr/local/bin and python3 replaced."""
    text = _read(name)
    block = SETUP.search(text)
    assert block, 'the lines that install the command were not found'
    lines = (block.group(1).replace('sudo ', '')
             .replace('/usr/local/bin/', '%s/' % tmp_path)
             .replace('python3 ', 'echo '))
    for _ in range(2):            # an update runs them again
        subprocess.run(['sh', '-euc', lines], check=True,
                       stdout=subprocess.DEVNULL)
    said = [subprocess.run([str(tmp_path / cmd), '--callsign', 'W1 AW'],
                           check=True, capture_output=True, text=True).stdout
            for cmd in ('hamhq-setup', 'hamclock-setup')]
    assert said[0] == said[1] == (
        '/opt/hamclock-lite/hamclock_pygame.py --setup-cli --callsign W1 AW\n')
    # What people are told to type is the new name
    assert "sudo hamhq-setup" in text and "'sudo hamclock-setup" not in text
