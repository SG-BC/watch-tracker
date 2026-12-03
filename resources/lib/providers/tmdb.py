"""TMDB: ratings only. TMDB keeps no watch history, so nothing is scrobbled or marked watched there. The rating prompt after
a movie or episode, the editor (Edit recent items) and the rating sync use it like any other service.

Ratings go out as whole numbers 1-10 (TMDB itself allows half steps). TMDB ignores a date on a new rating, so a rating is
dated when it is saved. A rating needs the TMDB id of the movie or show: the one the item carries, else TMDB's own lookup of
its imdb / tvdb id (tmdbapi.tmdb_id)."""
from .. import cfg, log, net, status, tmdbapi, ui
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


PROVIDER = TMDB()
