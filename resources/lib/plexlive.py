"""Live post-watch updates across chosen Plex servers.

Plex servers do not share watch state or ratings with each other unless Plex's own sync covers them,
while copies across libraries on the same server share watch state and ratings. So finished movies/episodes
are matched once per chosen server (trying server-wide /library/all first, filtered to chosen libraries,
falling back to per-section queries when unavailable) and marked watched and rated there."""
import concurrent.futures
import threading
import time

from . import cfg, log, net, plexapi, plexmap, syncmap

CLOCK_SKEW_SECONDS = 600        # allow remote server clocks to lag playback start by up to 10 minutes
FALLBACK_RECENT_SECONDS = 1800  # used only when start_ts is missing
SETTLE_SECONDS = 2.5            # brief pause after Plex/PM4K playback so the source server records its play
CACHE_TTL = 300
CACHE_MAX = 20
MAX_WORKERS = 6

_cache_lock = threading.Lock()
_cache = {}
_inflight = {}
_no_global = set()


def clear_cache():
    with _cache_lock:
        _cache.clear()
        _no_global.clear()


def watched_mark():
    return max(70, min(100, cfg.get_int('plex_min_progress', 80)))


def ready():
    return plexapi.ready() is None


def _base(entry):
    kind = 'movie' if entry.get('kind') == 'movie' else 'show'
    return syncmap.media({'title': entry.get('title'), 'year': entry.get('year'), 'ids': entry.get('ids') or {}}, kind)


def accepts(ref):
    if ref.get('kind') not in ('movie', 'show', 'episode'):
        return False
    if ref['kind'] == 'episode' and (ref.get('season') is None or ref.get('episode') is None):
        return False
    base = _base(ref)
    return bool(base and (base.get('title') or (base.get('year') and base.get('ids'))))


def _global_rows(server, params, allowed_keys):
    """Query server-wide /library/all and keep items belonging to allowed_keys.
    Returns None when the server refuses or lacks /library/all so the caller can fall back to sections."""
    start, size, out = 0, plexapi.PAGE, []
    while True:
        net.check_cancel()
        res = server.call('GET', '/library/all', params, start, size)
        if not res.ok:
            if res.network_error:
                raise plexapi.ServerDown('{}: no answer'.format(server.name))
            if start == 0:
                if server.id:
                    _no_global.add(server.id)
                log.debug('plex {}: /library/all unavailable ({}), using chosen libraries'.format(
                    server.name, 'HTTP {}'.format(res.status)))
                return None
            raise plexapi.ServerDown('{}: HTTP {}'.format(server.name, res.status))
        mc = res.body.get('MediaContainer') or {}
        rows = mc.get('Metadata') or mc.get('Directory') or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            sec = row.get('librarySectionID')
            if sec is None or str(sec) in allowed_keys:
                out.append(row)
        start += len(rows)
        total = plexapi._int(res.headers.get('x-plex-container-total-size'))
        if total is None:
            total = plexapi._int(mc.get('totalSize'))
        if not rows or (total is not None and start >= total) or (total is None and len(rows) < size):
            return out


def _match_rows(server, kind, rows, query_item, target_ep=None):
    if not rows:
        return None
    if kind == 'movie':
        lib = plexmap.Library(server.name)
        lib.add_movies(rows)
        record = lib.index().movie(query_item)
        return (record, {}) if record is not None else None
    remaining, seen = list(rows), set()
    while remaining:
        lib = plexmap.Library(server.name)
        lib.add_shows(remaining)
        record = lib.index().show(query_item)
        if record is None:
            return None
        rk = record['tvshowid']
        if rk in seen:
            return None
        seen.add(rk)
        ep_lib = plexmap.Library(server.name)
        ep_lib.add_episodes(server.pages('/library/metadata/{}/allLeaves'.format(rk), {'includeGuids': 1}))
        episodes = {(e['season'], e['episode']): e for e in ep_lib.episodes}
        if target_ep is None or target_ep in episodes:
            return (record, episodes)
        remaining = [r for r in remaining if str(r.get('ratingKey')) != rk]
    return None


def find_all(server, libraries, entry):
    """Find the first matching movie or show copy across chosen libraries of the matching type on `server`.
    Tries server-wide /library/all first when multiple libraries match (filtered to chosen section IDs), falling
    back to per-section queries if /library/all is unavailable. -> [(record, episodes_dict)]."""
    base = _base(entry)
    if base is None:
        return []
    kind = 'movie' if entry.get('kind') == 'movie' else 'show'
    type_num = 1 if kind == 'movie' else 2
    matching = [c for c in libraries if c.get('type') == kind]
    if not matching:
        return []
    target_ep = (
        (entry['season'], entry['episode'])
        if entry.get('kind') == 'episode' and entry.get('season') is not None and entry.get('episode') is not None
        else None
    )
    if len(matching) > 1 and server.id not in _no_global:
        allowed = {str(c['key']) for c in matching}
        global_ok = True
        if base.get('title'):
            rows = _global_rows(server, {'type': type_num, 'includeGuids': 1, 'title': base['title']}, allowed)
            if rows is None:
                global_ok = False
            else:
                hit = _match_rows(server, kind, rows, base, target_ep)
                if hit is not None:
                    return [hit]
        if global_ok and base.get('year') and base.get('ids'):
            rows = _global_rows(server, {'type': type_num, 'includeGuids': 1, 'year': base['year']}, allowed)
            if rows is None:
                global_ok = False
            else:
                hit = _match_rows(server, kind, rows, {'ids': base['ids']}, target_ep)
                if hit is not None:
                    return [hit]
        if global_ok:
            return []
    for chosen in matching:
        path = '/library/sections/{}/all'.format(chosen['key'])
        if base.get('title'):
            rows = list(server.pages(path, {'type': type_num, 'includeGuids': 1, 'title': base['title']}))
            hit = _match_rows(server, kind, rows, base, target_ep)
            if hit is not None:
                return [hit]
        if base.get('year') and base.get('ids'):
            rows = list(server.pages(path, {'type': type_num, 'includeGuids': 1, 'year': base['year']}))
            hit = _match_rows(server, kind, rows, {'ids': base['ids']}, target_ep)
            if hit is not None:
                return [hit]
    return []


def _watched_this_session(row, start_ts=None, stop_ts=None):
    if (row.get('playcount') or 0) <= 0:
        return False
    last = row.get('lastviewed')
    if not last:
        return False
    cutoff = (start_ts - CLOCK_SKEW_SECONDS) if start_ts else ((stop_ts or time.time()) - FALLBACK_RECENT_SECONDS)
    return last >= cutoff


def _chosen_sig():
    return tuple(
        (s.get('id'), tuple((lib.get('key'), lib.get('type')) for lib in s.get('libraries') or []))
        for s in plexapi.chosen()['servers']
    )


def _cache_key(ref):
    ids = tuple(sorted((k, v) for k, v in (ref.get('ids') or {}).items() if k in ('tmdb', 'imdb', 'tvdb') and v))
    return (ref['kind'], ref.get('season'), ref.get('episode'), ids,
            (ref.get('title') or '').strip().lower(), ref.get('year'), _chosen_sig())


def _extract_items(ref, matches):
    items = []
    kind = ref['kind']
    for record, episodes in matches:
        if kind == 'movie':
            items.append((record['movieid'], record))
        elif kind == 'show':
            items.append((record['tvshowid'], record))
        else:
            row = episodes.get((ref['season'], ref['episode']))
            if row is not None:
                items.append((row['episodeid'], row))
    return items


def run_servers(items, fn):
    """Run fn(item) across up to MAX_WORKERS threads, returning results in the input order."""
    if len(items) <= 1:
        return [fn(item) for item in items]
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(items))) as pool:
        return list(pool.map(fn, items))


def _resolve_targets(ref):
    ckey = _cache_key(ref)
    while True:
        with _cache_lock:
            hit = _cache.get(ckey)
            if hit is not None:
                ts, entries = hit
                if time.time() - ts < CACHE_TTL:
                    return entries, [], ckey
                _cache.pop(ckey, None)
            ev = _inflight.get(ckey)
            if ev is None:
                ev = threading.Event()
                _inflight[ckey] = ev
                break
        ev.wait()
    try:
        targets, skipped = plexapi.connect_chosen()
        entries, failed = [], ['Plex ({})'.format(name) for name, _ in skipped]

        def _lookup_one(pair):
            server, libraries = pair
            label = 'Plex ({})'.format(server.name)
            try:
                matches = find_all(server, libraries, ref)
            except plexapi.ServerDown as e:
                log.debug('plex lookup: {}'.format(e))
                return ('failed', label)
            items = _extract_items(ref, matches)
            return ('ok', (server, label, items)) if items else ('empty', None)

        for status, payload in run_servers(targets, _lookup_one):
            if status == 'ok':
                entries.append(payload)
            elif status == 'failed':
                failed.append(payload)
        if not failed:
            with _cache_lock:
                _cache[ckey] = (time.time(), entries)
                if len(_cache) > CACHE_MAX:
                    oldest = min(_cache, key=lambda k: _cache[k][0])
                    _cache.pop(oldest, None)
        return entries, failed, ckey
    finally:
        with _cache_lock:
            _inflight.pop(ckey, None)
        ev.set()


def _evict(ckey):
    with _cache_lock:
        _cache.pop(ckey, None)


def mark_watched(ref, start_ts=None, stop_ts=None):
    """Mark every matching copy on chosen Plex servers/libraries watched unless already marked in this session.
    -> (labels done, labels failed)."""
    if not ready() or not accepts(ref):
        return [], []
    entries, failed, ckey = _resolve_targets(ref)
    work = []
    for server, label, items in entries:
        keys = []
        for key, row in items:
            if _watched_this_session(row, start_ts, stop_ts):
                log.debug('plex {}: {} already marked watched in this session -> skipped'.format(server.name, key))
                continue
            keys.append(key)
        if keys:
            work.append((server, label, keys))

    def _watch_one(item):
        server, label, keys = item
        try:
            results = [server.scrobble(k) for k in keys]
        except plexapi.ServerDown as e:
            log.debug('plex watch: {}'.format(e))
            _evict(ckey)
            return ('failed', label)
        return ('done' if all(r.ok for r in results) else 'failed', label)

    done = []
    for status, label in run_servers(work, _watch_one):
        (done if status == 'done' else failed).append(label)
    return done, failed


def rate(ref, value, when=None):
    """Rate every matching copy across all chosen Plex servers/libraries. -> (labels done, labels failed)."""
    if not ready() or not accepts(ref):
        return [], []
    entries, failed, ckey = _resolve_targets(ref)
    work = [(server, label, [key for key, _ in items]) for server, label, items in entries if items]

    def _rate_one(item):
        server, label, keys = item
        try:
            results = [server.rate(k, value, when) for k in keys]
        except plexapi.ServerDown as e:
            log.debug('plex rate: {}'.format(e))
            _evict(ckey)
            return ('failed', label)
        return ('done' if all(r.ok for r in results) else 'failed', label)

    done = []
    for status, label in run_servers(work, _rate_one):
        (done if status == 'done' else failed).append(label)
    return done, failed
