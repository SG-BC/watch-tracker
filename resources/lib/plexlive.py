"""Live post-watch updates across all chosen Plex servers and libraries.

Plex servers do not share watch state or ratings with each other unless Plex's own sync covers them,
so finished movies/episodes are marked watched and rated across every chosen matching library
(movies in movie libraries, episodes/shows in TV show libraries)."""
import threading
import time

from . import cfg, log, plexapi, plexmap, syncmap

CLOCK_SKEW_SECONDS = 600        # allow remote server clocks to lag playback start by up to 10 minutes
FALLBACK_RECENT_SECONDS = 1800  # used only when start_ts is missing
SETTLE_SECONDS = 2.5            # brief pause after Plex/PM4K playback so the source server records its play
CACHE_TTL = 300
CACHE_MAX = 20

_cache_lock = threading.Lock()
_cache = {}
_inflight = {}


def clear_cache():
    with _cache_lock:
        _cache.clear()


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


def find_all(server, libraries, entry):
    """Find every matching movie or show copy across all chosen libraries of the matching type on `server`.
    -> [(record, episodes_dict)], where episodes_dict is {(season, episode): row} for shows/episodes."""
    base = _base(entry)
    if base is None:
        return []
    kind = 'movie' if entry.get('kind') == 'movie' else 'show'
    type_num = 1 if kind == 'movie' else 2
    out, seen = [], set()
    for chosen in libraries:
        if chosen.get('type') != kind:
            continue
        path = '/library/sections/{}/all'.format(chosen['key'])
        record = None
        if base.get('title'):
            lib = plexmap.Library(server.name)
            rows = server.pages(path, {'type': type_num, 'includeGuids': 1, 'title': base['title']})
            (lib.add_movies if kind == 'movie' else lib.add_shows)(rows)
            idx = lib.index()
            record = idx.movie(base) if kind == 'movie' else idx.show(base)
        if record is None and base.get('year') and base.get('ids'):
            lib = plexmap.Library(server.name)
            rows = server.pages(path, {'type': type_num, 'includeGuids': 1, 'year': base['year']})
            (lib.add_movies if kind == 'movie' else lib.add_shows)(rows)
            idx = lib.index()
            id_only = {'ids': base['ids']}
            record = idx.movie(id_only) if kind == 'movie' else idx.show(id_only)
        if record is None:
            continue
        rk = record['movieid'] if kind == 'movie' else record['tvshowid']
        if rk in seen:
            continue
        seen.add(rk)
        if kind == 'movie':
            out.append((record, {}))
        else:
            ep_lib = plexmap.Library(server.name)
            ep_lib.add_episodes(server.pages('/library/metadata/{}/allLeaves'.format(rk), {'includeGuids': 1}))
            episodes = {(e['season'], e['episode']): e for e in ep_lib.episodes}
            out.append((record, episodes))
    return out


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
        for server, libraries in targets:
            label = 'Plex ({})'.format(server.name)
            try:
                matches = find_all(server, libraries, ref)
            except plexapi.ServerDown as e:
                log.debug('plex lookup: {}'.format(e))
                failed.append(label)
                continue
            items = _extract_items(ref, matches)
            if items:
                entries.append((server, label, items))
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
    done = []
    for server, label, items in entries:
        keys = []
        for key, row in items:
            if _watched_this_session(row, start_ts, stop_ts):
                log.debug('plex {}: {} already marked watched in this session -> skipped'.format(server.name, key))
                continue
            keys.append(key)
        if not keys:
            continue
        try:
            results = [server.scrobble(k) for k in keys]
        except plexapi.ServerDown as e:
            log.debug('plex watch: {}'.format(e))
            _evict(ckey)
            failed.append(label)
            continue
        (done if all(r.ok for r in results) else failed).append(label)
    return done, failed


def rate(ref, value, when=None):
    """Rate every matching copy across all chosen Plex servers/libraries. -> (labels done, labels failed)."""
    if not ready() or not accepts(ref):
        return [], []
    entries, failed, ckey = _resolve_targets(ref)
    done = []
    for server, label, items in entries:
        keys = [key for key, _ in items]
        if not keys:
            continue
        try:
            results = [server.rate(k, value, when) for k in keys]
        except plexapi.ServerDown as e:
            log.debug('plex rate: {}'.format(e))
            _evict(ckey)
            failed.append(label)
            continue
        (done if all(r.ok for r in results) else failed).append(label)
    return done, failed
