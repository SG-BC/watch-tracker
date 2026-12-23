"""Plex library rows <-> neutral (Simkl-shaped) payloads. Pure Python (no Kodi imports) so it is unit-tested.

Plex items are turned into Kodi-shaped rows (movieid / tvshowid / episodeid = the Plex ratingKey, playcount =
viewCount, userrating = userRating, uniqueid = the imdb/tmdb/tvdb Guids). That lets the Kodi code match and
decide on them unchanged: kodimap.KodiIndex finds items, kodimap.simkl_to_kodi decides what to add (watched
only where unwatched, a rating only where there is none). `actions` turns its updates into Plex calls.

Plex -> services: one watch per item across all servers (the same item on two servers counts once). Its date
is the newest real play from the servers' history; an item watched without any history entry (marked by hand,
or copied by Plex's own sync) gets the EARLIEST lastViewedAt, so a copy cannot make an old watch look new.
A rating: the most recently rated value wins."""
import calendar
import time

try:
    from . import kodimap, syncmap
except ImportError:          # imported as a top-level module by the unit tests
    import kodimap, syncmap

GUIDS = ('tmdb', 'imdb', 'tvdb')


def guid_ids(meta):
    """Plex `Guid` list ([{'id': 'imdb://tt0088763'}, ...]) -> {'imdb': 'tt0088763', 'tmdb': '105', ...}."""
    out = {}
    for g in (meta or {}).get('Guid') or []:
        value = str((g or {}).get('id') or '')
        if '://' in value:
            prov, rest = value.split('://', 1)
            if prov in GUIDS and rest:
                out[prov] = rest
    return out


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _epoch(value):
    n = _num(value)
    return int(n) if n > 0 else None


def iso(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch))


def to_epoch(value):
    """UTC ISO date -> epoch seconds, None when unusable."""
    ts = syncmap.normalize_ts(value)
    return calendar.timegm(time.strptime(ts, '%Y-%m-%dT%H:%M:%SZ')) if ts else None


def _tags(meta, key):
    return [str(t.get('tag')) for t in ((meta or {}).get(key) or []) if isinstance(t, dict) and t.get('tag')]


# ------------------------------------------------------------------------------ Plex rows -> Kodi-shaped rows
def _section(meta):
    sec = (meta or {}).get('librarySectionID')
    return str(sec) if sec is not None else None


def movie_row(m):
    return {'movieid': str(m.get('ratingKey')), 'title': m.get('title'), 'year': m.get('year'),
            'uniqueid': guid_ids(m), 'playcount': int(_num(m.get('viewCount'))), 'userrating': _num(m.get('userRating')),
            'lastviewed': _epoch(m.get('lastViewedAt')), 'lastrated': _epoch(m.get('lastRatedAt')),
            'genre': _tags(m, 'Genre'), 'country': _tags(m, 'Country'), 'section': _section(m)}


def show_row(s):
    return {'tvshowid': str(s.get('ratingKey')), 'title': s.get('title'), 'year': s.get('year'),
            'uniqueid': guid_ids(s), 'userrating': _num(s.get('userRating')), 'lastrated': _epoch(s.get('lastRatedAt')),
            'genre': _tags(s, 'Genre'), 'country': _tags(s, 'Country'), 'section': _section(s),
            'leaf_count': _int(s.get('leafCount')), 'viewed_leaf_count': _int(s.get('viewedLeafCount'))}


def episode_row(e):
    return {'episodeid': str(e.get('ratingKey')), 'tvshowid': str(e.get('grandparentRatingKey')),
            'season': _int(e.get('parentIndex')), 'episode': _int(e.get('index')),
            'playcount': int(_num(e.get('viewCount'))), 'userrating': _num(e.get('userRating')),
            'lastviewed': _epoch(e.get('lastViewedAt')), 'section': _section(e)}


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class PlexIndex(kodimap.KodiIndex):
    """Index of Plex items on ONE server: merges duplicate movie/show/episode copies across libraries
    while preserving every show copy so split-season TV libraries are never missed."""

    def __init__(self, movies, shows, episodes):
        self._movies, self._shows, self._episodes = {}, {}, {}
        self._show_copies = {}
        for row in movies:
            item = kodimap._item(row, 'movie')
            tokens = kodimap._tokens(item) if item else ()
            primary = next((self._movies[t] for t in tokens if t in self._movies), None)
            if primary is None:
                primary = dict(row)
            else:
                primary['playcount'] = max(primary.get('playcount') or 0, row.get('playcount') or 0)
                primary['userrating'] = max(primary.get('userrating') or 0, row.get('userrating') or 0)
            for t in tokens:
                self._movies.setdefault(t, primary)
        seen_shows = set()
        for row in shows:
            rk = row.get('tvshowid')
            if rk in seen_shows:
                continue
            seen_shows.add(rk)
            item = kodimap._item(row, 'show')
            tokens = kodimap._tokens(item) if item else ()
            primary = next((self._shows[t] for t in tokens if t in self._shows), None)
            if primary is None:
                primary = dict(row)
                self._show_copies[primary['tvshowid']] = [row]
            else:
                primary['userrating'] = max(primary.get('userrating') or 0, row.get('userrating') or 0)
                self._show_copies[primary['tvshowid']].append(row)
            for t in tokens:
                self._shows.setdefault(t, primary)
        for row in episodes:
            self._episodes.setdefault(row.get('tvshowid'), {})[(row.get('season'), row.get('episode'))] = row

    def show_copies(self, tvshowid):
        return self._show_copies.get(tvshowid, [])

    def episodes(self, tvshowid):
        copies = self._show_copies.get(tvshowid)
        if not copies or len(copies) == 1:
            return self._episodes.get(tvshowid, {})
        merged = {}
        for copy in copies:
            for pair, row in self._episodes.get(copy['tvshowid'], {}).items():
                cur = merged.get(pair)
                if cur is None:
                    merged[pair] = dict(row)
                else:
                    cur['playcount'] = max(cur.get('playcount') or 0, row.get('playcount') or 0)
                    cur['userrating'] = max(cur.get('userrating') or 0, row.get('userrating') or 0)
        return merged


class Library:
    """What was read from the chosen libraries of ONE server."""

    def __init__(self, name=''):
        self.name = name
        self.movies, self.shows, self.episodes = [], [], []
        self._movie_keys, self._show_keys, self._ep_keys = set(), set(), set()
        self.plays = {}                         # ratingKey -> newest viewedAt (epoch) from the history

    def add_movies(self, rows):
        for m in rows:
            if not isinstance(m, dict) or not m.get('ratingKey'):
                continue
            rk = str(m['ratingKey'])
            if rk not in self._movie_keys:
                self._movie_keys.add(rk)
                self.movies.append(movie_row(m))

    def add_shows(self, rows):
        for s in rows:
            if not isinstance(s, dict) or not s.get('ratingKey'):
                continue
            rk = str(s['ratingKey'])
            if rk not in self._show_keys:
                self._show_keys.add(rk)
                self.shows.append(show_row(s))

    def add_episodes(self, rows):
        for e in rows:
            if not isinstance(e, dict) or not e.get('ratingKey'):
                continue
            rk = str(e['ratingKey'])
            if rk not in self._ep_keys:
                self._ep_keys.add(rk)
                self.episodes.append(episode_row(e))

    def add_history(self, rows):
        for h in rows:
            if not isinstance(h, dict):
                continue
            key = str(h.get('ratingKey') or str(h.get('key') or '').rsplit('/', 1)[-1])
            when = _epoch(h.get('viewedAt'))
            if key and when and when > self.plays.get(key, 0):
                self.plays[key] = when

    def index(self):
        return PlexIndex(self.movies, self.shows, self.episodes)

    def empty(self):
        return not (self.movies or self.episodes)


# ------------------------------------------------------------------------------ services -> Plex
def actions(updates):
    """kodimap.simkl_to_kodi updates (run with dated=True) -> [('scrobble', key, None) | ('rate', key, (value, epoch))].
    Plex keeps no watch date, so `lastplayed` is dropped."""
    out, seen = [], set()
    for _method, p in updates:
        key = p.get('movieid') or p.get('episodeid') or p.get('tvshowid')
        if key is None:
            continue
        if p.get('playcount') and ('scrobble', key) not in seen:
            seen.add(('scrobble', key))
            out.append(('scrobble', key, None))
        if p.get('userrating') and ('rate', key) not in seen:
            seen.add(('rate', key))
            out.append(('rate', key, (p['userrating'], to_epoch(p.get('rated_at')))))
    return out


def plan_to_plex(rows, index, stats):
    """rows: [(kind, status, simkl row)]. -> deduplicated [('scrobble', key, None) | ('rate', key, (value, epoch))].
    Uses 1-call whole-show scrobble for unwatched single-copy completed shows; skips already-complete shows."""
    out = []
    scrobbled, rated, whole_shows, partial_scrobbled = set(), set(), set(), set()
    for kind, status, row in rows:
        if not isinstance(row, dict):
            continue
        if kind == 'movie':
            item = syncmap.media(row.get('movie'), 'movie')
            record = index.movie(item) if item else None
            if record is None:
                stats['not_in_kodi'] += 1
                continue
            key = record['movieid']
            if status == 'completed' and (record.get('playcount') or 0) == 0 and key not in scrobbled:
                scrobbled.add(key)
                out.append(('scrobble', key, None))
                stats['movies'] += 1
            rating = kodimap._rating(row.get('user_rating'))
            if rating and not record.get('userrating') and key not in rated:
                rated.add(key)
                out.append(('rate', key, (rating, to_epoch(row.get('user_rated_at')))))
                stats['ratings'] += 1
            continue

        item = syncmap.media(row.get('show') or row.get('anime'), 'show')
        record = index.show(item) if item else None
        if record is None:
            stats['not_in_kodi'] += 1
            continue
        show_rk = record['tvshowid']
        copies = index.show_copies(show_rk) if hasattr(index, 'show_copies') else [record]
        library = index.episodes(show_rk)
        if status == 'rated_episodes':
            for season in row.get('seasons') or []:
                for ep in season.get('episodes') or []:
                    e = library.get((season.get('number'), ep.get('number')))
                    rating = kodimap._rating(ep.get('rating'))
                    if e is not None and rating and not e.get('userrating') and e['episodeid'] not in rated:
                        rated.add(e['episodeid'])
                        out.append(('rate', e['episodeid'], (rating, to_epoch(ep.get('rated_at')))))
                        stats['episode_ratings'] += 1
            continue
        if status == 'completed':
            if show_rk not in whole_shows:
                all_watched = bool(copies) and all(
                    c.get('leaf_count') is not None and c.get('viewed_leaf_count') is not None
                    and c['viewed_leaf_count'] >= c['leaf_count']
                    for c in copies
                )
                if all_watched:
                    pass
                elif (len(copies) == 1 and show_rk not in partial_scrobbled
                      and (copies[0].get('leaf_count') or 0) > 0 and copies[0].get('viewed_leaf_count') == 0):
                    whole_shows.add(show_rk)
                    scrobbled.add(show_rk)
                    out.append(('scrobble', show_rk, None))
                    stats['episodes'] += copies[0]['leaf_count']
                else:
                    for e in library.values():
                        if (e.get('playcount') or 0) == 0 and e['episodeid'] not in scrobbled:
                            scrobbled.add(e['episodeid'])
                            out.append(('scrobble', e['episodeid'], None))
                            stats['episodes'] += 1
        elif status != 'rated' and show_rk not in whole_shows:
            listed = row.get('listed_means_watched')
            targets = []
            for season in row.get('seasons') or []:
                if listed and not season.get('episodes'):
                    targets += [e for (sn, _), e in library.items() if sn == season.get('number')]
                for ep in season.get('episodes') or []:
                    if ep.get('watched_at') or listed:
                        e = library.get((season.get('number'), ep.get('number')))
                        if e is not None:
                            targets.append(e)
            for e in targets:
                if (e.get('playcount') or 0) == 0 and e['episodeid'] not in scrobbled:
                    scrobbled.add(e['episodeid'])
                    partial_scrobbled.add(show_rk)
                    out.append(('scrobble', e['episodeid'], None))
                    stats['episodes'] += 1
        rating = kodimap._rating(row.get('user_rating'))
        if rating and not record.get('userrating') and show_rk not in rated:
            rated.add(show_rk)
            out.append(('rate', show_rk, (rating, to_epoch(row.get('user_rated_at')))))
            stats['ratings'] += 1
    return out


# ------------------------------------------------------------------------------ Plex -> services
class _Merge:
    """Items from several servers, merged when they share any id (or title + year)."""

    def __init__(self, combine):
        self.combine = combine
        self.entries = []                       # [item, extra, value]
        self._at = {}

    def add(self, item, extra, value):
        tokens = [(t, extra) for t in kodimap._tokens(item)]
        hit = next((self._at[t] for t in tokens if t in self._at), None)
        if hit is None:
            hit = len(self.entries)
            self.entries.append([dict(item, **({'ids': dict(item['ids'])} if item.get('ids') else {})), extra, value])
        else:
            entry = self.entries[hit]
            for k, v in (item.get('ids') or {}).items():
                entry[0].setdefault('ids', {}).setdefault(k, v)
            entry[2] = self.combine(entry[2], value)
        for t in tokens:
            self._at.setdefault(t, hit)


def _watch(a, b):
    """(newest history play, earliest lastViewedAt) of two copies of the same watch."""
    hist = max([x for x in (a[0], b[0]) if x] or [None])
    manual = min([x for x in (a[1], b[1]) if x] or [None])
    return hist, manual


def _newest_rating(a, b):
    return b if (b[1] or 0) > (a[1] or 0) else a


def _when(value):
    hist, manual = value
    return hist or manual


def plex_to_neutral(libraries, since, stats, anime_only=False):
    """Libraries of several servers -> (history, ratings) neutral payloads. `since` (UTC ISO): only watches and
    ratings newer than that (undated ones only on the first run). Episode ratings are counted as ignored
    (the services take movie and show ratings from a sync)."""
    def fresh(epoch):
        return since is None if epoch is None else (since is None or iso(epoch) > since)

    movies, episodes = _Merge(_watch), _Merge(_watch)
    rmovies, rshows = _Merge(_newest_rating), _Merge(_newest_rating)
    for lib in libraries:
        shows = {s['tvshowid']: s for s in lib.shows}
        keep_shows = ({s['tvshowid'] for s in lib.shows if syncmap.is_anime(s.get('genre'), s.get('country'), s.get('uniqueid'))}
                      if anime_only else None)
        for m in lib.movies:
            if anime_only and not syncmap.is_anime(m.get('genre'), m.get('country'), m.get('uniqueid')):
                continue
            if not (m['playcount'] or kodimap._rating(m['userrating'])):
                continue
            item = kodimap._item(m, 'movie')
            if item is None:
                stats['unmatched'] += 1
                continue
            if m['playcount'] > 0:
                movies.add(item, None, (lib.plays.get(m['movieid']), m.get('lastviewed')))
            rating = kodimap._rating(m['userrating'])
            if rating:
                rmovies.add(item, None, (rating, m.get('lastrated')))
        for s in lib.shows:
            if keep_shows is not None and s['tvshowid'] not in keep_shows:
                continue
            rating = kodimap._rating(s['userrating'])
            item = kodimap._item(s, 'show') if rating else None
            if item is not None:
                rshows.add(item, None, (rating, s.get('lastrated')))
        for e in lib.episodes:
            if keep_shows is not None and e['tvshowid'] not in keep_shows:
                continue
            if kodimap._rating(e['userrating']):
                stats['ignored'] += 1
            if e['playcount'] <= 0 or e['season'] is None or e['episode'] is None:
                continue
            show = shows.get(e['tvshowid'])
            item = kodimap._item(show, 'show') if show else None
            if item is None:
                stats['unmatched'] += 1
                continue
            episodes.add(item, (e['season'], e['episode']), (lib.plays.get(e['episodeid']), e.get('lastviewed')))

    history_movies = []
    for item, _, value in movies.entries:
        when = _when(value)
        if fresh(when):
            history_movies.append(dict(item, **({'watched_at': iso(when)} if when else {})))
            stats['movies'] += 1
            stats['dated' if when else 'undated'] += 1
    grouped = {}
    for item, (season, number), value in episodes.entries:
        when = _when(value)
        if not fresh(when):
            continue
        group = grouped.setdefault(syncmap.show_key(item), {'item': item, 'seasons': {}})
        group['seasons'].setdefault(season, {'number': season, 'episodes': []})['episodes'].append(
            dict({'number': number}, **({'watched_at': iso(when)} if when else {})))
        stats['episodes'] += 1
        stats['dated' if when else 'undated'] += 1
    history = {}
    if history_movies:
        history['movies'] = history_movies
    shows_out = [dict(g['item'], seasons=sorted(g['seasons'].values(), key=lambda s: s['number'])) for g in grouped.values()]
    if shows_out:
        history['shows'] = shows_out

    ratings = {}
    for key, merged in (('movies', rmovies), ('shows', rshows)):
        rows = []
        for item, _, (value, when) in merged.entries:
            if fresh(when):
                rows.append(dict(item, rating=value, **({'rated_at': iso(when)} if when else {})))
                stats['ratings'] += 1
        if rows:
            ratings[key] = rows
    return history, ratings
