"""Sync between Plex (the chosen servers and libraries) and MDBList, Simkl or WeTrakr. Add-only, both directions.

Services -> Plex: the source is read exactly as for Kodi (sync.run for MDBList, the Simkl / WeTrakr readers in
kodisync), then each chosen server is read and gets what it lacks: watched (Plex dates it "now": it keeps no chosen
watch date) and ratings where it has none (with their own date, `ratedAt`).
Plex -> services: every chosen library is read (items + the play history with real dates); the same item on several
servers counts once (see plexmap); then sent like any other pair.
A server that does not answer is skipped with a note, and the run is not marked as done, so the next run tries again."""
import concurrent.futures
import json
import os
import queue
import threading
from collections import Counter

from . import cfg, kodimap, kodisync, log, net, plexapi, plexmap, providers, sync, syncmap

LABELS = {'kodi': 'Kodi', 'mdblist': 'MDBList', 'simkl': 'Simkl', 'wetrakr': 'WeTrakr', 'anilist': 'AniList', 'tmdb': 'TMDB'}
MAX_WORKERS = 6
SMALL_LOOKUP_MAX = 25
METADATA_BATCH = 50
EXCLUDE_BASE = 'Media,Role,Director,Writer,Producer,Similar,Chapter,Marker'
EXCLUDE_NO_TAGS = EXCLUDE_BASE + ',Genre,Country'


class _ScaleUi:
    def __init__(self, ui, base, span):
        self._ui, self._base, self._span = ui, base, span

    def update(self, pct, text):
        if self._ui is not None:
            scaled = self._base + int(self._span * max(0, min(100, int(pct))) / 100.0)
            self._ui.update(max(0, min(100, scaled)), text)

    def cancelled(self):
        return bool(self._ui is not None and self._ui.cancelled())


class _WorkerUi:
    def __init__(self, idx, events, cancel_ev):
        self._idx, self._events, self._cancel_ev = idx, events, cancel_ev

    def update(self, pct, text):
        self._events.put((self._idx, max(0, min(100, int(pct))), text))

    def cancelled(self):
        return self._cancel_ev.is_set()


def _run_servers(targets, worker_fn, ui, base, span):
    """Run worker_fn(server, libraries, worker_ui) across up to MAX_WORKERS threads, forwarding progress
    on the calling thread and returning results in input order."""
    if not targets:
        return []
    if len(targets) == 1:
        server, libraries = targets[0]
        wui = _ScaleUi(ui, base, span)
        with net.sync_scope(wui):
            return [worker_fn(server, libraries, wui)]
    progress = [0] * len(targets)
    events = queue.Queue()
    cancel_ev = threading.Event()

    def run_one(idx, server, libraries):
        wui = _WorkerUi(idx, events, cancel_ev)
        try:
            with net.sync_scope(wui):
                return worker_fn(server, libraries, wui)
        finally:
            events.put((idx, 100, None))

    def drain(wait=False):
        while True:
            try:
                idx, spct, text = events.get(timeout=0.05) if wait else events.get_nowait()
            except queue.Empty:
                return
            wait = False
            if spct > progress[idx]:
                progress[idx] = spct
            if ui is not None and text:
                overall = base + int(span * sum(progress) / float(100 * len(targets)))
                ui.update(max(0, min(100, overall)), text)

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(targets))) as pool:
        futures = [pool.submit(run_one, idx, server, libraries) for idx, (server, libraries) in enumerate(targets)]
        while any(not f.done() for f in futures):
            if ui is not None and ui.cancelled():
                cancel_ev.set()
            drain(wait=True)
        drain(wait=False)
        if cancel_ev.is_set():
            raise net.Cancelled()
        return [f.result() for f in futures]


def _file():
    return os.path.join(cfg.profile_dir(), 'plex_sync.json')


def load_state():
    try:
        with open(_file(), 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        with open(_file(), 'w', encoding='utf-8') as f:
            json.dump(state, f)
    except OSError as e:
        log.warning('could not save plex_sync.json: {}'.format(e))


def reset_state():
    try:
        os.remove(_file())
    except OSError:
        pass


def _ready():
    reason = plexapi.ready()
    if reason:
        raise sync.SyncError(reason)


def _query_sections(server, libraries, kind, params, label, suffix='', base=None, span=0):
    """Query chosen libraries of `kind`: uses server-wide /library/all when multiple match, else per-section."""
    matching = [c for c in libraries if c.get('type') == kind]
    if not matching:
        return []
    if len(matching) > 1:
        rows = server.global_pages(params, {str(c['key']) for c in matching}, label=label, base=base, span=span)
        if rows is not None:
            return rows
    ctx = net.sync_ctx()
    per = (span / float(max(1, len(matching)))) if (base is not None and span > 0) else 0
    out = []
    for i, chosen in enumerate(matching):
        net.check_cancel()
        sec_key = str(chosen['key'])
        sec_name = (chosen.get('title') or label) + suffix
        s_base = int(base + per * i) if base is not None else None
        s_span = max(1, int(per)) if (base is not None and span > 0) else 0
        if ctx is not None:
            text = 'Reading Plex ({} / {})...'.format(server.name, sec_name)
            if s_base is not None:
                ctx.update(s_base, text)
            else:
                ctx.note(text)
        for row in server.pages('/library/sections/{}/all'.format(sec_key), params, label=sec_name, base=s_base, span=s_span):
            if isinstance(row, dict):
                row.setdefault('librarySectionID', sec_key)
                out.append(row)
    return out


def read_library(server, libraries, history_since=None, history=False, ratings_only=False, anime_only=False, base=None, span=0):
    """Read watched/rated items (and play history when requested) from chosen libraries of one server.
    Returns plexmap.Library. Raises plexapi.ServerDown."""
    lib = plexmap.Library(server.name)
    movie_libs = [c for c in libraries if c.get('type') == 'movie']
    show_libs = [c for c in libraries if c.get('type') == 'show']
    exclude = EXCLUDE_BASE if anime_only else EXCLUDE_NO_TAGS
    since_epoch = plexmap.to_epoch(history_since) if history_since else None

    stages = []
    if movie_libs:
        if not ratings_only:
            stages.append(('movies_watched', None))
        stages.append(('movies_rated', None))
    if show_libs:
        if not ratings_only:
            stages.append(('episodes_watched', None))
        stages.append(('shows_rated', None))
    total_stages = len(stages) + (1 if (history and not ratings_only) else 0)
    per = (span / float(max(1, total_stages))) if (base is not None and span > 0) else 0

    watched_movie_rows, watched_ep_rows = [], []
    for i, (stage, _) in enumerate(stages):
        net.check_cancel()
        s_base = int(base + per * i) if base is not None else None
        s_span = max(1, int(per)) if (base is not None and span > 0) else 0
        if stage == 'movies_watched':
            params = {'type': 1, 'includeGuids': 1, 'unwatched': 0, 'excludeElements': exclude}
            if since_epoch:
                params['lastViewedAt>>'] = since_epoch - 1
            watched_movie_rows = _query_sections(server, movie_libs, 'movie', params, 'Movies', base=s_base, span=s_span)
            lib.add_movies(watched_movie_rows)
        elif stage == 'movies_rated':
            params = {'type': 1, 'includeGuids': 1, 'userRating>': 1, 'excludeElements': exclude}
            lib.add_movies(_query_sections(server, movie_libs, 'movie', params, 'Movies', suffix=' - ratings',
                                           base=s_base, span=s_span))
        elif stage == 'episodes_watched':
            params = {'type': 4, 'unwatched': 0, 'excludeElements': exclude}
            if since_epoch:
                params['lastViewedAt>>'] = since_epoch - 1
            watched_ep_rows = _query_sections(server, show_libs, 'show', params, 'TV - episodes', suffix=' - episodes',
                                              base=s_base, span=s_span)
            lib.add_episodes(watched_ep_rows)
        elif stage == 'shows_rated':
            params = {'type': 2, 'includeGuids': 1, 'userRating>': 1, 'excludeElements': exclude}
            lib.add_shows(_query_sections(server, show_libs, 'show', params, 'TV', suffix=' - ratings',
                                          base=s_base, span=s_span))

    if show_libs and not ratings_only and lib.episodes:
        missing = [rk for rk in dict.fromkeys(e['tvshowid'] for e in lib.episodes if e.get('tvshowid'))
                   if rk not in lib._show_keys]
        if missing:
            params = {'includeGuids': 1, 'excludeElements': exclude}
            fetched = server.metadata(missing, params, batch=METADATA_BATCH)
            if fetched is not None:
                lib.add_shows(fetched)
            else:
                lib.add_shows(_query_sections(server, show_libs, 'show',
                                              {'type': 2, 'includeGuids': 1, 'excludeElements': exclude}, 'TV'))

    if history and not ratings_only:
        if any(r.get('librarySectionID') is None for r in watched_movie_rows if isinstance(r, dict)):
            watched_movie_secs = {str(c['key']) for c in movie_libs}
        else:
            watched_movie_secs = {str(r['librarySectionID']) for r in watched_movie_rows
                                  if isinstance(r, dict) and r.get('librarySectionID') is not None}
        if any(r.get('librarySectionID') is None for r in watched_ep_rows if isinstance(r, dict)):
            watched_show_secs = {str(c['key']) for c in show_libs}
        else:
            watched_show_secs = {str(r['librarySectionID']) for r in watched_ep_rows
                                 if isinstance(r, dict) and r.get('librarySectionID') is not None}
        hist_libs = [c for c in libraries
                     if (c.get('type') == 'movie' and str(c['key']) in watched_movie_secs)
                     or (c.get('type') == 'show' and str(c['key']) in watched_show_secs)]
        if hist_libs:
            h_base = int(base + per * len(stages)) if base is not None else None
            h_span = max(1, int(per)) if (base is not None and span > 0) else 0
            h_per = (h_span / float(max(1, len(hist_libs)))) if (h_base is not None and h_span > 0) else 0
            ctx = net.sync_ctx()
            for i, chosen in enumerate(hist_libs):
                net.check_cancel()
                key = chosen['key']
                name = (chosen.get('title') or ('Movies' if chosen.get('type') == 'movie' else 'TV')) + ' - history'
                params = {'librarySectionID': key, 'sort': 'viewedAt:desc'}
                if server.owned:
                    params['accountID'] = 1                    # the owner's own plays (an admin sees every user's)
                if since_epoch:
                    params['viewedAt>'] = since_epoch
                s_base = int(h_base + h_per * i) if h_base is not None else None
                s_span = max(1, int(h_per)) if (h_base is not None and h_span > 0) else 0
                if ctx is not None:
                    text = 'Reading Plex ({} / {})...'.format(server.name, name)
                    if s_base is not None:
                        ctx.update(s_base, text)
                    else:
                        ctx.note(text)
                lib.add_history(server.pages('/status/sessions/history/all', params, label=name, base=s_base, span=s_span))
    return lib


def _analyze_rows(rows):
    movie_items, movie_tok = [], set()
    show_groups, show_tok = [], {}
    for kind, status, row in rows:
        if not isinstance(row, dict):
            continue
        if kind == 'movie':
            item = syncmap.media(row.get('movie'), 'movie')
            if item is None:
                continue
            toks = kodimap._tokens(item)
            if not any(t in movie_tok for t in toks):
                movie_items.append(item)
            movie_tok.update(toks)
            continue
        item = syncmap.media(row.get('show') or row.get('anime'), 'show')
        if item is None:
            continue
        toks = kodimap._tokens(item)
        group = next((show_tok[t] for t in toks if t in show_tok), None)
        if group is None:
            group = {'item': item, 'completed': False, 'partial': False, 'ep_ratings': False}
            show_groups.append(group)
        for t in toks:
            show_tok.setdefault(t, group)
        if status == 'rated_episodes':
            group['ep_ratings'] = True
        elif status == 'completed':
            group['completed'] = True
        elif status != 'rated':
            group['partial'] = True
    show_items = [g['item'] for g in show_groups]
    can_target_movies = (bool(movie_items) and len(movie_items) <= SMALL_LOOKUP_MAX
                         and all(it.get('title') or (it.get('year') and it.get('ids')) for it in movie_items))
    can_target_shows = (bool(show_items) and len(show_items) <= SMALL_LOOKUP_MAX
                        and all(it.get('title') or (it.get('year') and it.get('ids')) for it in show_items))
    any_ep_work = any(g['completed'] or g['partial'] or g['ep_ratings'] for g in show_groups)
    return {'movies': movie_items, 'shows': show_items, 'show_groups': show_groups,
            'can_target_movies': can_target_movies, 'can_target_shows': can_target_shows,
            'any_ep_work': any_ep_work}


def _match_lookup_rows(server, kind, rows, query_item, take_all=False):
    if not rows:
        return []
    raw_by_key = {str(r['ratingKey']): r for r in rows if isinstance(r, dict) and r.get('ratingKey')}
    lib = plexmap.Library(server.name)
    if kind == 'movie':
        lib.add_movies(rows)
        record = lib.index().movie(query_item)
        return [raw_by_key[record['movieid']]] if record is not None and record['movieid'] in raw_by_key else []
    lib.add_shows(rows)
    idx = lib.index()
    record = idx.show(query_item)
    if record is None:
        return []
    if take_all:
        return [raw_by_key[c['tvshowid']] for c in idx.show_copies(record['tvshowid']) if c['tvshowid'] in raw_by_key]
    return [raw_by_key[record['tvshowid']]] if record['tvshowid'] in raw_by_key else []


def _lookup_items(server, libraries, kind, items, stop_first, base=None, span=0):
    type_num = 1 if kind == 'movie' else 2
    allowed = {str(c['key']) for c in libraries}
    base_params = {'type': type_num, 'includeGuids': 1, 'excludeElements': EXCLUDE_NO_TAGS}
    ctx = net.sync_ctx()
    out, seen_keys = [], set()

    def add_hits(hits):
        for r in hits:
            rk = str(r.get('ratingKey'))
            if rk and rk not in seen_keys:
                seen_keys.add(rk)
                out.append(r)

    total = max(1, len(items))
    for i, item in enumerate(items, 1):
        net.check_cancel()
        if ctx is not None and (i == 1 or i % 5 == 0 or i == len(items)):
            text = 'Checking Plex ({}): {:,} / {:,}'.format(server.name, i, len(items))
            if base is not None and span > 0:
                ctx.update(base + int(span * i / float(total)), text)
            else:
                ctx.note(text)
        matched_here = False
        if len(libraries) > 1 and not plexapi.global_blocked(server.id):
            global_ok = True
            if item.get('title'):
                rows = server.global_pages(dict(base_params, title=item['title']), allowed)
                if rows is None:
                    global_ok = False
                else:
                    hits = _match_lookup_rows(server, kind, rows, item, take_all=(not stop_first))
                    if hits:
                        add_hits(hits)
                        matched_here = True
            if global_ok and not matched_here and item.get('year') and item.get('ids'):
                rows = server.global_pages(dict(base_params, year=item['year']), allowed)
                if rows is None:
                    global_ok = False
                else:
                    hits = _match_lookup_rows(server, kind, rows, {'ids': item['ids']}, take_all=(not stop_first))
                    if hits:
                        add_hits(hits)
                        matched_here = True
            if global_ok:
                continue
        for chosen in libraries:
            sec_key = str(chosen['key'])
            path = '/library/sections/{}/all'.format(sec_key)
            sec_hit = False
            if item.get('title'):
                rows = list(server.pages(path, dict(base_params, title=item['title'])))
                for r in rows:
                    if isinstance(r, dict):
                        r.setdefault('librarySectionID', sec_key)
                hits = _match_lookup_rows(server, kind, rows, item, take_all=(not stop_first))
                if hits:
                    add_hits(hits)
                    sec_hit = True
            if not sec_hit and item.get('year') and item.get('ids'):
                rows = list(server.pages(path, dict(base_params, year=item['year'])))
                for r in rows:
                    if isinstance(r, dict):
                        r.setdefault('librarySectionID', sec_key)
                hits = _match_lookup_rows(server, kind, rows, {'ids': item['ids']}, take_all=(not stop_first))
                if hits:
                    add_hits(hits)
                    sec_hit = True
            if sec_hit and stop_first:
                break
    return out


def _read_for_to_plex(server, libraries, info, base=0, span=100):
    """Read only what `to_plex` needs from one server -> (plexmap.Library, used_targeted)."""
    lib = plexmap.Library(server.name)
    movie_libs = [c for c in libraries if c.get('type') == 'movie']
    show_libs = [c for c in libraries if c.get('type') == 'show']
    need_movies = bool(info['movies'] and movie_libs)
    need_shows = bool(info['shows'] and show_libs)
    need_ep_stage = bool(need_shows and info['any_ep_work'])
    stages = int(need_movies) + int(need_shows) + int(need_ep_stage)
    per = (span / float(max(1, stages))) if stages else 0
    idx = 0

    if need_movies:
        s_base, s_span = int(base + per * idx), max(1, int(per))
        idx += 1
        if info['can_target_movies']:
            lib.add_movies(_lookup_items(server, movie_libs, 'movie', info['movies'], stop_first=True,
                                         base=s_base, span=s_span))
        else:
            lib.add_movies(_query_sections(server, movie_libs, 'movie',
                                           {'type': 1, 'includeGuids': 1, 'excludeElements': EXCLUDE_NO_TAGS},
                                           'Movies', base=s_base, span=s_span))

    if need_shows:
        s_base, s_span = int(base + per * idx), max(1, int(per))
        idx += 1
        if info['can_target_shows']:
            lib.add_shows(_lookup_items(server, show_libs, 'show', info['shows'],
                                        stop_first=not info['any_ep_work'], base=s_base, span=s_span))
        else:
            lib.add_shows(_query_sections(server, show_libs, 'show',
                                          {'type': 2, 'includeGuids': 1, 'excludeElements': EXCLUDE_NO_TAGS},
                                          'TV', base=s_base, span=s_span))

    if lib.shows and info['any_ep_work']:
        s_base, s_span = int(base + per * idx), max(1, int(per))
        show_idx = lib.index()
        needed_copies = {}
        for g in info['show_groups']:
            if not (g['completed'] or g['partial'] or g['ep_ratings']):
                continue
            record = show_idx.show(g['item'])
            if record is None:
                continue
            copies = show_idx.show_copies(record['tvshowid'])
            if not g['ep_ratings']:
                all_watched = bool(copies) and all(
                    c.get('leaf_count') is not None and c.get('viewed_leaf_count') is not None
                    and c['viewed_leaf_count'] >= c['leaf_count']
                    for c in copies
                )
                if all_watched:
                    continue
                if (g['completed'] and not g['partial'] and len(copies) == 1
                        and (copies[0].get('leaf_count') or 0) > 0 and copies[0].get('viewed_leaf_count') == 0):
                    continue
            for c in copies:
                needed_copies.setdefault(c['tvshowid'], c)
        if needed_copies:
            use_bulk = False
            affected_secs = set()
            if not info['can_target_shows']:
                affected_secs = {c['section'] for c in needed_copies.values() if c.get('section')}
                if not affected_secs:
                    affected_secs = {str(c['key']) for c in show_libs}
                sec_shows = [s for s in lib.shows if s.get('section') in affected_secs]
                if (all(c.get('leaf_count') is not None for c in needed_copies.values())
                        and all(s.get('leaf_count') is not None for s in sec_shows)):
                    per_show_calls = sum(max(1, -(-(c['leaf_count'] or 1) // plexapi.PAGE)) for c in needed_copies.values())
                    bulk_calls = sum(
                        max(1, -(-sum(s['leaf_count'] for s in sec_shows if s.get('section') == sec) // plexapi.PAGE))
                        for sec in affected_secs
                    )
                    use_bulk = bulk_calls < per_show_calls
            if use_bulk:
                sec_names = {str(c['key']): c.get('title') or 'TV' for c in show_libs}
                sec_list = sorted(affected_secs)
                e_per = s_span / float(max(1, len(sec_list)))
                for j, sec in enumerate(sec_list):
                    net.check_cancel()
                    rows = list(server.pages('/library/sections/{}/allLeaves'.format(sec),
                                             {'excludeElements': EXCLUDE_NO_TAGS},
                                             label=sec_names.get(sec, 'TV') + ' - episodes',
                                             base=int(s_base + e_per * j), span=max(1, int(e_per))))
                    for r in rows:
                        if isinstance(r, dict):
                            r.setdefault('librarySectionID', sec)
                    lib.add_episodes(rows)
            else:
                copy_list = list(needed_copies.values())
                e_per = s_span / float(max(1, len(copy_list)))
                for j, c in enumerate(copy_list):
                    net.check_cancel()
                    rows = list(server.pages('/library/metadata/{}/allLeaves'.format(c['tvshowid']),
                                             {'excludeElements': EXCLUDE_NO_TAGS},
                                             label=(c.get('title') or 'TV') + ' - episodes',
                                             base=int(s_base + e_per * j), span=max(1, int(e_per))))
                    if c.get('section'):
                        for r in rows:
                            if isinstance(r, dict):
                                r.setdefault('librarySectionID', c['section'])
                    lib.add_episodes(rows)

    used_bulk = ((need_movies and not info['can_target_movies'])
                 or (need_shows and not info['can_target_shows']))
    return lib, not used_bulk


# ------------------------------------------------------------------------------ services -> Plex
def _read_source(ui, dry, src):
    """-> (rows for kodimap.simkl_to_kodi, commit()) or (None, None) when the source has nothing new."""
    if src == 'mdblist':
        results = sync.run(ui, dry=dry, dest='plex', defer_save=True)          # saved only after Plex succeeds
        history, ratings = results.pop('collected')
        return kodimap.neutral_to_rows(history, ratings), results.pop('commit')
    if src == 'kodi':
        state, started = kodisync.load_state(), sync.utc_now()
        key = 'to_plex'
        since = (state.get(key) or {}).get('since')
        ui.update(5, 'Reading the Kodi library...')
        movies, shows, episodes = kodisync.read_library()
        history, ratings = kodimap.kodi_to_simkl(movies, shows, episodes, since, Counter())

        def commit():
            state[key] = {'since': started}
            kodisync.save_state(state)
        return kodimap.neutral_to_rows(history, ratings), commit
    state = kodisync.load_state()
    key = '{}_to_plex'.format(src)
    if src == 'simkl':
        read = kodisync._read_simkl(ui, state, key)
        if read is None:
            return None, None
        rows, snapshot = read[0], read[1]
    else:
        read = kodisync.READERS[src](ui, state, key)
        if read is None:
            return None, None
        rows, snapshot = kodimap.neutral_to_rows(read[0], read[1]), read[2]

    def commit():
        state[key] = snapshot
        kodisync.save_state(state)
    return rows, commit


def _apply(server, acts, stats, ui=None, base=55, span=40):
    total = len(acts)
    ctx = net.sync_ctx() if ui is not None else None
    for n, (kind, key, value) in enumerate(acts, 1):
        net.check_cancel()
        if ui is not None and ui.cancelled():
            raise sync.Cancelled()
        if ctx is not None and (n == 1 or n % 5 == 0 or n == total):
            ctx.update(base + int(span * n / max(1, total)), 'Updating Plex ({}): {:,} / {:,}'.format(server.name, n, total))
        res = server.scrobble(key) if kind == 'scrobble' else server.rate(key, value[0], value[1])
        if not res.ok:
            stats['failed'] += 1
            if res.network_error:
                raise plexapi.ServerDown('{}: no answer'.format(server.name))


def to_plex(ui, dry, src):
    _ready()
    if src not in ('mdblist', 'kodi') and not dry:
        kodisync._need(src)
    with net.sync_scope(ui) as ctx:
        rows, commit = _read_source(ui, dry, src)
        if rows is None:
            return {'unchanged': True, 'src': src}
        if not rows:
            if not dry:
                commit()
            return {'unchanged': True, 'src': src}
        info = _analyze_rows(rows)
        ctx.update(50, 'Connecting to Plex...')
        targets, skipped = plexapi.connect_chosen()

        def _sync_one(server, libraries, wui):
            net.check_cancel()
            read_span = 100 if dry else 50
            apply_span = 50
            wui.update(0, 'Reading Plex: {}...'.format(server.name))
            stats = Counter()
            try:
                lib, used_targeted = _read_for_to_plex(server, libraries, info, base=0, span=read_span)
                acts = plexmap.plan_to_plex(rows, lib.index(), stats)
                if not dry:
                    _apply(server, acts, stats, ui=wui, base=read_span, span=apply_span)
            except plexapi.ServerDown as e:
                return ('skipped', server.name, str(e).split(': ', 1)[-1])
            stats['empty'] = 0 if used_targeted else int(lib.empty())
            return ('done', server.name, stats)

        done = []
        for outcome in _run_servers(targets, _sync_one, ui, 55, 45):
            if outcome[0] == 'done':
                done.append((outcome[1], outcome[2]))
            else:
                skipped.append((outcome[1], outcome[2]))
        if not dry and not skipped:
            commit()
    return {'servers': done, 'skipped': skipped, 'src': src}


def summary_to_plex(results, dry=False):
    src = LABELS.get(results.get('src'), results.get('src'))
    if results.get('unchanged'):
        return 'Nothing has changed on {} since the last sync.'.format(src)
    verb = 'Would mark' if dry else 'Marked'
    lines, watched = [], 0
    for name, s in results['servers']:
        line = '{}: {} {} movies and {} episodes watched, {} ratings and {} episode ratings added.'.format(
            name, verb, s['movies'], s['episodes'], s['ratings'], s['episode_ratings'])
        if s['empty']:
            line += ' The chosen libraries are empty.'
        elif s['not_in_kodi']:
            line += ' {} {} items are not in the chosen libraries.'.format(s['not_in_kodi'], src)
        if s['failed']:
            line += ' {} changes were refused; see the debug log.'.format(s['failed'])
        lines.append(line)
        watched += s['movies'] + s['episodes']
    for name, reason in results['skipped']:
        lines.append('{}: skipped ({}).'.format(name, reason))
    if watched:
        lines.append('Plex keeps no watch dates: items marked watched are dated today. Ratings keep their date.')
    if results['skipped'] and not dry:
        lines.append('Run the sync again when the skipped servers are back.')
    lines.append('Nothing was changed.' if dry else 'Nothing was un-watched or overwritten.')
    return '\n'.join(lines)


# ------------------------------------------------------------------------------ Plex -> services
def from_plex(ui, dry, dst):
    _ready()
    dest = None if dst == 'kodi' else (providers.get(dst) if dry else kodisync._need(dst))
    ratings_only = bool(dest is not None and dest.ratings_only)
    state, started = load_state(), sync.utc_now()
    key = 'to_' + dst
    since = (state.get(key) or {}).get('since')
    with net.sync_scope(ui) as ctx:
        targets, skipped = plexapi.connect_chosen(ui)

        def _read_one(server, chosen, wui):
            net.check_cancel()
            wui.update(0, 'Reading Plex: {}...'.format(server.name))
            try:
                return ('ok', read_library(server, chosen, history_since=since, history=not ratings_only,
                                           ratings_only=ratings_only, anime_only=(dst == 'anilist'), base=0, span=100))
            except plexapi.ServerDown as e:
                return ('skipped', server.name, str(e).split(': ', 1)[-1])

        libraries = []
        for outcome in _run_servers(targets, _read_one, ui, 10, 45):
            if outcome[0] == 'ok':
                libraries.append(outcome[1])
            else:
                skipped.append((outcome[1], outcome[2]))
        stats, totals, unmatched = Counter(), Counter(), []
        history, ratings = plexmap.plex_to_neutral(libraries, since, stats, anime_only=(dst == 'anilist'))
        if dst == 'kodi':
            ctx.update(55, 'Reading the Kodi library...')
            movies, shows, episodes = kodisync.read_library()
            kodi_stats = Counter()
            updates = kodimap.simkl_to_kodi(kodimap.neutral_to_rows(history, ratings),
                                            kodimap.KodiIndex(movies, shows, episodes), kodi_stats)
            applied = 0 if dry else kodisync.apply_to_kodi(ui, updates, kodi_stats, base=60, span=40)
            if not dry and not skipped:
                state[key] = {'since': started}
                save_state(state)
            return {'stats': kodi_stats, 'updates': len(updates), 'applied': applied, 'since': since,
                    'servers': [lib.name for lib in libraries], 'skipped': skipped, 'dst': dst,
                    'empty': not (movies or episodes)}
        if not dry:
            kodisync._push(ui, dest, history, ratings, totals, unmatched, 55)
            if not skipped:
                state[key] = {'since': started}
                save_state(state)
    return {'stats': stats, 'totals': totals, 'unmatched': unmatched, 'since': since,
            'servers': [lib.name for lib in libraries], 'skipped': skipped, 'dst': dst}


def summary_from_plex(results, dry=False):
    if results['dst'] == 'kodi':
        lines = ['Read from Plex: {}.'.format(', '.join(results['servers']) or 'no server answered'),
                 kodisync.summary_from_simkl(results, dry).replace('Simkl items', 'Plex items')]
        for name, reason in results['skipped']:
            lines.append('{}: skipped ({}).'.format(name, reason))
        if results['skipped'] and not dry:
            lines.append('Run the sync again when the skipped servers are back.')
        return '\n'.join(lines)
    dst = LABELS.get(results['dst'], results['dst'])
    s, t = results['stats'], results['totals']
    lines = ['Read from Plex: {}.'.format(', '.join(results['servers']) or 'no server answered')]
    if providers.get(results['dst']).ratings_only:
        lines.append('{} to {}: {} ratings.'.format('Would send' if dry else 'Sent', dst, s['ratings']))
    else:
        lines.append('{} to {}: {} movies, {} episodes ({} with their Plex date, {} undated = watched today), {} ratings.'.format(
            'Would send' if dry else 'Sent', dst, s['movies'], s['episodes'], s['dated'], s['undated'], s['ratings']))
    if results.get('since'):
        lines.append('Only items watched or rated since the last sync were checked.')
    if s['unmatched']:
        lines.append('{} Plex items have no usable ids or title and year and were skipped.'.format(s['unmatched']))
    if s['ignored']:
        lines.append('{} episode ratings were ignored (the sync sends movie and show ratings).'.format(s['ignored']))
    if t['not_found']:
        names = results.get('unmatched') or []
        lines.append('{} items could not be matched on {}{}.'.format(
            t['not_found'], dst, ' (e.g. {})'.format(', '.join(str(x) for x in names[:5])) if names else ''))
    if t['failed']:
        lines.append('{} items were refused by {}; see the debug log.'.format(t['failed'], dst))
    for name, reason in results['skipped']:
        lines.append('{}: skipped ({}).'.format(name, reason))
    if results['skipped'] and not dry:
        lines.append('Run the sync again when the skipped servers are back.')
    if dry:
        lines.append('Nothing was sent or saved.')
    return '\n'.join(lines)
