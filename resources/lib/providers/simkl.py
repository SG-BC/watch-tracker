"""Simkl: scrobble start/stop, movie ratings, mark-watched fallback, history/ratings writes for sync.

No search is needed: Simkl resolves ids server-side and accepts title + year. One call per user
action, never on a timer. Writes are paced to 1 per second.
"""
import re
import threading
import time

from .. import auth, cache, cfg, log, net, parsing, status, syncmap, ui
from .base import Provider, ref_key

MIN_INTERVAL = 1.1          # Simkl allows 1 POST per second
_pace_lock = threading.Lock()
_last_call = [0.0]


def _pace():
    with _pace_lock:
        wait = _last_call[0] + MIN_INTERVAL - time.time()
        if wait > 0:
            net.sleep(wait)
        _last_call[0] = time.time()


def _stamp(when):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(when))


class Simkl(Provider):
    name = 'simkl'
    label = 'Simkl'

    title_only_fallback = True

    def __init__(self):
        self._unmatched = set()     # items Simkl could not identify; this session only

    def enabled(self):
        if not cfg.get_bool('simkl_enabled', False):
            return False
        if not self.logged_in():
            ui.notify_once('simkl-login', 'Simkl: log in from the add-on settings')
            return False
        return True

    def watched_mark(self):
        return max(70, min(100, cfg.get_int('simkl_min_progress', 80)))

    def fetch_username(self):
        res = self._call('GET', '/users/settings')
        user = res.body.get('user') if res.ok else None
        return str((user or {}).get('name') or '') if isinstance(user, dict) else ''

    def check(self):
        if self.account.access_token() is None:
            status.set_status(self.name, False)
            return
        if not self.account.username():
            name = self.fetch_username()
            if name:
                self.account.set_username(name)
        status.set_status(self.name, True)

    # ------------------------------------------------------------------ http
    def _before_call(self):
        _pace()

    def _call(self, method, endpoint, params=None, json_data=None):
        return self._call_authed(method, endpoint, params, json_data)

    # ------------------------------------------------------------------ item objects
    @staticmethod
    def _ids(ref, kind=None):
        keys = ('imdb', 'tmdb') if (kind or ref['kind']) == 'movie' else ('imdb', 'tmdb', 'tvdb')
        return {k: v for k, v in (ref.get('ids') or {}).items() if k in keys}

    def item(self, ref):
        obj = {}
        if ref.get('title'):
            obj['title'] = ref['title']
        if ref.get('year'):
            obj['year'] = ref['year']
        ids = self._ids(ref)
        native = (ref.get('native') or {}).get(self.name)
        if native:
            ids = dict(ids, simkl=native)
        if ids:
            obj['ids'] = ids
        return obj

    def accepts(self, ref):
        if ref_key(ref) in self._unmatched:
            return False
        obj = self.item(ref)
        return bool(obj.get('ids')) or bool(obj.get('title') and obj.get('year'))      # title + year, never title alone

    def _payload(self, ref, progress):
        if ref['kind'] == 'movie':
            return {'progress': progress, 'movie': self.item(ref)}
        return {'progress': progress, 'show': self.item(ref),
                'episode': {'season': ref['season'], 'number': ref['episode']}}

    # ------------------------------------------------------------------ scrobbling
    def _scrobble(self, action, ref, progress):
        res = self._call('POST', '/scrobble/' + action, params={'min_progress': self.watched_mark()},
                         json_data=self._payload(ref, progress))
        if res.status == 409:           # already completed within the last hour: nothing to do
            res.status = 200
            res.note = 'already completed (409)'
        elif res.unmatched:
            self._unmatched.add(ref_key(ref))
            log.warning('simkl could not identify this item; skipping it for this session')
        if res.ok:
            self._remember_id(ref, res.body)
        return res

    def _remember_id(self, ref, body):
        """Keep the Simkl id (show / anime / movie ids.simkl) in ref['native'] and fill any missing standard
        external ids in ref['ids'] so later services (TMDB, Plex, IMDb) can reuse them without extra lookups."""
        if not isinstance(body, dict):
            return
        kind = 'movie' if ref.get('kind') == 'movie' else 'show'
        keep = ('imdb', 'tmdb') if kind == 'movie' else ('imdb', 'tmdb', 'tvdb')
        for key in ('show', 'anime', 'movie'):
            obj = body.get(key)
            if not isinstance(obj, dict):
                continue
            raw = obj.get('ids')
            if not isinstance(raw, dict):
                continue
            sid = raw.get('simkl')
            if str(sid or '').isdigit():
                ref.setdefault('native', {})[self.name] = int(sid)
            norm = parsing.normalize_ids(raw, kind)
            new_ids = dict(ref.get('ids') or {})
            changed = False
            for k in keep:
                if norm.get(k) and not new_ids.get(k):
                    new_ids[k] = norm[k]
                    changed = True
            for k in ('anilist', 'mal'):
                v = raw.get(k)
                if v not in (None, '', 0, '0') and str(v).isdigit() and not new_ids.get(k):
                    new_ids[k] = int(v)
                    changed = True
            if changed:
                ref['ids'] = new_ids
            return

    def start(self, ref, progress, position=None, duration=None):
        return self._scrobble('start', ref, progress)

    def stop(self, ref, progress, position=None, duration=None, when=None):
        return self._scrobble('stop', ref, progress)       # no retry loop: the saved pending stop covers it

    def mark_watched(self, ref, when):
        stamp = _stamp(when)
        item = self.item(ref)
        if ref['kind'] == 'movie':
            body = {'movies': [dict(item, watched_at=stamp)]}
        else:
            body = {'shows': [dict(item, seasons=[{'number': ref['season'], 'episodes': [
                {'number': ref['episode'], 'watched_at': stamp}]}])]}
        return self._call('POST', '/sync/history', json_data=body)

    # ------------------------------------------------------------------ ratings (movies only)
    def rating_supported(self, kind):
        return kind in ('movie', 'show')    # Simkl has no episode ratings; the live prompt only asks for movies/episodes

    def rate(self, ref, value, when=None):
        extra = {'rated_at': _stamp(when)} if when else {}
        key = 'movies' if ref['kind'] == 'movie' else 'shows'       # a show rating only comes from re-dating
        return self._call('POST', '/sync/ratings', json_data={key: [dict(self.item(ref), rating=value, **extra)]})

    # ------------------------------------------------------------------ title search (no ids, no year)
    def search_ids(self, kind, title, year=None, max_year=None):
        """GET /search/{movie|tv}: only for an item with no ids AND no usable year (Simkl matches by title +
        year on its own otherwise). `year` (the show's premiere year, +-1) or `max_year` (it cannot have
        premiered later) narrow the hits. Cached on disk; returns {'native_id': .., 'tmdb': ..} or {}."""
        mediatype = 'movie' if kind == 'movie' else 'tv'
        key = 'simkl|{}|{}|{}|{}'.format(mediatype, parsing.normalize(title), year or '', max_year or '')
        cached = cache.get(key)
        if cached is not None:
            return cached
        res = self._call('GET', '/search/' + mediatype, params={'q': title, 'limit': 10})
        if not res.ok:
            return {}
        rows = res.raw if isinstance(res.raw, list) else res.body.get('results') or []
        results = [dict(r, score=0) for r in rows if isinstance(r, dict)]
        best = parsing.pick_best(results, title, year, max_year)
        found = {}
        if best:
            ids = best.get('ids') or {}
            if ids.get('simkl_id') or ids.get('simkl'):
                found['native_id'] = int(ids.get('simkl_id') or ids.get('simkl'))
            if ids.get('tmdb'):
                found['tmdb'] = ids['tmdb']
        cache.put(key, found)
        log.debug('simkl title search {} "{}" ({}) -> {}'.format(mediatype, title, year, found or 'no match'))
        return found

    # ------------------------------------------------------------------ episode lists (catalog)
    def _catalog(self, endpoint):
        """Catalog reads (/tv/episodes, /anime/episodes) need no user token, even under AUTH V2: client_id,
        app-name, app-version and a User-Agent only. They do not count against the quota."""
        res = net.request('GET', self.account.BASE + endpoint, params=self.account.common_params(),
                          headers={'User-Agent': auth.user_agent()})
        rows = len(res.raw) if isinstance(res.raw, list) else 0
        log.debug('{} GET {} -> {} rows={}'.format(self.name, endpoint.rsplit('/', 1)[0], net.summarize(res), rows))
        return res

    def lookup_id(self, ref):
        """Simkl id of the ref's show from its imdb / tvdb / tmdb ids: GET /redirect, the Location header is read
        and not followed. Needs a Simkl login (AUTH V2); None when unknown."""
        ids = {k: v for k, v in (ref.get('ids') or {}).items() if k in ('imdb', 'tvdb', 'tmdb') and v}
        if not ids or not self.logged_in():
            return None
        res = self._call_authed('GET', '/redirect', params=dict(ids, to='simkl', type='tv'), allow_redirects=False)
        found = re.search(r'/(?:tv|anime)/(\d+)', res.headers.get('location') or '')
        return int(found.group(1)) if found else None

    def resolve_info(self, kind, ids):
        """Bridge external ids (anilist/mal <-> imdb/tmdb/tvdb) and anime metadata through Simkl /redirect +
        Cloudflare-cached detail endpoint. Cached on disk; returns {'ids': {...}, 'anime': True|False|None} or {}."""
        if not ids or not self.logged_in():
            return {}
        order = ('anilist', 'mal', 'imdb', 'tmdb') if kind == 'movie' else ('anilist', 'mal', 'imdb', 'tmdb', 'tvdb')
        picked = next(((k, ids[k]) for k in order if ids.get(k)), None)
        if not picked:
            return {}
        key, val = picked
        ckey = 'simkl|meta|{}|{}|{}'.format(kind, key, val)
        cached = cache.get(ckey)
        if cached is not None:
            return {'ids': dict(cached.get('ids') or {}), 'anime': cached.get('anime')} if cached else {}
        net.check_cancel()
        params = {'to': 'simkl', key: val}
        if key == 'tmdb':
            params['type'] = 'movie' if kind == 'movie' else 'tv'
        res = self._call_authed('GET', '/redirect', params=params, allow_redirects=False)
        loc = res.headers.get('location') or ''
        m = re.search(r'/(movies|tv|anime)/(\d+)', loc)
        if not m:
            if res.ok or res.status == 404:
                cache.put(ckey, {})
            return {}
        cat, sid = m.group(1), int(m.group(2))
        net.check_cancel()
        detail = self._catalog('/{}/{}'.format(cat, sid))
        if not detail.ok:
            if detail.status == 404:
                cache.put(ckey, {})
            return {}
        body = detail.body if isinstance(detail.body, dict) else {}
        raw = body.get('ids')
        found = {}
        if isinstance(raw, dict):
            norm = parsing.normalize_ids(raw, 'movie' if kind == 'movie' else 'show')
            keep = ('imdb', 'tmdb') if kind == 'movie' else ('imdb', 'tmdb', 'tvdb')
            for k in keep:
                if norm.get(k):
                    found[k] = norm[k]
            for k in ('anilist', 'mal'):
                v = raw.get(k)
                if v not in (None, '', 0, '0') and str(v).isdigit():
                    found[k] = int(v)
        genres = body.get('genres')
        if cat == 'anime' or found.get('anilist') or found.get('mal'):
            anime = True
        elif genres:
            anime = syncmap.is_anime(genres, body.get('country'), found)
        else:
            anime = None
        entry = {'ids': found, 'anime': anime}
        cache.put(ckey, entry)
        log.debug('simkl bridge {} {}={} -> {} anime={}'.format(kind, key, val, found or 'no ids', anime))
        return {'ids': dict(found), 'anime': anime}

    def resolve_ids(self, kind, ids):
        """Bridge external ids (anilist/mal <-> imdb/tmdb/tvdb) through Simkl. Cached on disk."""
        return dict(self.resolve_info(kind, ids).get('ids') or {})

    @staticmethod
    def _aired(rows, anime=False):
        out = set()
        for row in rows:
            if not isinstance(row, dict) or row.get('type') == 'special' or row.get('aired') is False:
                continue
            try:
                season, number = int(row.get('season', 1 if anime else None)), int(row.get('episode'))
            except (TypeError, ValueError):
                continue
            if season > 0 and number > 0:
                out.add((season, number))
        return sorted(out)

    def episode_list(self, ref):
        sid = (ref.get('native') or {}).get(self.name) or self.lookup_id(ref)
        if not sid:
            return None
        ref.setdefault('native', {})[self.name] = sid
        for kind in ('tv', 'anime'):            # an unknown id answers 200 [] on the wrong catalog
            res = self._catalog('/{}/episodes/{}'.format(kind, sid))
            pairs = self._aired(res.raw, kind == 'anime') if res.ok and isinstance(res.raw, list) else []
            if pairs:
                return pairs
        return None

    # ------------------------------------------------------------------ sync writes
    def add_history(self, payload):
        return self._call('POST', '/sync/history', json_data=payload)

    def add_ratings(self, payload):
        return self._call('POST', '/sync/ratings', json_data=payload)

    def remove_history(self, payload):
        return self._call('POST', '/sync/history/remove', json_data=payload)

    def remove_ratings(self, payload):
        return self._call('POST', '/sync/ratings/remove', json_data=payload)

    def watchlist(self):
        """Plan to watch: movies, shows and anime. Asks /sync/activities first; unchanged -> None is NOT returned,
        the caller keeps its copy through `watchlist_changed`."""
        out = []
        for type_, kind, key in (('movies', 'movie', 'movie'), ('shows', 'show', 'show'), ('anime', 'show', 'show')):
            res = self.get_all_items(type_, 'plantowatch')
            if not res.ok:
                return None
            for row in (res.body.get(type_) or []) if isinstance(res.body, dict) else []:
                obj = row.get(key) or row.get('anime') or row.get('show') or {}
                poster = obj.get('poster')
                out.append({'kind': kind, 'title': obj.get('title'), 'year': obj.get('year'),
                            'ids': {k: v for k, v in (obj.get('ids') or {}).items() if k in ('imdb', 'tmdb', 'tvdb')},
                            'poster': 'https://simkl.in/posters/{}_m.webp'.format(poster) if poster else ''})
        return out

    def watchlist_stamp(self):
        """Simkl's own 'something changed' stamp (activities.all); None when unknown."""
        res = self.get_activities()
        return res.body.get('all') if res.ok and isinstance(res.body, dict) else None

    def get_activities(self):
        return self._call('GET', '/sync/activities')

    def get_all_items(self, type_, status, params=None):
        return self._call('GET', '/sync/all-items/{}/{}'.format(type_, status), params=params)

    def add_to_list(self, payload):
        return self._call('POST', '/sync/add-to-list', json_data=payload)


PROVIDER = Simkl()
