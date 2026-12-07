"""TMDB: ratings only. TMDB keeps no watch history, so nothing is scrobbled or marked watched there. The rating prompt after
a movie or episode, the editor (Edit recent items) and the rating sync use it like any other service.

Ratings go out as whole numbers 1-10 (TMDB itself allows half steps). TMDB ignores a date on a new rating, so a rating is
dated when it is saved. A rating needs the TMDB id of the movie or show: the one the item carries, else TMDB's own lookup of
its imdb / tvdb id (tmdbapi.tmdb_id)."""
import time

from .. import cfg, log, net, status, syncmap, tmdbapi, ui
from .base import Provider


class TMDB(Provider):
    name = 'tmdb'
    label = 'TMDB'
    ratings_only = True

    def enabled(self):
        if not cfg.get_bool('tmdb_enabled', False):
            return False
        if not tmdbapi.configured():
            ui.notify_once('tmdb-config', 'TMDB: please log in from the add-on settings')
            return False
        if not self.logged_in():
            ui.notify_once('tmdb-login', 'TMDB: please log in from the add-on settings')
            return False
        return True

    # ------------------------------------------------------------------ account
    def fetch_username(self):
        return tmdbapi.username()

    def check(self):
        if self.account.access_token() is None:
            status.set_status(self.name, False)
            return
        if not self.account.username():
            name = self.fetch_username()
            if name:
                self.account.set_username(name)
        status.set_status(self.name, True)

    # ------------------------------------------------------------------ what can be rated here
    def accepts(self, ref):
        ids = ref.get('ids') or {}
        if ref['kind'] == 'movie':
            return bool(ids.get('tmdb') or ids.get('imdb'))
        if ref['kind'] == 'episode' and not (ref.get('season') is not None and ref.get('episode') is not None):
            return False
        return bool(ids.get('tmdb') or ids.get('tvdb') or ids.get('imdb'))

    def rating_supported(self, kind):
        return kind in ('movie', 'show', 'episode')

    @staticmethod
    def _found(res):
        status.report('tmdb', res)
        return res

    def rate(self, ref, value, when=None):
        kind = ref['kind']
        tmdb = tmdbapi.tmdb_id('movie' if kind == 'movie' else 'tv', ref.get('ids'))
        if tmdb is None:
            log.debug('tmdb: no TMDB id for this item, not rated')
            return net.Result(status=404)
        return self._found(tmdbapi.rate(kind, tmdb, value, ref.get('season'), ref.get('episode')))

    def remove_ratings(self, payload):
        """Neutral payload (movies / shows, an episode nested under its show) -> the ratings are deleted; a rating that
        is not there counts as removed."""
        removed, not_found = 0, []

        def delete(kind, tmdb, season=None, episode=None):
            res = self._found(tmdbapi.unrate(kind, tmdb, season, episode))
            return res if not (res.ok or res.status == 404) else None

        for key, kind, tv in (('movies', 'movie', 'movie'), ('shows', 'show', 'tv')):
            for it in payload.get(key) or []:
                tmdb = tmdbapi.tmdb_id(tv, it.get('ids'))
                if tmdb is None:
                    not_found.append(it)
                    continue
                episodes = [(s.get('number'), e.get('number')) for s in it.get('seasons') or []
                            for e in s.get('episodes') or []]
                if kind == 'show' and it.get('seasons'):
                    for season, episode in episodes:
                        failed = delete('episode', tmdb, season, episode)
                        if failed is not None:
                            return failed
                        removed += 1
                    continue
                failed = delete(kind, tmdb)
                if failed is not None:
                    return failed
                removed += 1
        return net.Result(status=200, body={'deleted': removed, 'not_found': not_found})

    # ------------------------------------------------------------------ sync: TMDB -> others
    def read_ratings(self, anime_only=False):
        """Every rating on TMDB -> a Simkl-shaped ratings payload: whole numbers (half up), the date of each movie / show rating
        when TMDB gives it. Episode ratings come as a show entry with its seasons. Raises RuntimeError."""
        movies, shows = [], []
        for rows, kind, out in ((tmdbapi.read_rated('movie'), 'movie', movies), (tmdbapi.read_rated('tv'), 'show', shows)):
            for row in rows:
                if anime_only and not tmdbapi.is_anime_row(row):
                    continue
                item = syncmap.media({'title': row['title'], 'year': row['year'], 'ids': {'tmdb': row['id']}}, kind)
                stamp = syncmap.normalize_ts(row['rated_at']) if row.get('rated_at') else None
                if item:
                    out.append(dict(item, rating=row['rating'], **({'rated_at': stamp} if stamp else {})))
        episodes = []
        if not anime_only:
            try:
                episodes = tmdbapi.read_rated_episodes() or []
            except RuntimeError as e:
                log.debug('tmdb: episode ratings not read ({})'.format(e))
                episodes = []
        by_show = {}
        for row in episodes:
            by_show.setdefault(row['show'], {}).setdefault(row['season'], []).append({'number': row['episode'], 'rating': row['rating']})
        for show, seasons in by_show.items():
            item = syncmap.media({'ids': {'tmdb': show}}, 'show')
            if item:
                shows.append(dict(item, seasons=[{'number': n, 'episodes': sorted(eps, key=lambda e: e['number'])}
                                                 for n, eps in sorted(seasons.items())]))
        out = {}
        if movies:
            out['movies'] = movies
        if shows:
            out['shows'] = shows
        return out

    # ------------------------------------------------------------------ sync: others -> TMDB (add-only)
    batch_size = 50                         # events per call: each one is a request, so a sync stays cancellable
    MINE_TTL = 600
    _mine = None
    _mine_at = 0.0
    _episodes_known = False

    def forget_cache(self):
        self._mine, self._mine_at = None, 0.0

    def _existing(self):
        """What is rated on TMDB already: {('movie', id) | ('show', id) | ('episode', show, season, number): rating}. Read once
        per sync (kept 10 minutes) so a rating is only added where there is none. Raises RuntimeError."""
        if self._mine is not None and time.time() - self._mine_at < self.MINE_TTL:
            return self._mine
        mine = {}
        for row in tmdbapi.read_rated('movie'):
            mine[('movie', row['id'])] = row['rating']
        for row in tmdbapi.read_rated('tv'):
            mine[('show', row['id'])] = row['rating']
        self._episodes_known = False
        try:
            episodes = tmdbapi.read_rated_episodes()
        except RuntimeError as e:
            log.debug('tmdb: episode ratings not readable ({})'.format(e))
            episodes = None
        if episodes is not None:
            self._episodes_known = True
            for row in episodes:
                mine[('episode', row['show'], row['season'], row['episode'])] = row['rating']
        self._mine, self._mine_at = mine, time.time()
        return mine

    def add_ratings(self, payload):
        """A rating is sent only where TMDB has none yet (an existing one is never changed). One request per rating: TMDB has
        no bulk call. An item TMDB does not know is reported as not found."""
        try:
            mine = self._existing()
        except RuntimeError as e:
            log.debug('tmdb: could not read the existing ratings ({}), nothing sent'.format(e))
            return net.Result(network_error=True)
        added, not_found = {'movies': 0, 'shows': 0, 'episodes': 0}, {'movies': [], 'shows': []}

        def send(bucket, item, kind, tmdb, value, season=None, episode=None):
            key = ('episode', tmdb, season, episode) if kind == 'episode' else (kind, tmdb)
            if key in mine:
                return None
            res = tmdbapi.rate(kind, tmdb, value, season, episode)
            status.report('tmdb', res)
            if res.ok:
                mine[key] = value
                added[kind + 's'] += 1
                return None
            if res.status == 404:
                not_found[bucket].append(item)
                return None
            return res

        for bucket, tv, kind in (('movies', 'movie', 'movie'), ('shows', 'tv', 'show')):
            for it in payload.get(bucket) or []:
                net.check_cancel()
                units = syncmap.count_events({bucket: [it]})
                tmdb = tmdbapi.tmdb_id(tv, it.get('ids'))
                if tmdb is None:
                    not_found[bucket].append(it)
                    net.sync_step(units)
                    continue
                if kind == 'show' and it.get('seasons'):
                    if not self._episodes_known:
                        log.debug('tmdb: episode ratings not sent (the existing ones cannot be read)')
                        net.sync_step(units)
                        continue
                    for season in it['seasons']:
                        for ep in season.get('episodes') or []:
                            net.check_cancel()
                            if ep.get('rating'):
                                failed = send(bucket, it, 'episode', tmdb, ep['rating'], season.get('number'), ep.get('number'))
                                if failed is not None:
                                    return failed
                            net.sync_step(1)
                    continue
                if it.get('rating'):
                    failed = send(bucket, it, kind, tmdb, it['rating'])
                    if failed is not None:
                        return failed
                net.sync_step(units)
        return net.Result(status=200, body={'added': added, 'not_found': not_found})


PROVIDER = TMDB()
