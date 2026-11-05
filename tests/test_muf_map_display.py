"""Regression tests for the MUF map appearing on the native pygame client.

Root cause captured here: the client fetched /api/muf-map into
data.images['muf-map'] every image cycle but NO panel ever blitted it — the
MUF slot was text-only ('(Map available in web UI)'). The propagation panel's
tab list and image-key map were also function-local, so nothing could assert
the wiring. These tests pin two contracts:

  1. The propagation panel exposes a 'muf' tab wired to the 'muf-map' image
     key (module-level PROP_TABS / PROP_TAB_IMAGE_KEY).
  2. A real PNG placed in data.images['muf-map'] actually reaches the screen
     via the same _ImageStore -> draw_muf_text path the render loop uses
     (i.e. pixels change) — the assertion that would have caught the gap.
"""
import io
import os

os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
os.environ.setdefault('HAMCLOCK_DEBUG', '1')

import pygame
import pytest

import hamclock_pygame as hp


def test_muf_map_is_rendered_in_the_centre_panel():
    """The map must reach the screen. It originally did not render at all;
    then it lived in a propagation tab; it now occupies the centre panel.
    The mechanism has changed twice — the requirement has not.
    """
    import inspect
    import re
    src = inspect.getsource(hp)
    i = src.index("mid_inner = draw_panel")
    window = src[i:i + 900]
    assert "'muf-map'" in window, (
        "the centre panel must resolve the 'muf-map' image the data layer "
        "fetches, or the map is downloaded every cycle and thrown away")
    # 1.0.12: decoded and fitted by the image-prep thread; the panel takes
    # the finished surface from the loop's _ImageStore.
    m = re.search(r"(\w+) = image_store\.surface\(data, 'muf-map'\)", window)
    assert m, "the centre panel must take the decoded map, not just name it"
    assert re.search(r"draw_muf_text\([^)]*\bsurf=%s\b" % m.group(1), window), (
        "the centre panel must hand the decoded map to draw_muf_text")
    # draw_muf_text must be able to accept and blit that surface.
    sig = inspect.signature(hp.draw_muf_text)
    assert 'surf' in sig.parameters, "draw_muf_text takes no image"


def test_muf_key_still_resolves_for_anything_holding_the_old_name():
    assert hp.PROP_TAB_IMAGE_KEY.get('muf') == 'muf-map'


def test_muf_map_key_matches_data_layer_endpoint():
    # Guard against drift between the client tab wiring and the endpoint the
    # data layer actually populates.
    import hamclock_data
    assert 'muf-map' in hamclock_data.HamClockData._IMAGE_ENDPOINTS


class _FakeData:
    """Minimal stand-in for hamclock_data.DataClient's read surface."""
    def __init__(self, images):
        self.images = images
        self.image_fetched_at = {k: 123.0 for k in images}
        self.last_image_refresh = 123.0


def _make_png_bytes(size, color):
    surf = pygame.Surface(size)
    surf.fill(color)
    buf = io.BytesIO()
    pygame.image.save(surf, buf, 'muf.png')  # namehint picks the PNG encoder
    return buf.getvalue()


def test_muf_map_png_blits_onto_screen():
    # Rendering path parity: feed a known-color PNG through the exact helpers
    # the render loop uses for the centre panel (an _ImageStore given the
    # loop's own _image_boxes, then draw_muf_text into the panel's inner
    # rect) and assert it paints.
    pygame.display.init()
    pygame.font.init()
    screen = pygame.display.set_mode((720, 450))
    try:
        theme = hp.THEMES['kstate']
        card = theme['card']
        fonts = hp._make_fonts()
        layout = hp._get_layout(screen.get_size())
        png = _make_png_bytes((120, 80), (210, 40, 40))
        data = _FakeData({'muf-map': png})

        store = hp._ImageStore(hp._ImagePrep(threaded=False))
        store.update(data, hp._image_boxes(layout, fonts), 0.0)
        surf = store.surface(data, 'muf-map')
        assert surf is not None, "the image store must decode the muf-map PNG"

        screen.fill(card)
        map_rect = hp.draw_muf_text(screen, hp._panel_inner_rect(layout['muf']),
                                    {}, fonts, theme, surf=surf)
        assert map_rect is not None, "draw_muf_text placed no map"

        # The map fills its rect; an interior pixel must differ from the card
        # background (i.e. something actually got blitted), and be the PNG's.
        px = tuple(screen.get_at(map_rect.center))[:3]
        assert px != tuple(card), (
            "muf-map PNG did not reach the screen — panel still shows only "
            "the card background")
        assert all(abs(a - b) <= 8 for a, b in zip(px, (210, 40, 40))), px
    finally:
        pygame.display.quit()
