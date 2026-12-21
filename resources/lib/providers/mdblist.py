"""MDBList: scrobble start/stop, ratings, mark-watched fallback, cached title search, sync reads and writes.
Free tier: 1,000 requests/day. Auth: OAuth device flow (PIN code), Bearer token."""
import time

from .. import cache, cfg, log, net, parsing, status, syncmap, ui
from .base import Provider

MAX_WAIT = 10
SEARCH_LIMIT = 10


def _stamp(when):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(when))


class MDBList(Provider):
    name = 'mdblist'
    label = 'MDBList'
    searches_by_title = True

    def enabled(self):
        if not cfg.get_bool('mdblist_enabled', True):
            return False
        if not self.logged_in():
            ui.notify_once('mdblist-login', 'MDBList: log in from the add-on settings')
            return False
        return True

    # ------------------------------------------------------------------ http
    def _request(self, method, endpoint, params=None, json_data=None):
        return self._call_authed(method, endpoint, params, json_data)

    def fetch_username(self):
        res = self._request('GET', '/user')
        return str(res.body.get('username') or res.body.get('name') or '') if res.ok else ''

    def check(self):
        if self.account.access_token() is None:
            status.set_status(self.name, False)
            return
        name = self.fetch_username()         # cheap; the result also sets the status
        if name:
            self.account.set_username(name)
            status.set_status(self.name, True)

    # ------------------------------------------------------------------ ids / payloads
    @staticmethod
    def _kind(ref):
        return 'movie' if ref['kind'] == 'movie' else 'show'

    def _ids(self, ref):
        return parsing.normalize_ids(ref.get('ids') or {}, self._kind(ref))

    def accepts(self, ref):
        return bool(self._ids(ref))

    def _payload(self, ref, progress):
        body = {'progress': progress, 'app_name': cfg.APP_NAME, 'app_version': cfg.version()}
        if ref['kind'] == 'movie':
            body['movie'] = {'ids': self._ids(ref)}
        else:
            body['show'] = {'ids': self._ids(ref),
                            'season': {'number': ref['season'], 'episode': {'number': ref['episode']}}}
        return body

    def _remember_ids(self, ref, body):
        """Fill any missing standard external ids from MDBList's scrobble response into ref['ids']."""
        if not isinstance(body, dict):
            return
        kind = self._kind(ref)
        keep = ('imdb', 'tmdb') if kind == 'movie' else ('imdb', 'tmdb', 'tvdb')
        obj = body.get('movie') if kind == 'movie' else body.get('show')
        raw = obj.get('ids') if isinstance(obj, dict) else None
        if not isinstance(raw, dict):
            return
        norm = parsing.normalize_ids(raw, kind)
        new_ids = dict(ref.get('ids') or {})
        changed = False
        for k in keep:
            if norm.get(k) and not new_ids.get(k):
                new_ids[k] = norm[k]
                changed = True
        if changed:
            ref['ids'] = new_ids

    # ------------------------------------------------------------------ scrobbling
    def start(self, ref, progress, position=None, duration=None):
        res = self._request('POST', '/scrobble/start', json_data=self._payload(ref, progress))
        if res.ok:
            self._remember_ids(ref, res.body)
        return res

    def stop(self, ref, progress, position=None, duration=None, when=None):
        """Retried once on network trouble / 5xx / short 429; start is never retried."""
        res = net.Result()
        for attempt in range(2):
            res = self._request('POST', '/scrobble/stop', json_data=self._payload(ref, progress))
            if res.ok or not res.transient or attempt:
                break
            time.sleep(min(res.retry_after or 3, MAX_WAIT))
        if res.ok:
            self._remember_ids(ref, res.body)
        return res

    def mark_watched(self, ref, when):
        stamp = _stamp(when)
        if ref['kind'] == 'movie':
            body = {'movies': [{'ids': self._ids(ref), 'watched_at': stamp}]}
        else:
            body = {'shows': [{'ids': self._ids(ref), 'seasons': [{'number': ref['season'], 'episodes': [
                {'number': ref['episode'], 'watched_at': stamp}]}]}]}
        return self._request('POST', '/sync/watched', json_data=body)

    # ------------------------------------------------------------------ ratings
    def rating_supported(self, kind):
        return kind in ('movie', 'show', 'episode')

    def rate(self, ref, value, when=None):
        extra = {'rated_at': _stamp(when)} if when else {}
        if ref['kind'] == 'movie':
            body = {'movies': [dict({'ids': self._ids(ref), 'rating': value}, **extra)]}
        elif ref['kind'] == 'show':
            body = {'shows': [dict({'ids': self._ids(ref), 'rating': value}, **extra)]}
        else:
            body = {'shows': [{'ids': self._ids(ref), 'seasons': [{'number': ref['season'], 'episodes': [
                dict({'number': ref['episode'], 'rating': value}, **extra)]}]}]}
        return self._request('POST', '/sync/ratings', json_data=body)

    # ------------------------------------------------------------------ title search (cached)
    def search_ids(self, kind, title, year=None, max_year=None):
        """GET /search/<movie|show>: ids of the exact-title match, {} if none. One request per
        never-seen title; hits and misses are cached on disk; network errors are not cached."""
        mediatype = 'movie' if kind == 'movie' else 'show'
        key = '{}|{}|{}|{}'.format(mediatype, parsing.normalize(title), year or '', max_year or '')
        cached = cache.get(key)
        if cached is not None:
            log.debug('search cache hit {} -> {}'.format(key, cached))
            return cached
        params = {'query': title, 'limit': SEARCH_LIMIT}
        if year:
            params['year'] = year
        res = self._request('GET', '/search/' + mediatype, params=params)
        if not res.ok:
            return {}
        results = [r for r in (res.body.get('search') or [])
                   if isinstance(r, dict) and r.get('type') in (None, '', mediatype)]
        best = parsing.pick_best(results, title, year, max_year)
        ids = parsing.normalize_ids(parsing.ids_from_search_item(best), mediatype) if best else {}
        cache.put(key, ids)
        log.debug('title search {} "{}" ({}) -> {}'.format(mediatype, title, year, ids or 'no match'))
        return ids

    def resolve_info(self, kind, ids):
        """Look up media metadata and anime status via MDBList GET /{source}/{type}/{id}.
        Cached on disk; returns {'ids': {...}, 'anime': True|False|None} or {}."""
        if not ids or not self.logged_in():
            return {}
        mediatype = 'movie' if kind == 'movie' else 'show'
        order = ('tmdb', 'imdb') if mediatype == 'movie' else ('tmdb', 'imdb', 'tvdb')
        picked = next(((k, ids[k]) for k in order if ids.get(k)), None)
        if not picked:
            return {}
        key, val = picked
        ckey = 'mdblist|meta|{}|{}|{}'.format(mediatype, key, val)
        cached = cache.get(ckey)
        if cached is not None:
            return {'ids': dict(cached.get('ids') or {}), 'anime': cached.get('anime')} if cached else {}
        net.check_cancel()
        res = self._request('GET', '/{}/{}/{}'.format(key, mediatype, val))
        if res.status == 404:
            cache.put(ckey, {})
            return {}
        if not res.ok:
            return {}
        body = res.body if isinstance(res.body, dict) else {}
        raw = dict(body.get('ids') or {}) if isinstance(body.get('ids'), dict) else {}
        for src, dst in (('imdb_id', 'imdb'), ('tmdbid', 'tmdb'), ('tvdbid', 'tvdb'), ('malid', 'mal')):
            if body.get(src) not in (None, '', 0, '0'):
                raw.setdefault(dst, body[src])
        found = {}
        norm = parsing.normalize_ids(raw, mediatype)
        keep = ('imdb', 'tmdb') if mediatype == 'movie' else ('imdb', 'tmdb', 'tvdb')
        for k in keep:
            if norm.get(k):
                found[k] = norm[k]
        for k in ('anilist', 'mal'):
            v = raw.get(k)
            if v not in (None, '', 0, '0') and str(v).isdigit():
                found[k] = int(v)
        genres = body.get('genres')
        if found.get('anilist') or found.get('mal'):
            anime = True
        elif genres:
            anime = syncmap.is_anime(genres, body.get('country'), found)
        else:
            anime = None
        entry = {'ids': found, 'anime': anime}
        cache.put(ckey, entry)
        log.debug('mdblist meta {} {}={} -> {} anime={}'.format(mediatype, key, val, found or 'no ids', anime))
        return {'ids': dict(found), 'anime': anime}

    # ------------------------------------------------------------------ sync writes (Simkl-shaped payloads in)
    def _convert(self, payload):
        """Neutral payload (title/year/ids per item) -> MDBList's (ids only). Items without a usable id are dropped."""
        out, dropped = {}, 0
        for key, kind in (('movies', 'movie'), ('shows', 'show')):
            rows = []
            for item in payload.get(key) or []:
                ids = parsing.normalize_ids(item.get('ids') or {}, kind)
                if not ids:
                    dropped += 1
                    continue
                rows.append(dict({k: v for k, v in item.items() if k not in ('title', 'year', 'ids', 'to', 'added_at')}, ids=ids))
            if rows:
                out[key] = rows
        if dropped:
            log.debug('mdblist: {} items without a usable id were not sent'.format(dropped))
        return out

    def add_history(self, payload):
        body = self._convert(payload)
        if not body:
            return net.Result(status=200, body={})
        return self._request('POST', '/sync/watched', json_data=body)

    def add_ratings(self, payload):
        body = self._convert(payload)
        if not body:
            return net.Result(status=200, body={})
        return self._request('POST', '/sync/ratings', json_data=body)

    def _remove(self, endpoint, payload):
        body = self._convert(payload)
        if not body:
            return net.Result(status=200, body={})
        return self._request('POST', endpoint, json_data=body)

    def remove_history(self, payload):
        return self._remove('/sync/watched/remove', payload)

    def remove_ratings(self, payload):
        return self._remove('/sync/ratings/remove', payload)

    # ------------------------------------------------------------------ watchlist
    def watchlist(self):
        out, cursor = [], None
        for _ in range(20):
            params = {'limit': 1000, 'append_to_response': 'poster'}
            if cursor:
                params['cursor'] = cursor
            res = self._request('GET', '/watchlist/items', params=params)
            if not res.ok:
                return None
            for key, kind in (('movies', 'movie'), ('shows', 'show')):
                for row in res.body.get(key) or []:
                    raw = dict(row.get('ids') or {})
                    if row.get('imdb_id'):
                        raw.setdefault('imdb', row['imdb_id'])
                    ids = parsing.normalize_ids(raw, kind)
                    out.append({'kind': kind, 'title': row.get('title'),
                                'year': row.get('release_year') or row.get('year'), 'ids': ids,
                                'poster': row.get('poster') if isinstance(row.get('poster'), str) else ''})
            cursor = (res.body.get('pagination') or {}).get('next_cursor') or res.body.get('next_cursor')
            if not cursor:
                break
        return out

    # ------------------------------------------------------------------ sync reads (MDBList -> others)
    def get_watched(self, cursor=None, since=None, limit=1000, plays=False, append=None):
        params = {'limit': limit}
        if plays:
            params['plays'] = 'all'     # one row per play, with that play's own date
        if cursor:
            params['cursor'] = cursor
        if since:
            params['since'] = since
        if append:
            params['append_to_response'] = append
        return self._request('GET', '/sync/watched', params=params)

    def get_ratings(self, cursor=None, since=None, limit=1000):
        params = {'limit': limit}
        if cursor:
            params['cursor'] = cursor
        if since:
            params['since'] = since
        return self._request('GET', '/sync/ratings', params=params)


PROVIDER = MDBList()
