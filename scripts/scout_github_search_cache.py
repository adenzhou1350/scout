"""Small opt-in cache and nonblocking admission for public related-work reads.

Never cache a failed request as an empty search, retry a request internally,
or expose credentials/query text in public wait telemetry.
"""

from collections import OrderedDict
from copy import deepcopy
from email.utils import parsedate_to_datetime
import json
import math
import threading
import time
import urllib.error


class SearchDeferred(Exception):
    def __init__(self, retry_at, reason, status=None):
        super().__init__(reason)
        self.retry_at = retry_at
        self.reason = reason
        self.status = status

    def public_wait(self):
        return {'until': self.retry_at, 'reason': self.reason, 'status': self.status}


def _rate_wait(error, now):
    if error.code not in (403, 429):
        return None
    headers = {k.lower(): v for k,v in (error.headers or {}).items()}
    retry = headers.get('retry-after')
    seconds = None
    if isinstance(retry, str):
        try:
            if retry.isdecimal():
                seconds = int(retry)
            else:
                date = parsedate_to_datetime(retry)
                seconds = date.timestamp()-now if date.tzinfo is not None else None
            if seconds is not None and not math.isfinite(seconds):
                seconds = None
        except (ValueError, TypeError, OverflowError):
            pass
    exhausted = headers.get('x-ratelimit-remaining') == '0'
    reset = None
    try:
        reset = float(headers.get('x-ratelimit-reset', ''))-now
        if not math.isfinite(reset):
            reset = None
    except (ValueError, TypeError, OverflowError):
        pass
    # Do not consume an unclassified error's body. A headerless403 remains an
    # HTTP error (and the producer's ordinary60s backoff), not a quota verdict.
    recognized = error.code == 429 or exhausted or seconds is not None
    if not recognized:
        return None
    waits = [max(0, seconds)] if seconds is not None else []
    if exhausted and reset is not None:
        waits.append(max(0, reset))
    return max(waits, default=60)


class SearchCache:
    def __init__(self, *, ttl=300, interval=3.1, limit=64,
                 clock=time.monotonic, wall=time.time):
        self.ttl, self.interval, self.limit = ttl, interval, limit
        self.clock, self.wall = clock, wall
        self.lock = threading.Lock()
        self.entries = OrderedDict()
        self.inflight = set()
        self.next_allowed = 0
        self.cooldown = 0
        self.counts = {'cache_hits': 0, 'requests': 0, 'deferrals': 0}

    def _defer(self, seconds, reason, status=None):
        self.counts['deferrals'] += 1
        return SearchDeferred(self.wall()+max(0, seconds), reason, status)

    def get(self, key, fetch):
        with self.lock:
            now = self.clock()
            cached = self.entries.get(key)
            if cached and 0 <= now-cached[0] < self.ttl:
                self.entries.move_to_end(key)
                self.counts['cache_hits'] += 1
                return deepcopy(cached[1])
            self.entries.pop(key, None)
            if key in self.inflight:
                raise self._defer(1, 'search_inflight')
            if now < self.cooldown:
                raise self._defer(self.cooldown-now, 'search_rate_limit')
            if now < self.next_allowed:
                raise self._defer(self.next_allowed-now, 'search_pacing')
            self.inflight.add(key)
            self.next_allowed = now+self.interval
            self.counts['requests'] += 1
        try:
            value = fetch()
            if (not isinstance(value, list) or len(value) > 5
                    or len(json.dumps(value, ensure_ascii=False).encode()) > 65536):
                raise ValueError('related-work cache needs normalized evidence')
            with self.lock:
                self.entries[key] = (self.clock(), deepcopy(value))
                self.entries.move_to_end(key)
                while len(self.entries) > self.limit:
                    self.entries.popitem(last=False)
            return value
        except urllib.error.HTTPError as error:
            seconds = _rate_wait(error, self.wall())
            if seconds is None:
                raise
            with self.lock:
                self.cooldown = max(self.cooldown, self.clock()+seconds, self.next_allowed)
                deferred = self._defer(self.cooldown-self.clock(), 'search_rate_limit', error.code)
            raise deferred from error
        finally:
            with self.lock:
                self.inflight.discard(key)

    def observation(self):
        with self.lock:
            return {**self.counts, 'cache_entries': len(self.entries),
                    'cooldown_seconds': max(0, self.cooldown-self.clock())}
