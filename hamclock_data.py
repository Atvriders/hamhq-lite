"""Shared data-fetching layer for HamClock Lite native GUI clients.

Polls the same /api/* endpoints the browser uses, caching JSON dicts and
raw image bytes for Pygame/Tkinter kiosks on Raspberry Pi 1.
"""

import json
import threading
import time
import urllib.error
import urllib.request
import zlib
# Re-exported so tests can monkeypatch 'hamclock_data.urlopen' / 'Request'
# and _fetch_json picks up the fake — keeps the patch site stable across
# refactors of the request helper.
from urllib.request import Request, urlopen


def picture_id(data):
    """Names a picture by its content, as server.py's /api/health does."""
    return '%x-%08x' % (len(data), zlib.crc32(data) & 0xffffffff)


class HamClockData:
    """Thread-safe data-fetching layer for HamClock Lite native clients.

    Polls /api/* JSON endpoints and binary image endpoints on configurable
    intervals. Native GUI code reads the cached attributes directly
    (they're updated in-place by the background thread).

    Attribute usage is lock-free for single-reader GUI loops: the GIL
    makes single-key dict reads atomic, and the background thread only
    does whole-dict assignments. For multi-reader scenarios, use the
    lock() context manager.
    """

    DEFAULT_SERVER = 'http://localhost:8080'
    USER_AGENT = 'HamClockNative/1.0'
    JSON_TIMEOUT = 10
    IMAGE_TIMEOUT = 20

    # Tier 1.4: per-key retry backoff. Index N is the delay (seconds) after
    # the Nth consecutive failure of that key; the last entry repeats
    # forever. Retries therefore land at cumulative 5/15/35/75/135 s and
    # then once a minute, instead of the old "one shot, then nothing for
    # 900 s" behaviour that left the propagation panel blank for 15 minutes
    # after a single cold-boot miss.
    IMAGE_RETRY_BACKOFF = (5, 10, 20, 40, 60)

    _JSON_ENDPOINTS = {
        'solar': '/api/solar',
        'bands': '/api/bands',
        'dxspots': '/api/dxspots',
        'health': '/api/health',
    }
    _IMAGE_ENDPOINTS = {
        'solar-image': '/api/solar-image',
        # ?fmt=png matters: without it the server falls back to serving the
        # raw KC2G SVG while the rasterize is still running, and pygame cannot
        # decode SVG. _fetch_binary treats any HTTP 200 as success, so those
        # undecodable bytes were cached as a satisfied fetch and the key was
        # not retried until the next 900 s cycle — 15 minutes of a blank MUF
        # panel. With ?fmt=png the server answers PNG-or-503, and a 503 is a
        # real failure that the retry backoff picks up within seconds.
        'muf-map': '/api/muf-map?fmt=png',
        'enlil': '/api/enlil',
        'drap': '/api/drap',
        'real-drap': '/api/real-drap',
    }

    # What /api/health calls each image: '<name>_age' is the seconds since the
    # server's copy was new (for Enlil, since its source last confirmed it), or
    # -1 for unknown, and '<name>_id' names that copy by its content.
    IMAGE_HEALTH = {
        'solar-image': 'sdo',
        'muf-map': 'muf',
        'enlil': 'enlil',
        'drap': 'drap',
        'real-drap': 'real_drap',
    }

    def __init__(self, server_url='http://localhost:8080'):
        """Initialize with the HamClock server URL (default localhost:8080)."""
        self.server_url = server_url.rstrip('/')
        # JSON cache
        self.solar = {}
        self.bands = {}
        self.dxspots = []
        self.health = {}
        # Binary image cache
        self.images = {}
        # Timestamps (Unix seconds; 0 means never)
        self.last_data_refresh = 0
        self.last_image_refresh = 0
        # last_data_refresh is stamped after every poll, including one in
        # which all four requests failed, so it cannot say whether the server
        # is there. last_contact is the last poll the server actually answered
        # (a 200 or a 304), and health_at the moment `health` last came back
        # fresh — the instant its ages were true. The status bar needs both:
        # with the server down, the ages in the last health dict keep growing
        # from health_at, and "server silent" is measured from last_contact.
        self.last_contact = 0
        self.health_at = 0
        # Per-image refresh timestamps (epoch seconds). Maps image_key
        # ('solar-image' | 'muf-map' | 'enlil' | 'drap' | 'real-drap')
        # to the epoch-second of that key's last SUCCESSFUL fetch — moved on
        # every one, whether or not the bytes differ. Ages are read from it.
        self.image_fetched_at = {}
        # When each key's bytes last CHANGED: stamped on a fetch only when it
        # brought bytes different from the ones held (a first arrival counts,
        # and so does a payload arriving after mark_image_undecodable dropped
        # the last one). Every image is re-polled every 900 s whether or not
        # upstream has published anything; the Nov 2026 report caught two of
        # five refetches byte-identical, and the client decoded and scaled
        # each one again. The pygame client keys its decoded surfaces on this.
        self.image_changed_at = {}
        # picture_id() of the bytes each key was last sent, kept when
        # mark_image_undecodable drops them: until the server's copy differs
        # from it, there is nothing new to fetch.
        self.image_ids = {}
        # Tier 1.4 retry scheduling, both keyed by image_key.
        #   image_next_due[key]    epoch second at/after which key may be
        #                          attempted again (missing => due now)
        #   image_fail_streak[key] consecutive failures; indexes
        #                          IMAGE_RETRY_BACKOFF
        # Written only by the fetch thread; single-key reads are atomic
        # under the GIL, so GUI code may sample them without the lock.
        self.image_next_due = {}
        self.image_fail_streak = {}
        # Slow (healthy) image cadence in seconds. _run() overwrites this
        # with the caller's image_interval; the default matches
        # start_background()'s so a manual refresh_images() before the
        # thread starts schedules sanely.
        self._image_interval = 900
        # Errors (most recent error per key, None if last fetch succeeded)
        self.errors = {}
        # 1.0.12: (bytes, when) of the payload mark_image_undecodable last
        # dropped, per key. A refetch that brings exactly those bytes again
        # within one slow image interval is a failed attempt (see
        # refresh_images): without this, an upstream that keeps serving one
        # bad body (an HTML error page cached as an image) was fetched and
        # handed to the decoder every ~5 s, each success resetting the
        # backoff it should have been climbing. After the interval the same
        # bytes are tried once more, so a failure that was not the bytes'
        # fault (memory, say) clears itself on the first attempt after 15
        # minutes (within 16: the backoff's ceiling is 60 s). The interval is
        # measured on time.time(), the clock image_next_due runs on: a
        # backward step already holds every feed until the wall clock
        # catches up, and this window adds at most its own 15 minutes.
        self._undecodable = {}
        # 1.0.12: per key, True when its latest attempt got no payload at all
        # (an HTTP error, a timeout, nothing listening) and False when it got
        # bytes back, readable or not. Published by refresh_images with the
        # bytes. The pygame client keeps a dropped payload's last good
        # picture up, labelled 'image data not readable', only while that
        # payload is still the latest news for the key: once the requests
        # themselves fail, the picture comes down, as it did in 1.0.11 (the
        # SDO and MUF panels report the outage; the propagation panel leaves
        # that tab out of its rotation until the feed is back). (A feed that
        # fails without sending a bad payload first keeps its bytes here,
        # and so its picture, which the client labels with its age.)
        self.image_fetch_failed = {}
        # Tier 2c perf: ETags by path so we can replay If-None-Match on the
        # next poll. ~80% of /api/{solar,bands,dxspots} polls land on
        # unchanged data; a 304 short-circuits the read+json.loads here.
        self._etags = {}
        # Internal
        self._lock = threading.Lock()
        self._running = False
        self._thread = None

    def _request(self, path, timeout):
        url = self.server_url + path
        req = urllib.request.Request(url, headers={'User-Agent': self.USER_AGENT})
        return urllib.request.urlopen(req, timeout=timeout)

    def _fetch_json(self, path):
        """HTTP GET path and parse as JSON. Returns dict/list or None on failure.

        Tier 2c perf: sends If-None-Match when we have a prior ETag for
        this path. Returns None on 304 (caller should keep its cached
        value — same semantics as the existing error path).
        """
        url = self.server_url + path
        req = Request(url, headers={'User-Agent': self.USER_AGENT})
        prev_etag = self._etags.get(path)
        if prev_etag:
            req.add_header('If-None-Match', prev_etag)
        try:
            with urlopen(req, timeout=self.JSON_TIMEOUT) as resp:
                new_etag = resp.headers.get('ETag')
                if new_etag:
                    self._etags[path] = new_etag
                data = json.loads(resp.read().decode('utf-8'))
            self.errors[path] = None
            return data
        except urllib.error.HTTPError as e:
            if e.code == 304:
                # Server says: no change since prev_etag. Skip parse;
                # caller keeps its cached value (existing 'None means
                # don't overwrite' contract in refresh_data).
                self.errors[path] = None
                return None
            self.errors[path] = '{}: {}'.format(type(e).__name__, e)
            return None
        except (urllib.error.URLError, ValueError, OSError) as e:
            self.errors[path] = '{}: {}'.format(type(e).__name__, e)
            return None

    def _fetch_binary(self, path):
        """HTTP GET path and return raw bytes. Returns bytes or None on failure."""
        try:
            with self._request(path, self.IMAGE_TIMEOUT) as resp:
                data = resp.read()
            self.errors[path] = None
            return data
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
            self.errors[path] = '{}: {}'.format(type(e).__name__, e)
            return None

    def _bytes_stamp(self, key):
        """When key's bytes last changed: image_changed_at, falling back to
        image_fetched_at and then the global refresh tick — the same rule as
        the pygame client's _image_stamp."""
        stamp = self.image_changed_at.get(key)
        if stamp is None:
            stamp = self.image_fetched_at.get(key, self.last_image_refresh)
        return stamp

    def mark_image_undecodable(self, key, retry_in=None, stamp=None):
        """Report that key's cached bytes could not be decoded.

        A 200 carrying a payload this client cannot render is a failed fetch in
        every way that matters, but _fetch_binary cannot see that — only the
        decoder can. Without this the key stays "satisfied" until the slow
        cycle comes round again. Schedules a retry on the normal backoff.

        `stamp` names the payload that failed (the client's _image_stamp for
        it). When given and the key's bytes have changed since, the report is
        stale — a newer payload already replaced the bad one — and nothing is
        dropped: the 1.0.12 client decodes on a worker thread, so a verdict
        can reach here after newer bytes have landed.
        """
        try:
            if key not in self._IMAGE_ENDPOINTS:
                return
            with self._lock:
                if stamp is not None and self._bytes_stamp(key) != stamp:
                    return
                streak = self.image_fail_streak.get(key, 0) + 1
                self.image_fail_streak[key] = streak
                if retry_in is None:
                    idx = min(streak, len(self.IMAGE_RETRY_BACKOFF)) - 1
                    retry_in = self.IMAGE_RETRY_BACKOFF[max(0, idx)]
                self.image_next_due[key] = time.time() + retry_in
                # Drop the bad payload so a stale-but-good surface is not
                # rebuilt from it, and so "have we got bytes" stays honest.
                imgs = dict(self.images)
                bad = imgs.pop(key, None)
                self.images = imgs
                if bad is not None:
                    self._undecodable[key] = (bad, time.time())
        except Exception:
            pass

    def refresh_data(self):
        """Fetch the 4 JSON endpoints synchronously."""
        results = {}
        fetched = {}
        answered = False
        for key, path in self._JSON_ENDPOINTS.items():
            data = self._fetch_json(path)
            results[key] = data is not None
            if data is not None:
                fetched[key] = data
            # _fetch_json leaves None here for a 200 and for a 304 alike:
            # either way the server was there.
            if self.errors.get(path, 'unset') is None:
                answered = True
        now = time.time()
        with self._lock:
            if 'solar' in fetched:
                self.solar = fetched['solar'] if isinstance(fetched['solar'], dict) else {}
            if 'bands' in fetched:
                self.bands = fetched['bands'] if isinstance(fetched['bands'], dict) else {}
            if 'dxspots' in fetched:
                self.dxspots = fetched['dxspots'] if isinstance(fetched['dxspots'], list) else []
            if 'health' in fetched:
                self.health = fetched['health'] if isinstance(fetched['health'], dict) else {}
                self.health_at = now
                self._fetch_changed_images(now)
            if answered:
                self.last_contact = now
            self.last_data_refresh = now
        return results

    def _fetch_changed_images(self, now):
        """Make due every image of which the server holds another copy than we do.

        The panels label a picture with the server's age for it, and the two
        arrive on different cadences: ages every minute, pictures every 15. A
        source that came back after a stall took the 'Nh old' label off at the
        next health poll and left the old picture up without it for up to 15
        minutes. It also brings any new picture up within about a minute.

        Compared by content, not by time: an age cannot say which of two
        pictures that crossed each other we were sent, and clocks step. Called
        with a health dict that has just arrived. A key we have had nothing
        for yet is left to its own backoff.
        """
        for key, name in self.IMAGE_HEALTH.items():
            theirs, ours = self.health.get(name + '_id'), self.image_ids.get(key)
            if theirs and ours and theirs != ours:
                self.image_next_due[key] = min(
                    now, self.image_next_due.get(key, now))

    def _next_image_delay(self, key):
        """Seconds to wait before the next attempt of image `key`.

        Healthy keys get the slow cadence; failing keys walk
        IMAGE_RETRY_BACKOFF and saturate on its last entry.
        """
        streak = self.image_fail_streak.get(key, 0)
        if streak <= 0:
            return self._image_interval
        idx = min(streak, len(self.IMAGE_RETRY_BACKOFF)) - 1
        return self.IMAGE_RETRY_BACKOFF[idx]

    def _reschedule_image(self, key, ok, now):
        """Record the outcome of one image attempt and set its next due time.

        Called from a `finally`, so it must not raise for any input.
        """
        if ok:
            self.image_fail_streak[key] = 0
        else:
            self.image_fail_streak[key] = self.image_fail_streak.get(key, 0) + 1
        self.image_next_due[key] = now + self._next_image_delay(key)

    def _due_image_keys(self, now):
        """Image keys whose next-due time has passed, or None if none are.

        Returns None rather than [] in the common case: the 1 s tick calls
        this every second on a single-core ARMv6 box and the quiescent path
        must not allocate.
        """
        due = None
        for key in self._IMAGE_ENDPOINTS:
            if now >= self.image_next_due.get(key, 0.0):
                if due is None:
                    due = []
                due.append(key)
        return due

    def refresh_images(self, keys=None):
        """Fetch image endpoints synchronously. keys=None means all five.

        Every attempted key is rescheduled unconditionally (in a `finally`),
        including on an exception _fetch_binary does not catch — a
        MemoryError escaping the except clause at _fetch_binary would
        otherwise leave the key permanently due and hot-spin the 1 s tick.

        last_image_refresh is stamped only when at least one key came back
        with bytes. Stamping it after a total failure is what used to buy a
        blank panel for a full image_interval.
        """
        if keys is None:
            keys = self._IMAGE_ENDPOINTS
        results = {}
        fetched = {}
        no_payload = {}
        try:
            for key in keys:
                path = self._IMAGE_ENDPOINTS.get(key)
                if path is None:
                    continue
                ok = False
                got = False
                try:
                    data = self._fetch_binary(path)
                    got = data is not None
                    ok = got
                    bad = self._undecodable.get(key) if ok else None
                    if (bad is not None and bad[0] == data
                            and time.time() - bad[1] < self._image_interval):
                        # The very payload the client could not decode, back
                        # again: a failed attempt, not a success. Unpublished
                        # (the client keeps its last good picture) and the
                        # streak climbs the backoff to its 60 s ceiling,
                        # where it used to restart at 5 s on every refetch.
                        ok = False
                        self.errors[path] = 'undecodable payload, unchanged'
                    results[key] = ok
                    if ok:
                        fetched[key] = data
                        self._undecodable.pop(key, None)
                finally:
                    no_payload[key] = not got
                    self._reschedule_image(key, ok, time.time())
        finally:
            # Also a `finally` so bytes already in hand are published even if
            # a later key blows up — those keys are rescheduled 900 s out and
            # dropping their payload here would recreate the blank-panel bug.
            if fetched or no_payload:
                with self._lock:
                    if fetched:
                        self._publish_images(fetched)
                    # After the bytes, never before them: a key whose new
                    # bytes have not been published yet must not already read
                    # "got a payload", or a panel reporting an outage that
                    # followed a dropped payload would put that payload's last
                    # good picture back up, labelled 'not readable', for as
                    # long as the later keys take to fetch.
                    failed = dict(self.image_fetch_failed)
                    failed.update(no_payload)
                    self.image_fetch_failed = failed
        return results

    def _publish_images(self, fetched):
        """Swap in `fetched` ({key: bytes}) and stamp it. Caller holds _lock."""
        # Read the clock after the fetches, not before: image ages should
        # reflect when the bytes landed.
        now = time.time()
        old_images = self.images
        new_images = dict(old_images)
        new_images.update(fetched)
        new_ts = dict(self.image_fetched_at)
        new_changed = dict(self.image_changed_at)
        for key in fetched:
            new_ts[key] = now
            self.image_ids[key] = picture_id(fetched[key])
            # A byte compare: ~0.1 ms for a 170 KB map on the Pi, against a
            # decode of hundreds of ms it avoids.
            if old_images.get(key) != fetched[key]:
                new_changed[key] = now
        # Bytes before stamps. The pygame client keys its prepared surfaces on
        # the stamp, so a lock-free reader that caught a new stamp beside OLD
        # bytes would file the old picture under the new stamp and keep it;
        # new bytes beside an old stamp only delay the picture until the
        # stamps land. (The client also takes lock() for the read; this is
        # the belt to that brace.)
        self.images = new_images
        self.image_fetched_at = new_ts
        self.image_changed_at = new_changed
        self.last_image_refresh = now

    def start_background(self, data_interval=60, image_interval=900):
        """Start a daemon thread that refreshes data/images on their intervals."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, args=(data_interval, image_interval), daemon=True
        )
        self._thread.start()

    def _run(self, data_interval, image_interval):
        self._image_interval = image_interval
        # Immediate initial fetch
        try:
            self.refresh_data()
        except Exception as e:
            self.errors['_run_data'] = '{}: {}'.format(type(e).__name__, e)
        try:
            self.refresh_images()
        except Exception as e:
            self.errors['_run_images'] = '{}: {}'.format(type(e).__name__, e)
        # 1 s tick: image retries need second-resolution scheduling, the JSON
        # cadence does not, so the data check stays on a 5-tick (5 s) grid.
        tick = 0
        while self._running:
            time.sleep(1)
            if not self._running:
                return
            tick = (tick + 1) % 5
            now = time.time()
            if tick == 0 and now - self.last_data_refresh >= data_interval:
                try:
                    self.refresh_data()
                except Exception as e:
                    self.errors['_run_data'] = '{}: {}'.format(type(e).__name__, e)
                # refresh_data can block for up to 4 x JSON_TIMEOUT; re-read
                # the clock so image due-times aren't judged against a stale
                # `now`.
                now = time.time()
            due = self._due_image_keys(now)
            if due:
                try:
                    self.refresh_images(due)
                except Exception as e:
                    self.errors['_run_images'] = '{}: {}'.format(type(e).__name__, e)

    def stop(self):
        """Signal the background thread to exit."""
        self._running = False

    def lock(self):
        """Return the internal threading.Lock for use as a context manager."""
        return self._lock
