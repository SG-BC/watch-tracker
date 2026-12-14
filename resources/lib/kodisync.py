"""Manual one-way syncs that involve the Kodi library, plus Simkl -> MDBList. Add-only.

Kodi -> Simkl / MDBList : watched movies/episodes with their last-played date (local time -> UTC), plus ratings
                that belong to those watches. Only items played since the last run are sent.
Simkl -> Kodi / MDBList : follows Simkl's two-step rule: GET /sync/activities first; if nothing changed since the
                saved snapshot, stop; otherwise read only the changed lists (date_from). Marks Kodi items
                watched (with Simkl's date) and fills in ratings where Kodi has none; or writes the same
                data to MDBList. Never un-watches.
MDBList -> Kodi lives in sync.py (it shares the MDBList reading passes).
Only the Kodi library is covered (PM4K and other streaming items are not in it).
"""
import json
import os
from collections import Counter

import xbmc

from . import cfg, kodimap, log, net, parsing, providers, sync, syncmap

PAGE = 500
# (kind, Simkl type, status): which lists hold watched items. 'completed' shows need no episode list.
LISTS = [('movie', 'movies', 'completed')] + [('show', t, s) for t in ('shows', 'anime')
                                              for s in ('watching', 'hold', 'dropped', 'completed')]
EXTRA = {'watching': {'extended': 'full', 'episode_watched_at': 'yes'},
         'hold': {'extended': 'full', 'episode_watched_at': 'yes'},
         'dropped': {'extended': 'full', 'episode_watched_at': 'yes', 'include_all_episodes': 'original'}}


def _file():
    return os.path.join(cfg.profile_dir(), 'kodi_sync.json')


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
        log.warning('could not save kodi_sync.json: {}'.format(e))


def reset_state():
    try:
        os.remove(_file())
    except OSError:
        pass


def _rpc(method, params):
    try:
        return json.loads(xbmc.executeJSONRPC(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})))
    except ValueError:
        return {}


def _library(method, key, props):
    out, start = [], 0
    while True:
        rows = (_rpc(method, {'properties': props, 'limits': {'start': start, 'end': start + PAGE}}).get('result') or {}).get(key) or []
        out.extend(rows)
        if len(rows) < PAGE:
            return out
        start += PAGE


def read_library():
    movies = _library('VideoLibrary.GetMovies', 'movies', ['title', 'year', 'playcount', 'lastplayed', 'userrating', 'uniqueid', 'imdbnumber', 'genre', 'country'])
    shows = _library('VideoLibrary.GetTVShows', 'tvshows', ['title', 'year', 'userrating', 'uniqueid', 'imdbnumber', 'genre', 'country'])
    episodes = _library('VideoLibrary.GetEpisodes', 'episodes', ['tvshowid', 'season', 'episode', 'playcount', 'lastplayed', 'userrating'])
    return movies, shows, episodes


def _need(name):
    provider = providers.get(name)
    if not provider.logged_in():
        raise sync.SyncError('Log in to {} in the settings first.'.format(provider.label))
    return provider


def apply_to_kodi(ui, updates, stats, base=50, span=50):
    """Run JSON-RPC updates against the Kodi library; returns how many were applied."""
    applied = 0
    for n, (method, params) in enumerate(updates):
        if n % 25 == 0:
            if ui.cancelled():
                raise sync.Cancelled()
            ui.update(base + int(span * n / max(1, len(updates))), 'Updating Kodi: {} of {}'.format(n, len(updates)))
        if 'error' in _rpc(method, params):
            stats['failed'] += 1
        else:
            applied += 1
    return applied


# ------------------------------------------------------------------------------ Kodi -> a service
def to_service(ui, dry, name):
    dest = providers.get(name) if dry else _need(name)
    state, started = load_state(), sync.utc_now()
    key = 'to_' + name
    since = (state.get(key) or {}).get('since')
    with net.sync_scope(ui) as ctx:
        ctx.update(5, 'Reading the Kodi library...')
        movies, shows, episodes = read_library()
        if name == 'anilist':
            movies = [m for m in movies if syncmap.is_anime(m.get('genre'), m.get('country'), m.get('uniqueid'))]
            shows = [s for s in shows if syncmap.is_anime(s.get('genre'), s.get('country'), s.get('uniqueid'))]
            keep = {s.get('tvshowid') for s in shows}
            episodes = [e for e in episodes if e.get('tvshowid') in keep]
        stats, totals, unmatched = Counter(), Counter(), []
        history, ratings = kodimap.kodi_to_simkl(movies, shows, episodes, since, stats)
        if not dry:
            _push(ui, dest, history, ratings, totals, unmatched, 20)
            state[key] = {'since': started}
            save_state(state)
    return {'stats': stats, 'totals': totals, 'unmatched': unmatched, 'since': since}


def to_simkl(ui, dry=False):
    return to_service(ui, dry, 'simkl')


def summary_to(results, dry=False, label='Simkl', ratings_only=False):
    s, t = results['stats'], results['totals']
    lines = ['{} to {}: {} ratings.'.format('Would send' if dry else 'Sent', label, s['ratings'])] if ratings_only else [
        '{} to {}: {} movies, {} episodes ({} with their Kodi date, {} undated = watched today), {} ratings.'.format(
            'Would send' if dry else 'Sent', label, s['movies'], s['episodes'], s['dated'], s['undated'], s['ratings'])]
    if results.get('since'):
        lines.append('Only items played since the last sync were checked.')
    if s['unmatched']:
        lines.append('{} Kodi items have no usable ids or title and year and were skipped.'.format(s['unmatched']))
    if s['ignored']:
        lines.append('{} episode ratings were ignored (the services have none for shows\' episodes).'.format(s['ignored']))
    if t['not_found']:
        names = results.get('unmatched') or []
        lines.append('{} items could not be matched on {}{}.'.format(
            t['not_found'], label, ' (e.g. {})'.format(', '.join(names[:5])) if names else ''))
    if t['failed']:
        lines.append('{} items were refused by {}; see the debug log.'.format(t['failed'], label))
    return '\n'.join(lines)


def summary_to_simkl(results, dry=False):
    return summary_to(results, dry, 'Simkl')


# ------------------------------------------------------------------------------ Simkl -> Kodi / MDBList
def _read_simkl(ui, state, state_key, anime_only=False):
    """-> (rows, activities, date_from) or None when Simkl has nothing new since the last run."""
    sim = _need('simkl')
    snapshot = state.get(state_key) or {}
    ui.update(3, 'Asking Simkl what changed...')
    act = sim.get_activities()
    if act.auth_error:
        raise sync.SyncError('Simkl login is missing or expired. Log in again in the settings.')
    if not act.ok or not isinstance(act.body, dict):
        raise sync.SyncError('Could not read Simkl activity (HTTP {}). Try again.'.format(act.status))
    if anime_only and snapshot.get('anime') and act.body.get('anime') == snapshot.get('anime'):
        return None
    if snapshot.get('all') and act.body.get('all') == snapshot.get('all'):
        return None
    date_from = snapshot.get('all')
    lists = [x for x in LISTS if x[1] == 'anime'] if anime_only else LISTS
    rows = []
    for i, (kind, type_, status) in enumerate(lists):
        if ui.cancelled():
            raise sync.Cancelled()
        params = dict(EXTRA.get(status, {}))
        if date_from:
            params['date_from'] = date_from
        res = sim.get_all_items(type_, status, params)
        if res.auth_error:
            raise sync.SyncError('Simkl login is missing or expired. Log in again in the settings.')
        if not res.ok:
            raise sync.SyncError('Could not read Simkl ({} {}: HTTP {}). Try again.'.format(type_, status, res.status))
        body = res.body if isinstance(res.body, dict) else {}
        rows += [(kind, status, r) for r in (body.get(type_) or [])]
        ui.update(5 + int(35 * (i + 1) / len(lists)), 'Reading Simkl: {} {}'.format(type_, status))
    return rows, act.body, date_from


def from_simkl(ui, dry=False):
    state = load_state()
    with net.sync_scope(ui) as ctx:
        read = _read_simkl(ui, state, 'simkl_activities')
        if read is None:
            return {'unchanged': True}
        rows, activities, date_from = read
        ctx.update(45, 'Reading the Kodi library...')
        movies, shows, episodes = read_library()
        stats = Counter()
        updates = kodimap.simkl_to_kodi(rows, kodimap.KodiIndex(movies, shows, episodes), stats)
        applied = 0
        if not dry:
            applied = apply_to_kodi(ui, updates, stats)
            state['simkl_activities'] = activities
            save_state(state)
    return {'stats': stats, 'updates': len(updates), 'applied': applied, 'first': not date_from,
            'empty': not (movies or episodes)}


def simkl_to_service(ui, dry, name):
    dest = providers.get(name) if dry else _need(name)
    state = load_state()
    key = 'simkl_to_' + name
    with net.sync_scope(ui):
        read = _read_simkl(ui, state, key, anime_only=(name == 'anilist'))
        if read is None:
            return {'unchanged': True}
        rows, activities, date_from = read
        stats, totals, unmatched = Counter(), Counter(), []
        history, ratings = kodimap.simkl_rows_to_neutral(rows, stats)
        if not dry:
            _push(ui, dest, history, ratings, totals, unmatched, 45)
            state[key] = activities
            save_state(state)
    return {'stats': stats, 'totals': totals, 'unmatched': unmatched, 'first': not date_from}


def simkl_to_mdblist(ui, dry=False):
    return simkl_to_service(ui, dry, 'mdblist')


def _push(ui, dest, history, ratings, totals, unmatched, base):
    """Send neutral history, then ratings, to a writing service (batched, cancellable). A ratings-only one gets no history."""
    if dest.ratings_only:
        history = {}
    if hasattr(dest, 'sync_push'):
        with net.sync_scope(ui):
            dest.sync_push(history, ratings, totals, unmatched, ui, base)
        return
    steps = []
    if history:
        steps.append(('Sending watch history to ' + dest.label, history, dest.add_history, syncmap.count_events(history)))
    if ratings:
        steps.append(('Sending ratings to ' + dest.label, ratings, dest.add_ratings, syncmap.count_events(ratings)))
    if not steps:
        return
    span = max(1, 100 - int(base))
    total = sum(s[3] for s in steps) or 1
    at = int(base)
    with net.sync_scope(ui):
        for i, (verb, payload, write, count) in enumerate(steps):
            net.check_cancel()
            part = (100 - at) if i == len(steps) - 1 else max(1, int(span * count / total))
            sync.Pusher(write, sync.batch_for(dest), totals, unmatched, dest.label, ui=ui, base=at, span=part, verb=verb).push(payload)
            at = min(100, at + part)


def summary_to_service(results, dry, src_label, dst_label, ratings_only=False):
    if results.get('unchanged'):
        return 'Nothing has changed on {} since the last sync.'.format(src_label)
    s, t = results['stats'], results['totals']
    lines = ['{} to {}: {} ratings.'.format('Would send' if dry else 'Sent', dst_label, s['ratings'])] if ratings_only else [
        '{} to {}: {} movies, {} episodes, {} whole shows, {} ratings.'.format(
            'Would send' if dry else 'Sent', dst_label, s['movies'], s['episodes'], s['shows'], s['ratings'])]
    if s['unmatched']:
        lines.append('{} {} items have no usable ids and were skipped.'.format(s['unmatched'], src_label))
    if t['not_found']:
        names = results.get('unmatched') or []
        lines.append('{} items could not be matched on {}{}.'.format(
            t['not_found'], dst_label, ' (e.g. {})'.format(', '.join(str(n) for n in names[:5])) if names else ''))
    if t['failed']:
        lines.append('{} items were refused by {}; see the debug log.'.format(t['failed'], dst_label))
    return '\n'.join(lines)


def summary_simkl_to_mdblist(results, dry=False):
    return summary_to_service(results, dry, 'Simkl', 'MDBList')


# ------------------------------------------------------------------------------ MDBList -> WeTrakr / AniList
def _counts(history, ratings):
    return Counter(movies=len(history.get('movies') or []),
                   episodes=sum(len(sn.get('episodes') or []) for sh in history.get('shows') or []
                                for sn in sh.get('seasons') or []),
                   shows=sum(1 for sh in history.get('shows') or [] if not sh.get('seasons')),
                   ratings=sum(len(v) for v in ratings.values()))


def mdblist_to_service(ui, dry, name):
    dest = providers.get(name) if dry else _need(name)
    with net.sync_scope(ui):
        results = sync.run(ui, dry=dry, dest=name, defer_save=True)
        history, ratings = results.pop('collected')
        commit = results.pop('commit')
        totals, unmatched = Counter(), []
        if not dry:
            _push(ui, dest, history, ratings, totals, unmatched, 50)
            commit()
    return {'stats': _counts(history, ratings), 'totals': totals, 'unmatched': unmatched}


# ------------------------------------------------------------------------------ WeTrakr / AniList -> anywhere
def _read_wetrakr(ui, state, key):
    """-> (history, ratings, snapshot) or None when WeTrakr has nothing new since the last run."""
    wt = _need('wetrakr')
    ui.update(3, 'Asking WeTrakr what changed...')
    stamp = wt.activity_stamp()
    snapshot = state.get(key) or {}
    if stamp and snapshot.get('all') == stamp:
        return None
    try:
        ui.update(10, 'Reading the WeTrakr watch history...')
        history = wt.read_history(snapshot.get('all'))
        ui.update(35, 'Reading the WeTrakr ratings...')
        ratings = wt.read_ratings(snapshot.get('all'))
    except RuntimeError as e:
        raise sync.SyncError('Could not read WeTrakr ({}). Try again.'.format(e))
    return history, ratings, {'all': stamp}


def _read_anilist(ui, state, key):
    al = _need('anilist')
    ui.update(5, 'Reading your AniList list...')
    try:
        history, ratings = al.read_all()
    except RuntimeError as e:
        raise sync.SyncError('Could not read AniList ({}). Try again.'.format(e))
    return history, ratings, {}


def _read_tmdb(ui, state, key, anime_only=False):
    """-> ({}, ratings, snapshot): every TMDB rating (TMDB keeps no watch history and has no change stamp, so it is read whole)."""
    tm = _need('tmdb')
    ui.update(5, 'Reading your TMDB ratings...')
    try:
        ratings = tm.read_ratings(anime_only=anime_only)
    except RuntimeError as e:
        raise sync.SyncError('Could not read TMDB ({}). Try again.'.format(e))
    return {}, ratings, {}


READERS = {'wetrakr': _read_wetrakr, 'anilist': _read_anilist, 'tmdb': _read_tmdb}


def _resolve_for_mdblist(ui, history, ratings, totals, unmatched, base=35, span=25):
    """Attach imdb/tmdb/tvdb ids to AniList items before pushing to MDBList: Simkl bridge first (when logged in),
    else MDBList's cached exact title + year search. Unresolved items are counted as not_found."""
    mdb, sim = providers.get('mdblist'), providers.get('simkl')
    items = []
    for payload in (history, ratings):
        for key, kind in (('movies', 'movie'), ('shows', 'show')):
            for it in payload.get(key) or []:
                items.append((kind, it))
    seen_keys = {}
    unique = []
    for kind, it in items:
        uk = (kind, syncmap.show_key(it))
        if uk not in seen_keys:
            seen_keys[uk] = None
            unique.append((uk, kind, it))
    ctx = net.sync_ctx()
    for i, (uk, kind, it) in enumerate(unique, 1):
        net.check_cancel()
        if ctx:
            ctx.update(base + int(span * i / max(1, len(unique))),
                       'Matching items for MDBList: {:,} / {:,}'.format(i, len(unique)))
        raw = it.get('ids') or {}
        found = parsing.normalize_ids(raw, kind)
        if not found and sim.logged_in():
            found = parsing.normalize_ids(sim.resolve_ids(kind, raw), kind)
        if not found and it.get('title') and it.get('year'):
            found = mdb.search_ids(kind, it['title'], it['year'])
        seen_keys[uk] = found
    reported = set()
    for kind, it in items:
        uk = (kind, syncmap.show_key(it))
        found = seen_keys.get(uk)
        if found:
            it['ids'] = dict(it.get('ids') or {}, **found)
        elif uk not in reported:
            reported.add(uk)
            totals['not_found'] += 1
            label = sync._label(it)
            if len(unmatched) < 30:
                unmatched.append(label)
                log.debug('not matched on MDBList ({}s): {}'.format(kind, label))


def _resolve_for_tmdb(ui, ratings, base=30, span=25):
    """Attach a TMDB/IMDb/TVDB id to AniList rated items before pushing to TMDB: Simkl bridge first (when logged in),
    else TMDB's cached exact title + year + Animation genre search."""
    from . import tmdbapi
    sim = providers.get('simkl')
    items = [(kind, it) for key, kind in (('movies', 'movie'), ('shows', 'show')) for it in ratings.get(key) or []]
    ctx = net.sync_ctx()
    for i, (kind, it) in enumerate(items, 1):
        net.check_cancel()
        if ctx:
            ctx.update(base + int(span * i / max(1, len(items))),
                       'Matching items for TMDB: {:,} / {:,}'.format(i, len(items)))
        ids = it.get('ids') or {}
        if ids.get('tmdb') or ids.get('imdb') or (kind != 'movie' and ids.get('tvdb')):
            continue
        if sim.logged_in():
            bridged = parsing.normalize_ids(sim.resolve_ids(kind, ids), kind)
            if bridged:
                it['ids'] = dict(ids, **bridged)
                continue
        if it.get('title') and it.get('year'):
            found = tmdbapi.search_anime_id('movie' if kind == 'movie' else 'tv', it['title'], it['year'])
            if found:
                it['ids'] = dict(ids, tmdb=found)


def from_service(ui, dry, src, dst):
    """WeTrakr / AniList / TMDB -> Kodi or another service (add-only)."""
    state = load_state()
    key = 'from_{}_to_{}'.format(src, dst)
    with net.sync_scope(ui) as ctx:
        read = _read_tmdb(ui, state, key, anime_only=(dst == 'anilist')) if src == 'tmdb' else READERS[src](ui, state, key)
        if read is None:
            return {'unchanged': True, 'src': src}
        history, ratings, snapshot = read
        totals, unmatched = Counter(), []
        results = {'stats': _counts(history, ratings), 'totals': totals, 'unmatched': unmatched, 'src': src}
        if dst == 'kodi':
            ctx.update(45, 'Reading the Kodi library...')
            movies, shows, episodes = read_library()
            stats = Counter()
            updates = kodimap.simkl_to_kodi(kodimap.neutral_to_rows(history, ratings),
                                            kodimap.KodiIndex(movies, shows, episodes), stats)
            applied = 0 if dry else apply_to_kodi(ui, updates, stats)
            results = {'stats': stats, 'updates': len(updates), 'applied': applied, 'src': src, 'empty': not (movies or episodes)}
        elif not dry:
            push_base = 45
            if src == 'anilist' and dst == 'mdblist':
                _resolve_for_mdblist(ui, history, ratings, totals, unmatched, base=30, span=35)
                push_base = 65
            elif src == 'anilist' and dst == 'tmdb':
                _resolve_for_tmdb(ui, ratings, base=30, span=25)
                push_base = 55
            _push(ui, _need(dst), history, ratings, totals, unmatched, push_base)
        if not dry:
            state[key] = snapshot
            save_state(state)
    return results


def summary_from_service(results, dry, src_label, dst_label, ratings_only=False):
    if results.get('unchanged'):
        return 'Nothing has changed on {} since the last sync.'.format(src_label)
    if 'updates' in results:
        return summary_from_simkl(results, dry).replace('Simkl items', src_label + ' items')
    return summary_to_service(results, dry, src_label, dst_label, ratings_only)


def summary_from_simkl(results, dry=False):
    if results.get('unchanged'):
        return 'Nothing has changed on Simkl since the last sync.'
    s = results['stats']
    lines = []
    if results.get('empty'):
        lines.append('Your Kodi library is empty. Syncing to Kodi only updates movies and episodes that are already in it.')
    lines.append('{} in Kodi: {} movies and {} episodes marked watched, {} ratings added.'.format(
        'Would change' if dry else 'Changed', s['movies'], s['episodes'], s['ratings']))
    if s['episode_ratings']:
        lines.append('{} episode ratings added.'.format(s['episode_ratings']))
    if s['not_in_kodi'] and not results.get('empty'):
        lines.append('{} Simkl items are not in your Kodi library.'.format(s['not_in_kodi']))
    if s['failed']:
        lines.append('{} Kodi updates failed; see the debug log.'.format(s['failed']))
    lines.append('Nothing was un-watched or overwritten.' if not dry else 'Nothing was changed.')
    return '\n'.join(lines)


# ------------------------------------------------------------------------------ MDBList -> Kodi (collected by sync.run)
def mdblist_to_kodi(ui, dry=False):
    with net.sync_scope(ui) as ctx:
        results = sync.run(ui, dry=dry, dest='kodi', defer_save=True)
        history, ratings = results.pop('collected')
        commit = results.pop('commit')
        ctx.update(55, 'Reading the Kodi library...')
        movies, shows, episodes = read_library()
        stats = Counter()
        updates = kodimap.simkl_to_kodi(kodimap.neutral_to_rows(history, ratings),
                                        kodimap.KodiIndex(movies, shows, episodes), stats)
        applied = 0 if dry else apply_to_kodi(ui, updates, stats, base=60, span=40)
        if not dry:
            commit()
    return {'sync': results, 'stats': stats, 'updates': len(updates), 'applied': applied, 'empty': not (movies or episodes)}


def summary_mdblist_to_kodi(results, dry=False):
    lines = [summary_from_simkl(results, dry).replace('Simkl items', 'MDBList items')]
    h = results['sync']['history']
    lines.append('MDBList held {} movies and {} episodes with a watch record.'.format(h['movies'], h['episodes']))
    return '\n'.join(lines)
