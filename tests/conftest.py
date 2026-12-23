"""Shared pytest fixtures and environment setup for the hamclock-pi1 suite.

Sets SDL_VIDEODRIVER=dummy and HAMCLOCK_DEBUG=1 BEFORE pygame is imported
anywhere in the test session. Every later phase (perf harness, theme
pixel-sample, wizard --inject-events bench) assumes these are in place.
"""
import os
import sys
import tempfile
import threading

import pytest

# Must run before any `import pygame` in any test module.
os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("HAMCLOCK_DEBUG", "1")

# Render in the face the Pi actually uses (see tests/fonts/README.md). Without
# this a desktop resolves SysFont('monospace') to DejaVu, whose faces are
# 14-19% taller than the Pi's, and every pixel measurement in the suite
# describes a display that does not exist.
os.environ.setdefault(
    "HAMCLOCK_FONT",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "fonts", "FreeMonoBold.ttf"))

# 1.0.12: the render loop decodes images on a worker thread. The suite runs it
# inline instead (on the render thread, at the start of the frame that first
# sees the bytes), so a run of the loop is deterministic and a fake-clock
# harness never races a real thread. The threaded path has its own tests in
# test_1_0_12.py, which build their own _ImagePrep.
os.environ.setdefault("HAMCLOCK_IMAGE_PREP", "inline")

# Tier 2.1: server.CACHE_DIR is read at import time and defaults to
# /var/cache/hamclock-lite. tests/test_muf_rasterize.py calls server.fetch_muf()
# directly, which now write-throughs the rendered PNG — point that at a temp
# dir so the suite never touches (or needs root for) the real cache.
os.environ.setdefault("HAMCLOCK_CACHE_DIR",
                      tempfile.mkdtemp(prefix="hamclock-cache-"))


def _main_thread_nice():
    try:
        return os.getpriority(os.PRIO_PROCESS, threading.get_native_id())
    except Exception:
        return None


@pytest.fixture(autouse=True)
def _render_thread_priority_untouched():
    """1.0.12's image-prep worker lowers ITS OWN priority so the render thread
    wins the Pi's one core. A regression that reniced the calling thread
    instead — the render thread, on the Pi — once passed the whole suite: by
    the time the priority test ran, earlier threaded tests had already pushed
    the main thread to nice 19, and 19 == min(19, 19 + 10). So every test
    checks that the main thread's priority is the one it started with."""
    before = _main_thread_nice()
    yield
    after = _main_thread_nice()
    assert before == after, (
        'the main (render) thread was reniced from %r to %r' % (before, after))


@pytest.fixture(autouse=True)
def _image_ages_start_fresh():
    """server.py remembers, per product, when the picture it holds was new and
    which ones it held before. Tests swap CACHE under it, so what one test
    filed must not date another's pictures."""
    server = sys.modules.get('server')
    memories = [getattr(server, name, None) for name in
                ('_NEW_AT', '_SEEN', '_IDS', '_STAMPED_AT')]
    for memory in memories:
        if memory is not None:
            memory.clear()
    yield
