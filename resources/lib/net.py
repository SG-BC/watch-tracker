"""One HTTP helper for every service. Never logs URLs or headers (they carry keys and tokens)."""
from contextlib import contextmanager
import threading
import time

import requests

TIMEOUT = 10


class Cancelled(Exception):
    pass


_sync = threading.local()


class _SyncContext:
    def __init__(self, ui):
        self.ui = ui
        self.pct = 0
        self.base = 0
        self.span = 0
        self.done = 0
        self.total = 1
        self.prefix = ''
        self.batch_info = ''

    def cancelled(self):
        return bool(self.ui and self.ui.cancelled())

    def update(self, pct, text):
        self.pct = max(0, min(100, int(pct)))
        if self.ui:
            self.ui.update(self.pct, text)

    def note(self, text):
        if self.ui:
            self.ui.update(self.pct, text)

    def set_push(self, base, span, total, prefix):
        self.base, self.span, self.done = int(base), int(span), 0
        self.total = max(1, int(total))
        self.prefix, self.batch_info = prefix, ''

    def set_batch(self, index, count):
        self.batch_info = ' (batch {}/{})'.format(index, count) if count > 1 else ''
        self._emit()

    def step(self, count=1):
        self.done = min(self.total, self.done + int(count))
        self._emit()

    def advance_to(self, count):
        target = min(self.total, int(count))
        if target > self.done:
            self.done = target
            self._emit()

    def _emit(self):
        pct = self.base + int(self.span * self.done / self.total)
        text = '{}: {:,} / {:,}{}'.format(self.prefix, self.done, self.total, self.batch_info)
        self.update(pct, text)


def sync_ctx():
    return getattr(_sync, 'ctx', None)


def sync_active():
    return sync_ctx() is not None


@contextmanager
def sync_scope(ui):
    """Attach a sync UI to this thread so sleeps, readers and per-item writers report progress and cancel fast."""
    prev = sync_ctx()
    if prev is not None and (ui is None or prev.ui is ui):
        yield prev
        return
    ctx = _SyncContext(ui)
    _sync.ctx = ctx
    try:
        yield ctx
    finally:
        _sync.ctx = prev


def check_cancel():
    """Raise Cancelled immediately when the active sync dialog was cancelled."""
    ctx = sync_ctx()
    if ctx and ctx.cancelled():
        raise Cancelled()


def sleep(seconds, on_tick=None):
    """Sleep `seconds`. During a sync, sleep in short slices so Cancel responds quickly; `on_tick(sec_left)` runs once per second."""
    left = float(seconds)
    if left <= 0:
        return
    ctx = sync_ctx()
    if not ctx:
        time.sleep(left)
        return
    last_sec = None
    while left > 0:
        if ctx.cancelled():
            raise Cancelled()
        if on_tick is not None:
            sec = int(left + 0.999)
            if sec != last_sec:
                last_sec = sec
                on_tick(sec)
        step = min(0.2, left)
        time.sleep(step)
        left -= step


def sync_note(text):
    ctx = sync_ctx()
    if ctx:
        ctx.note(text)


def sync_step(count=1):
    ctx = sync_ctx()
    if ctx:
        ctx.step(count)


class Result:
    def __init__(self, status=None, body=None, network_error=False, auth_error=False,
                 retry_after=None, daily_limit=False):
        self.status = status
        self.raw = body                                   # the parsed answer as it came (may be a list)
        self.body = body if isinstance(body, dict) else {}
        self.network_error = network_error
        self.auth_error = auth_error
        self.retry_after = retry_after
        self.daily_limit = daily_limit
        self.note = ''
        self.headers = {}                                 # lower-case names; only filled by request()

    @property
    def ok(self):
        return self.status is not None and self.status < 400

    @property
    def unmatched(self):
        return self.status == 404

    @property
    def transient(self):
        """Worth retrying later: network trouble, 5xx, or a short 429 (not the daily limit)."""
        if self.network_error or (self.status is not None and self.status >= 500):
            return True
        return self.status == 429 and not self.daily_limit and (self.retry_after or 1) <= 10


def request(method, url, params=None, json_data=None, data=None, headers=None, timeout=TIMEOUT, allow_redirects=True):
    try:
        r = requests.request(method, url, params=params, json=json_data, data=data,
                             headers=headers, timeout=timeout, allow_redirects=allow_redirects)
    except requests.exceptions.RequestException:
        return Result(network_error=True)
    try:
        body = r.json()
    except ValueError:
        body = {}
    res = Result(status=r.status_code, body=body)
    res.headers = {str(k).lower(): v for k, v in (r.headers or {}).items()}
    if r.status_code in (401, 403):
        res.auth_error = True
    elif r.status_code == 429:
        try:
            res.retry_after = int(r.headers.get('Retry-After', 5))
        except ValueError:
            res.retry_after = 5
        res.daily_limit = 'daily' in str(res.body.get('error', '')).lower()
    return res


def summarize(res):
    """Short, useful, secret-free description of a response for the debug log."""
    if res.network_error:
        return 'network error'
    b = res.body
    bits = [str(res.status)]
    for key in ('action', 'result', 'error', 'message'):
        if b.get(key):
            bits.append('{}={}'.format(key, str(b[key])[:80]))
    if b.get('progress') is not None:
        bits.append('progress={}'.format(b['progress']))
    for key in ('movie', 'show', 'anime', 'media'):
        item = b.get(key)
        if isinstance(item, dict):
            part = '{}="{}"'.format(key, item.get('title'))
            if item.get('year') is not None:
                part += ' ({})'.format(item.get('year'))
            if item.get('ids') is not None:
                part += ' ids={}'.format(item.get('ids'))
            elif item.get('id') is not None:
                part += ' id={}'.format(item.get('id'))
            bits.append(part)
    for key in ('added', 'updated', 'not_found'):
        if isinstance(b.get(key), dict):
            bits.append('{}={}'.format(key, {k: (len(v) if isinstance(v, list) else v) for k, v in b[key].items()
                                              if k != 'statuses'}))
    if res.note:
        bits.append(res.note)
    return ' '.join(bits)
