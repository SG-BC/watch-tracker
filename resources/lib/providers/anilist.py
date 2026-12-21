"""AniList (anime only): progress and scores through the GraphQL API, sync reads and writes, manual edits.

AniList has no scrobbling. A watch is "progress = episode number" on the list entry (COMPLETED once it reaches the
episode count), a rating is a score. It cannot look anything up by imdb / tvdb / tmdb id, and one AniList entry is
one season (or movie), so only the FIRST season of a show is written, and only when the item is matched by
an AniList / MAL id or by an exact title AND year. Everything unsure is skipped; nothing is ever lowered or
overwritten except by the manual editor. Login: the user pastes the token AniList shows (auth pin page).
Rate limit: 90 requests a minute (30 while the API is degraded), so calls are paced."""
import calendar
import threading
import time

from .. import cache, cfg, log, net, parsing, status, syncmap, ui
from .base import Provider

MIN_INTERVAL = 1.1
MAX_RETRY_WAIT = 90
LOOKUP_BATCH = 50
WRITE_BATCH = 8
SAVE_FIELDS = (('mediaId', 'Int'), ('status', 'MediaListStatus'), ('progress', 'Int'),
               ('scoreRaw', 'Int'), ('startedAt', 'FuzzyDateInput'), ('completedAt', 'FuzzyDateInput'))
_pace_lock = threading.Lock()
_last_call = [0.0]
_adapt_interval = [0.0]

SHOW_FORMATS = ('TV', 'TV_SHORT', 'ONA')

Q_ENTRY = 'query($id:Int){Media(id:$id,type:ANIME){id episodes format mediaListEntry{id status progress score(format:POINT_100) repeat}}}'
Q_MAL = 'query($mal:Int){Media(idMal:$mal,type:ANIME){id}}'
Q_MEDIA_IDS = 'query($ids:[Int]){Page(perPage:50){media(id_in:$ids,type:ANIME){id idMal episodes format mediaListEntry{id status progress score(format:POINT_100) repeat}}}}'
Q_MAL_IDS = 'query($mals:[Int]){Page(perPage:50){media(idMal_in:$mals,type:ANIME){id idMal episodes format mediaListEntry{id status progress score(format:POINT_100) repeat}}}}'
Q_SEARCH = ('query($s:String){Page(perPage:10){media(search:$s,type:ANIME,isAdult:false){id idMal format seasonYear '
            'startDate{year} episodes title{romaji english native} synonyms}}}')
Q_VIEWER = 'query{Viewer{id name}}'
Q_LIST = ('query($userId:Int!){MediaListCollection(type:ANIME,userId:$userId){lists{entries{id status progress '
          'score(format:POINT_100) completedAt{year month day} media{id idMal format episodes startDate{year} seasonYear '
          'title{romaji english}}}}}}')
M_SAVE = ('mutation($mediaId:Int,$status:MediaListStatus,$progress:Int,$scoreRaw:Int,$startedAt:FuzzyDateInput,'
          '$completedAt:FuzzyDateInput){SaveMediaListEntry(mediaId:$mediaId,status:$status,progress:$progress,'
          'scoreRaw:$scoreRaw,startedAt:$startedAt,completedAt:$completedAt){id status progress}}')
M_DELETE = 'mutation($id:Int){DeleteMediaListEntry(id:$id){deleted}}'


def _pace():
    with _pace_lock:
        interval = max(MIN_INTERVAL, _adapt_interval[0]) if MIN_INTERVAL > 0 else 0.0
        wait = _last_call[0] + interval - time.time()
        if wait > 0:
            net.sleep(wait)
        _last_call[0] = time.time()


def _update_pace(headers):
    """Adapt pacing to AniList's advertised per-minute limit (e.g. 30/min while degraded -> ~2.1 s)."""
    try:
        limit = int((headers or {}).get('x-ratelimit-limit') or 0)
    except (TypeError, ValueError):
        return
    if limit > 0:
        _adapt_interval[0] = 60.0 / limit + 0.1


def _retry_wait(res):
    """Seconds to wait after a 429, using Retry-After or X-RateLimit-Reset, clamped to MAX_RETRY_WAIT."""
    headers = res.headers or {}
    if headers.get('retry-after'):
        try:
            return max(1, min(MAX_RETRY_WAIT, int(headers['retry-after'])))
        except (TypeError, ValueError):
            pass
    if headers.get('x-ratelimit-reset'):
        try:
            delta = int(float(headers['x-ratelimit-reset']) - time.time()) + 1
            if delta > 0:
                return max(1, min(MAX_RETRY_WAIT, delta))
        except (TypeError, ValueError):
            pass
    return max(1, min(MAX_RETRY_WAIT, int(res.retry_after or 60)))


def _epoch(when):
    """Epoch seconds or an ISO string -> epoch seconds (None when unusable)."""
    if isinstance(when, (int, float)):
        return float(when)
    ts = syncmap.normalize_ts(when)
    return calendar.timegm(time.strptime(ts, '%Y-%m-%dT%H:%M:%SZ')) if ts else None


def _fuzzy(when):
    epoch = _epoch(when)
    if epoch is None:
        return None
    t = time.localtime(epoch)
    return {'year': t.tm_year, 'month': t.tm_mon, 'day': t.tm_mday}


def _stamp_from_fuzzy(date):
    if date and date.get('year') and date.get('month') and date.get('day'):
        return '{:04d}-{:02d}-{:02d}T12:00:00Z'.format(date['year'], date['month'], date['day'])
    return None


class AniList(Provider):
    name = 'anilist'
    label = 'AniList'
    batch_size = 25             # one item = two paced requests; keep a sync batch short and cancellable
    scrobbles_start = False

    def enabled(self):
        if not cfg.get_bool('anilist_enabled', False):
            return False
        if not self.logged_in():
            ui.notify_once('anilist-login', 'AniList: log in from the add-on settings')
            return False
        return True

    # ------------------------------------------------------------------ http
    def _before_call(self):
        _pace()

    def _gql(self, query, variables=None):
        for attempt in (1, 2):
            res = self._call_authed('POST', '', json_data={'query': query, 'variables': variables or {}})
            _update_pace(res.headers)
            errors = res.body.get('errors') if isinstance(res.body, dict) else None
            if res.ok and errors:                       # HTTP 200 can still carry errors
                res.status = int((errors[0] or {}).get('status') or 400)
                log.debug('anilist error: {}'.format(str((errors[0] or {}).get('message'))[:120]))
            if res.status == 429 and attempt == 1 and net.sync_active():
                wait = _retry_wait(res)
                log.debug('anilist rate limit: waiting {}s before retry'.format(wait))
                net.sleep(wait, on_tick=lambda sec: net.sync_note('AniList rate limit: waiting {}s...'.format(sec)))
                continue
            return res
        return res

    @staticmethod
    def _data(res):
        return (res.body.get('data') or {}) if res.ok and isinstance(res.body, dict) else {}

    # ------------------------------------------------------------------ account
    def fetch_username(self):
        viewer = self._data(self._gql(Q_VIEWER)).get('Viewer') or {}
        return str(viewer.get('name') or '')

    def check(self):
        if self.account.access_token() is None:
            status.set_status(self.name, False)
            return
        if not self.account.username():
            name = self.fetch_username()
            if name:
                self.account.set_username(name)
        status.set_status(self.name, True)

    # ------------------------------------------------------------------ matching
    @staticmethod
    def _usable(ref_or_item):
        ids = ref_or_item.get('ids') or {}
        return bool(ids.get('anilist') or ids.get('mal') or (ref_or_item.get('title') and ref_or_item.get('year')))

    def accepts(self, ref):
        if ref['kind'] != 'movie' and ref.get('season') not in (None, 1):
            return False                    # an AniList entry is one season; only the first can be matched safely
        genres = ref.get('genres')
        if genres and not syncmap.is_anime(genres, ref.get('country'), ref.get('ids')):
            return False
        return self._usable(ref)

    def _resolve_mal(self, mal_id):
        key = 'anilist|mal|{}'.format(mal_id)
        hit = cache.get(key)
        if hit is None:
            res = self._gql(Q_MAL, {'mal': int(mal_id)})
            if res.status == 404:
                hit = {}
            elif not res.ok:
                return None, res
            else:
                found = (self._data(res).get('Media') or {}).get('id')
                hit = {'id': found} if found else {}
            cache.put(key, hit)
        return (int(hit['id']) if hit.get('id') else None), None

    def _resolve(self, kind, title, year, ids, check_anime=False, native=None):
        """-> (AniList media id or None, error Result or None). Never caches or swallows HTTP/rate-limit errors."""
        ids = ids or {}
        if ids.get('anilist'):
            return int(ids['anilist']), None
        if ids.get('mal'):
            found, err = self._resolve_mal(ids['mal'])
            if found or err is not None:
                return found, err
        has_ext = any(ids.get(k) for k in ('imdb', 'tmdb', 'tvdb'))
        verdict = None
        if has_ext:
            from . import simkl as simkl_mod
            info = simkl_mod.PROVIDER.resolve_info(kind, ids)
            bridged = info.get('ids') or {}
            if bridged.get('anilist'):
                return int(bridged['anilist']), None
            if bridged.get('mal'):
                found, err = self._resolve_mal(bridged['mal'])
                if found or err is not None:
                    return found, err
            if info.get('anime') is False:
                log.debug('anilist: non-anime confirmed by simkl -> skipped')
                return None, None
            verdict = info.get('anime')
        if check_anime and verdict is None:
            from . import mdblist as mdblist_mod, wetrakr as wetrakr_mod
            checks = []
            if has_ext:
                checks.append(('mdblist', lambda: mdblist_mod.PROVIDER.resolve_info(kind, ids)))
            wt_id = (native or {}).get('wetrakr')
            if has_ext or wt_id:
                checks.append(('wetrakr', lambda: wetrakr_mod.PROVIDER.resolve_info(kind, ids, native_id=wt_id)))
            for src_name, fetch in checks:
                info = fetch()
                bridged = info.get('ids') or {}
                if bridged.get('anilist'):
                    return int(bridged['anilist']), None
                if bridged.get('mal'):
                    found, err = self._resolve_mal(bridged['mal'])
                    if found or err is not None:
                        return found, err
                if info.get('anime') is False:
                    log.debug('anilist: non-anime confirmed by {} -> skipped'.format(src_name))
                    return None, None
                if info.get('anime') is True:
                    verdict = True
                    break
        if not (title and year):
            return None, None
        key = 'anilist|{}|{}|{}'.format(kind, parsing.normalize(title), year)
        hit = cache.get(key)
        if hit is None:
            res = self._gql(Q_SEARCH, {'s': title})
            if not res.ok:
                return None, res
            hit = {}
            wanted = parsing.normalize(title)
            for m in (self._data(res).get('Page') or {}).get('media') or []:
                if (m.get('format') == 'MOVIE') != (kind == 'movie') or (kind != 'movie' and m.get('format') not in SHOW_FORMATS):
                    continue
                t = m.get('title') or {}
                names = {parsing.normalize(n) for n in [t.get('romaji'), t.get('english'), t.get('native')] + (m.get('synonyms') or []) if n}
                begun = (m.get('startDate') or {}).get('year') or m.get('seasonYear')
                if wanted in names and begun == year:
                    hit = {'id': m['id']}
                    break
            cache.put(key, hit)
            log.debug('anilist title search {} "{}" ({}) -> {}'.format(kind, title, year, hit or 'no match'))
        return (int(hit['id']) if hit.get('id') else None), None

    def media_id(self, kind, title, year, ids):
        """AniList media id, or None when the item cannot be matched safely."""
        return self._resolve(kind, title, year, ids)[0]

    # ------------------------------------------------------------------ writing one entry
    @staticmethod
    def _plan_vars(media, progress=None, when=None, score=None):
        """Compute SaveMediaListEntry variables and updated entry state without any HTTP call.
        -> (variables_or_None, updated_entry_dict)."""
        cur = media.get('mediaListEntry') or {}
        total = media.get('episodes') or (1 if media.get('format') == 'MOVIE' else None)
        variables = {'mediaId': media['id']}
        changed = False
        new_cur = dict(cur)
        if progress is not None:
            target = (total or 1) if progress == 'all' else int(progress)
            new = max(cur.get('progress') or 0, target)
            if total:
                new = min(new, total)
            status_now = cur.get('status')
            if total and new >= total:
                want = 'COMPLETED'
            elif status_now in (None, 'PLANNING', 'PAUSED', 'DROPPED'):
                want = 'CURRENT'
            else:
                want = status_now
            if new != (cur.get('progress') or 0) or want != status_now:
                variables.update(progress=new, status=want)
                new_cur['progress'] = new
                new_cur['status'] = want
                changed = True
                if want == 'COMPLETED' and status_now != 'COMPLETED' and _fuzzy(when):
                    variables['completedAt'] = _fuzzy(when)
                if not cur and _fuzzy(when):
                    variables['startedAt'] = _fuzzy(when)
        if score is not None and score != cur.get('score'):
            variables['scoreRaw'] = score
            new_cur['score'] = score
            changed = True
        return (variables, new_cur) if changed else (None, cur)

    def _apply(self, media_id, progress=None, when=None, score=None):
        """Raise progress (never lower it) / set a score. progress 'all' = the whole season. -> net.Result."""
        res = self._gql(Q_ENTRY, {'id': media_id})
        media = self._data(res).get('Media')
        if not media:
            return res if not res.ok else net.Result(status=404, body={})
        variables, _ = self._plan_vars(media, progress=progress, when=when, score=score)
        if not variables:
            return net.Result(status=200, body={})
        return self._gql(M_SAVE, variables)

    # ------------------------------------------------------------------ live tracking (no scrobbling)
    def start(self, ref, progress, position=None, duration=None):
        return net.Result(status=200, body={})

    def _watched(self, ref, when):
        kind = 'movie' if ref['kind'] == 'movie' else 'show'
        media_id, err = self._resolve(kind, ref.get('title'), ref.get('year'), ref.get('ids'),
                                      check_anime=not ref.get('genres'), native=ref.get('native'))
        if err is not None:
            return err
        if media_id is None:
            log.debug('anilist: no safe match for this item -> not written')
            return self._skipped()
        return self._apply(media_id, 1 if kind == 'movie' else ref['episode'], when)

    @staticmethod
    def _skipped():
        res = net.Result(status=200, body={})
        res.note = 'no match'
        return res

    def stop(self, ref, progress, position=None, duration=None, when=None):
        if progress < 80:
            return net.Result(status=200, body={})
        return self._watched(ref, when or time.time())

    def mark_watched(self, ref, when):
        return self._watched(ref, when)

    # ------------------------------------------------------------------ ratings (movies and shows; AniList converts to the user's scale)
    def rating_supported(self, kind):
        return kind in ('movie', 'show')

    def rate(self, ref, value, when=None):
        kind = 'movie' if ref['kind'] == 'movie' else 'show'
        media_id, err = self._resolve(kind, ref.get('title'), ref.get('year'), ref.get('ids'),
                                      check_anime=not ref.get('genres'), native=ref.get('native'))
        if err is not None:
            return err
        if media_id is None:
            return self._skipped()
        return self._apply(media_id, score=int(value) * 10)

    # ------------------------------------------------------------------ sync / manual writes (neutral payloads in)
    def _each(self, payload, fn):
        """Run fn(kind, item, media_id) for every matched item; -> a Result with Simkl-style counts."""
        added, not_found = {'movies': 0, 'shows': 0}, {'movies': [], 'shows': []}
        for key, kind in (('movies', 'movie'), ('shows', 'show')):
            for it in payload.get(key) or []:
                net.check_cancel()
                units = syncmap.count_events({key: [it]})
                media_id, err = self._resolve(kind, it.get('title'), it.get('year'), it.get('ids'))
                if err is not None:
                    return err
                if media_id is None:
                    not_found[key].append(it)
                    net.sync_step(units)
                    continue
                res = fn(kind, it, media_id)
                if res is not None and not res.ok:
                    return res
                added[key] += 1
                net.sync_step(units)
        return net.Result(status=200, body={'added': added, 'not_found': {k: v for k, v in not_found.items() if v}})

    @staticmethod
    def _first_season(item):
        """-> (highest episode watched in season 1, its date) or ('all', date) for a whole show / season 1 marker."""
        seasons = item.get('seasons') or []
        if not seasons:
            return 'all', item.get('watched_at')
        for season in seasons:
            if season.get('number') != 1:
                continue
            eps = season.get('episodes') or []
            if not eps:
                return 'all', season.get('watched_at')
            top = max(eps, key=lambda e: e.get('number') or 0)
            return top.get('number'), top.get('watched_at')
        return None, None

    def add_history(self, payload):
        def one(kind, it, media_id):
            if kind == 'movie':
                return self._apply(media_id, 1, it.get('watched_at'))
            progress, when = self._first_season(it)
            return self._apply(media_id, progress, when) if progress else None

        return self._each(payload, one)

    def add_ratings(self, payload):
        def one(kind, it, media_id):
            return self._apply(media_id, score=int(it['rating']) * 10) if it.get('rating') else None

        return self._each(payload, one)

    def _entry_id(self, media_id):
        media = self._data(self._gql(Q_ENTRY, {'id': media_id})).get('Media') or {}
        entry = media.get('mediaListEntry') or {}
        return entry.get('id'), entry.get('progress') or 0

    def remove_history(self, payload):
        """Un-watch: a movie / whole season 1 deletes the list entry (that also drops its score, as the editor
        wants); single episodes only lower the progress (to the episode before the lowest one removed)."""
        def one(kind, it, media_id):
            entry_id, progress = self._entry_id(media_id)
            if not entry_id:
                return None
            lowest = None
            if kind == 'show':
                for season in it.get('seasons') or []:
                    if season.get('number') == 1 and season.get('episodes'):
                        lowest = min(e.get('number') or 0 for e in season['episodes'])
            if lowest is None or lowest <= 1:
                return self._gql(M_DELETE, {'id': entry_id})
            if progress >= lowest:
                return self._gql(M_SAVE, {'mediaId': media_id, 'progress': lowest - 1, 'status': 'CURRENT'})
            return None

        return self._each(payload, one)

    def remove_ratings(self, payload):
        def one(kind, it, media_id):
            return self._gql(M_SAVE, {'mediaId': media_id, 'scoreRaw': 0})

        return self._each(payload, one)

    # ------------------------------------------------------------------ batched manual sync writes
    def _fetch_collection(self):
        """Prefetch the user's anime list -> (media_meta, mal_map, err_Result_or_None)."""
        vres = self._gql(Q_VIEWER)
        if not vres.ok:
            return None, None, vres
        viewer = self._data(vres).get('Viewer') or {}
        if not viewer.get('id'):
            return {}, {}, None
        res = self._gql(Q_LIST, {'userId': viewer['id']})
        if not res.ok:
            return None, None, res
        media_meta, mal_map = {}, {}
        for group in (self._data(res).get('MediaListCollection') or {}).get('lists') or []:
            for entry in group.get('entries') or []:
                media = entry.get('media') or {}
                mid = media.get('id')
                if not mid:
                    continue
                mid = int(mid)
                media_meta[mid] = {
                    'id': mid,
                    'episodes': media.get('episodes'),
                    'format': media.get('format'),
                    'mediaListEntry': {
                        'id': entry.get('id'),
                        'status': entry.get('status'),
                        'progress': entry.get('progress') or 0,
                        'score': entry.get('score') or 0,
                    },
                }
                if media.get('idMal'):
                    mal_id = int(media['idMal'])
                    mal_map[mal_id] = mid
                    if cache.get('anilist|mal|{}'.format(mal_id)) is None:
                        cache.put('anilist|mal|{}'.format(mal_id), {'id': mid})
        return media_meta, mal_map, None

    def _batch_lookup_mal(self, mal_ids, media_meta, mal_map):
        """Resolve up to LOOKUP_BATCH MAL ids per request -> error Result or None."""
        unique = list(dict.fromkeys(mal_ids))
        for i in range(0, len(unique), LOOKUP_BATCH):
            net.check_cancel()
            chunk = unique[i:i + LOOKUP_BATCH]
            res = self._gql(Q_MAL_IDS, {'mals': chunk})
            if not res.ok:
                return res
            page = self._data(res).get('Page')
            seen_mal = set()
            for m in (page or {}).get('media') or []:
                if not isinstance(m, dict) or not m.get('id'):
                    continue
                mid = int(m['id'])
                media_meta[mid] = m
                if m.get('idMal'):
                    mal = int(m['idMal'])
                    mal_map[mal] = mid
                    seen_mal.add(mal)
                    cache.put('anilist|mal|{}'.format(mal), {'id': mid})
            if page is not None:
                for mal in chunk:
                    if mal not in seen_mal and cache.get('anilist|mal|{}'.format(mal)) is None:
                        cache.put('anilist|mal|{}'.format(mal), {})
        return None

    def _batch_lookup_ids(self, media_ids, media_meta):
        """Fetch metadata and current list entries for up to LOOKUP_BATCH AniList ids per request -> error Result or None."""
        unique = [mid for mid in dict.fromkeys(media_ids) if mid not in media_meta]
        for i in range(0, len(unique), LOOKUP_BATCH):
            net.check_cancel()
            chunk = unique[i:i + LOOKUP_BATCH]
            res = self._gql(Q_MEDIA_IDS, {'ids': chunk})
            if not res.ok:
                return res
            for m in (self._data(res).get('Page') or {}).get('media') or []:
                if isinstance(m, dict) and m.get('id'):
                    media_meta[int(m['id'])] = m
        return None

    def _save_batch(self, items):
        """Send [(key, variables), ...] in one aliased GraphQL mutation (falling back to single writes on partial error).
        -> (Result, None) for whole-batch result/fatal error, or (None, (added_counts, failed_count))."""
        if len(items) == 1:
            return self._gql(M_SAVE, items[0][1]), None
        params, calls, flat = [], [], {}
        for i, (_, var) in enumerate(items):
            args = []
            for field, gql_type in SAVE_FIELDS:
                if var.get(field) is not None:
                    vname = '{}_{}'.format(field, i)
                    params.append('${}:{}'.format(vname, gql_type))
                    args.append('{}:${}'.format(field, vname))
                    flat[vname] = var[field]
            calls.append('e{}:SaveMediaListEntry({}){{id status progress}}'.format(i, ','.join(args)))
        query = 'mutation({}){{{}}}'.format(','.join(params), ' '.join(calls))
        res = self._gql(query, flat)
        if res.ok or res.status == 429 or res.auth_error or res.network_error:
            return res, None
        added, failed = {'movies': 0, 'shows': 0}, 0
        for key, var in items:
            net.check_cancel()
            r = self._gql(M_SAVE, var)
            if r.status == 429 or r.auth_error or r.network_error:
                return r, None
            if r.ok:
                added[key] += 1
            else:
                failed += 1
        return None, (added, failed)

    def sync_push(self, history, ratings, totals, unmatched, ui, base):
        """Sync history + ratings to AniList in batched lookups and aliased writes."""
        from .. import sync

        def _raise(res):
            if res.status == 429:
                raise sync.SyncError('AniList request limit reached. Run the sync again later; it resumes where it stopped.')
            if res.auth_error:
                raise sync.SyncError('AniList login is missing or expired. Log in again in the settings.')
            if res.network_error:
                raise sync.SyncError('Network problem while talking to AniList. Run the sync again; it resumes where it stopped.')
            raise sync.SyncError('AniList refused the data ({}). See the debug log.'.format(net.summarize(res)))

        merged, by_key = [], {}
        for key, kind in (('movies', 'movie'), ('shows', 'show')):
            for it in (history or {}).get(key) or []:
                if kind == 'movie':
                    prog, when = 1, it.get('watched_at')
                else:
                    prog, when = self._first_season(it)
                if not prog:
                    continue
                uk = (kind, syncmap.show_key(it))
                entry = by_key.get(uk)
                if entry is None:
                    entry = {'key': key, 'kind': kind, 'item': dict(it), 'progress': prog, 'when': when, 'score': None}
                    by_key[uk] = entry
                    merged.append(entry)
        for key, kind in (('movies', 'movie'), ('shows', 'show')):
            for it in (ratings or {}).get(key) or []:
                score = int(it['rating']) * 10 if it.get('rating') else None
                if not score:
                    continue
                uk = (kind, syncmap.show_key(it))
                entry = by_key.get(uk)
                if entry is None:
                    entry = {'key': key, 'kind': kind, 'item': dict(it), 'progress': None, 'when': None, 'score': score}
                    by_key[uk] = entry
                    merged.append(entry)
                else:
                    entry['score'] = score
                    if it.get('ids'):
                        entry['item']['ids'] = dict(it['ids'], **(entry['item'].get('ids') or {}))
        if not merged:
            return

        ctx = net.sync_ctx()
        if ctx is not None:
            ctx.update(base, 'Reading your AniList list...')
        media_meta, mal_map, err = self._fetch_collection()
        if err is not None:
            _raise(err)

        mal_needed = []
        for entry in merged:
            ids = entry['item'].get('ids') or {}
            if not ids.get('anilist') and ids.get('mal') and str(ids['mal']).isdigit():
                mal = int(ids['mal'])
                if mal not in mal_map and cache.get('anilist|mal|{}'.format(mal)) is None:
                    mal_needed.append(mal)
        if mal_needed:
            err = self._batch_lookup_mal(mal_needed, media_meta, mal_map)
            if err is not None:
                _raise(err)

        resolved = []
        total_items = len(merged)
        for i, entry in enumerate(merged, 1):
            net.check_cancel()
            if ctx is not None:
                ctx.update(base + 5 + int(20 * i / total_items),
                           'Matching on AniList: {:,} / {:,}'.format(i, total_items))
            it = entry['item']
            ids = it.get('ids') or {}
            mid, err = None, None
            if ids.get('anilist'):
                mid = int(ids['anilist'])
            elif ids.get('mal') and str(ids['mal']).isdigit() and int(ids['mal']) in mal_map:
                mid = mal_map[int(ids['mal'])]
            else:
                mid, err = self._resolve(entry['kind'], it.get('title'), it.get('year'), ids)
            if err is not None:
                _raise(err)
            if mid is None:
                totals['not_found'] += 1
                label = sync._label(it)
                if len(unmatched) < 30:
                    unmatched.append(label)
                    log.debug('not matched on AniList ({}): {}'.format(entry['key'], label))
                continue
            entry['media_id'] = int(mid)
            resolved.append(entry)

        missing_ids = [e['media_id'] for e in resolved if e['media_id'] not in media_meta]
        if missing_ids:
            err = self._batch_lookup_ids(missing_ids, media_meta)
            if err is not None:
                _raise(err)

        to_write = []
        for entry in resolved:
            net.check_cancel()
            mid = entry['media_id']
            media = media_meta.get(mid)
            if media is None:
                res = self._gql(Q_ENTRY, {'id': mid})
                if res.status == 404:
                    totals['not_found'] += 1
                    label = sync._label(entry['item'])
                    if len(unmatched) < 30:
                        unmatched.append(label)
                        log.debug('not matched on AniList ({}): {}'.format(entry['key'], label))
                    continue
                if not res.ok:
                    _raise(res)
                media = self._data(res).get('Media')
                if not media:
                    totals['not_found'] += 1
                    continue
                media_meta[mid] = media
            variables, updated = self._plan_vars(media, progress=entry['progress'], when=entry['when'], score=entry['score'])
            if variables:
                media['mediaListEntry'] = updated
                to_write.append((entry['key'], variables))
            else:
                totals['added_' + entry['key']] += 1

        if not to_write:
            return
        chunks = [to_write[i:i + WRITE_BATCH] for i in range(0, len(to_write), WRITE_BATCH)]
        if ctx is not None:
            ctx.set_push(base + 25, max(1, 100 - (base + 25)), len(to_write), 'Sending to AniList')
        done = 0
        for idx, chunk in enumerate(chunks, 1):
            net.check_cancel()
            if ctx is not None:
                ctx.set_batch(idx, len(chunks))
            res, fb = self._save_batch(chunk)
            if res is not None:
                if not res.ok:
                    _raise(res)
                for k, _ in chunk:
                    totals['added_' + k] += 1
            else:
                added_map, fail_n = fb
                for k, n in added_map.items():
                    totals['added_' + k] += n
                totals['failed'] += fail_n
            done += len(chunk)
            if ctx is not None:
                ctx.advance_to(done)

    # ------------------------------------------------------------------ sync reads (AniList -> others)
    def read_all(self):
        """Your anime list -> (history, ratings) neutral payloads. First season only; titles + year + anilist/mal ids.
        Raises RuntimeError when AniList cannot be read."""
        viewer = self._data(self._gql(Q_VIEWER)).get('Viewer') or {}
        if not viewer.get('id'):
            raise RuntimeError('AniList did not answer')
        res = self._gql(Q_LIST, {'userId': viewer['id']})
        if not res.ok:
            raise RuntimeError('AniList answered {}'.format(res.status))
        movies_h, shows_h, movies_r, shows_r, seen = [], [], [], [], set()
        for group in (self._data(res).get('MediaListCollection') or {}).get('lists') or []:
            for entry in group.get('entries') or []:
                media = entry.get('media') or {}
                if not media.get('id') or media['id'] in seen:
                    continue
                seen.add(media['id'])
                title = (media.get('title') or {}).get('english') or (media.get('title') or {}).get('romaji')
                ids = {'anilist': media['id']}
                if media.get('idMal'):
                    ids['mal'] = media['idMal']
                is_movie = media.get('format') == 'MOVIE'
                item = syncmap.media({'title': title, 'year': (media.get('startDate') or {}).get('year') or media.get('seasonYear'),
                                      'ids': ids}, 'movie' if is_movie else 'show')
                if not item or media.get('format') not in (('MOVIE',) + SHOW_FORMATS):
                    continue
                done = _stamp_from_fuzzy(entry.get('completedAt'))
                progress = entry.get('progress') or 0
                if is_movie and (entry.get('status') in ('COMPLETED', 'REPEATING') or progress >= 1):
                    movies_h.append(dict(item, **({'watched_at': done} if done else {})))
                elif not is_movie and progress > 0:
                    shows_h.append(dict(item, seasons=[{'number': 1, 'episodes': [
                        dict({'number': n}, **({'watched_at': done} if done and entry.get('status') == 'COMPLETED' else {}))
                        for n in range(1, progress + 1)]}]))
                if entry.get('score'):
                    rating = max(1, min(10, syncmap.round_half_up(entry['score'] / 10.0)))
                    (movies_r if is_movie else shows_r).append(dict(item, rating=rating))
        history = {k: v for k, v in (('movies', movies_h), ('shows', shows_h)) if v}
        ratings = {k: v for k, v in (('movies', movies_r), ('shows', shows_r)) if v}
        return history, ratings


PROVIDER = AniList()
