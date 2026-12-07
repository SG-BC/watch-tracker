"""TMDB (ratings only): the calls, the login, and the id lookup. providers/tmdb.py builds the provider on top of it.

* The user's own TMDB "API Read Access Token" (from a free developer app; it reaches the add-on from a phone, see
  tmdbpair.py, and is kept in the profile as tmdb_app.json) is the Bearer token of every v3 call and of the login calls;
  the v4 account reads use the user's access token instead. Nothing of TMDB's is built into the add-on.
* Login: POST /4/auth/request_token -> the user approves it on themoviedb.org (a QR code) -> POST /4/auth/access_token
  (user access token + account id) -> POST /3/authentication/session/convert/4 (a v3 session, which writing a rating
  needs) -> GET /3/account?session_id=... (the v3 id of the account and the name; undocumented, so only kept when it
  answers).
* Never logs tokens, session ids or approval addresses: only the method, the path and the status.
"""
import json
import math
import os
import threading
import time

from . import auth, cache, cfg, log, net, parsing, syncmap

BASE = 'https://api.themoviedb.org'
APPROVE_PAGE = 'https://www.themoviedb.org/auth/access?request_token={}'
APPROVE_SHORT = 'themoviedb.org'
REQUEST_LIFETIME = 900                  # unused request tokens expire after 15 minutes
MIN_INTERVAL = 0.12                     # about 8 calls a second; TMDB's own upper limit is far above that
_pace_lock = threading.Lock()
_last_call = [0.0]


def _pace():
    with _pace_lock:
        wait = _last_call[0] + MIN_INTERVAL - time.time()
        if wait > 0:
            net.sleep(wait)
        _last_call[0] = time.time()


APP_FILE = 'tmdb_app.json'


def _app_path():
    return os.path.join(cfg.profile_dir(), APP_FILE)


def app_token():
    """The user's own TMDB API Read Access Token, or '' when it was not sent yet."""
    try:
        with open(_app_path(), encoding='utf-8') as f:
            return str(json.load(f).get('read_token') or '').strip()
    except (OSError, ValueError, AttributeError):
        return ''


def save_app_token(token):
    path = _app_path()
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'read_token': token}, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def forget_app_token():
    try:
        os.remove(_app_path())
    except OSError:
        pass


def configured():
    return bool(app_token())


def check_token(token):
    """Does TMDB accept this token? -> True / False / None (TMDB could not be reached)."""
    res = net.request('GET', BASE + '/3/authentication',
                      headers={'User-Agent': auth.user_agent(), 'Accept': 'application/json', 'Authorization': 'Bearer ' + token})
    log.debug('tmdb GET /3/authentication -> {}'.format(net.summarize(res)))
    if res.network_error:
        return None
    return bool(res.ok and isinstance(res.body, dict) and res.body.get('success'))


def account():
    return auth.get('tmdb')


def request(version, method, path, params=None, json_data=None, user=False, session=False):
    """One call to TMDB. version 3 or 4. user=True sends the user's access token (v4 account reads), else the add-on's
    own token. session=True adds the v3 session id. Paced; waits once when TMDB asks to slow down."""
    stored = account().load()
    token = stored.get('access_token') if user else app_token()
    if not token:
        return net.Result(auth_error=True)
    query = dict(params or {})
    if session:
        if not stored.get('session_id'):
            return net.Result(auth_error=True)
        query['session_id'] = stored['session_id']
    headers = {'User-Agent': auth.user_agent(), 'Authorization': 'Bearer ' + token, 'Accept': 'application/json',
               'Content-Type': 'application/json;charset=utf-8'}
    url = '{}/{}{}'.format(BASE, version, path)
    for attempt in (1, 2):
        _pace()
        res = net.request(method, url, params=query or None, json_data=json_data, headers=headers)
        if res.status == 429 and attempt == 1:
            net.sleep(min(30, res.retry_after or 2))
            continue
        break
    log.debug('tmdb {} /{}{} -> {}'.format(method, version, path, net.summarize(res)))
    return res


# ------------------------------------------------------------------------------ login
def start_login():
    """Step 1 -> {'request_token', 'page' (the address to approve it at), 'expires_in'}; raises auth.LoginError."""
    if not configured():
        raise auth.LoginError('no TMDB app token yet')
    res = request(4, 'POST', '/auth/request_token', json_data={'redirect_to': 'https://www.themoviedb.org/'})
    token = res.body.get('request_token') if res.ok else None
    if not token:
        if res.status == 401:
            raise auth.LoginError('TMDB did not accept your token. Remove it in the settings and send it again.')
        log.debug('tmdb request token failed: {}'.format(net.summarize(res)))
        raise auth.LoginError('TMDB did not answer. Please try again.')
    return {'request_token': token, 'page': APPROVE_PAGE.format(token), 'expires_in': REQUEST_LIFETIME}


def poll_login(session):
    """One poll after the user was sent to approve. -> 'ok' (everything stored), 'pending' or 'error'.

    Until the token is approved TMDB answers with an error status, so every non-success counts as pending; the caller's
    deadline ends the wait."""
    res = request(4, 'POST', '/auth/access_token', json_data={'request_token': session['request_token']})
    if not (res.ok and res.body.get('access_token')):
        return 'pending'
    return _finish(res.body)


def _finish(body):
    token = body['access_token']
    conv = request(3, 'POST', '/authentication/session/convert/4', json_data={'access_token': token})
    session_id = conv.body.get('session_id') if conv.ok else None
    if not session_id:
        log.warning('tmdb: could not make a v3 session ({})'.format(net.summarize(conv)))
        return 'error'
    data = {'access_token': token, 'refresh_token': None, 'scope': '', 'expires_at': None, 'username': '',
            'account_id': str(body.get('account_id') or ''), 'session_id': session_id, 'v3_id': None}
    account()._save(data)
    info = request(3, 'GET', '/account', session=True)         # undocumented without an id: kept only when it answers
    if info.ok:
        data['v3_id'] = info.body.get('id')
        data['username'] = str(info.body.get('username') or info.body.get('name') or '')
        account()._save(data)
    else:
        log.debug('tmdb: account details not available ({})'.format(net.summarize(info)))
    return 'ok'


def username():
    info = request(3, 'GET', '/account', session=True)
    return str(info.body.get('username') or info.body.get('name') or '') if info.ok else ''


def revoke():
    """Log out on TMDB's side too (best effort; the local files are removed by the caller)."""
    data = account().load()
    if data.get('access_token'):
        request(4, 'DELETE', '/auth/access_token', json_data={'access_token': data['access_token']})
    if data.get('session_id'):
        request(3, 'DELETE', '/authentication/session', json_data={'session_id': data['session_id']})


# ------------------------------------------------------------------------------ ids
def tmdb_id(kind, ids):
    """TMDB id of a movie (kind 'movie') or a show (kind 'tv'): the one we know, else a lookup of the imdb / tvdb id
    (cached). None when it cannot be found."""
    ids = ids or {}
    if ids.get('tmdb'):
        return int(ids['tmdb'])
    for key, source in (('imdb', 'imdb_id'), ('tvdb', 'tvdb_id')):
        value = ids.get(key)
        if not value or (kind == 'movie' and key == 'tvdb'):
            continue
        cache_key = 'tmdb|find|{}|{}|{}'.format(kind, key, value)
        hit = cache.get(cache_key)
        if hit is None:
            res = request(3, 'GET', '/find/{}'.format(value), params={'external_source': source})
            if not res.ok:
                return None                                    # not cached: it may work next time
            rows = res.body.get('movie_results' if kind == 'movie' else 'tv_results') or []
            hit = {'id': rows[0]['id']} if rows and rows[0].get('id') else {}
            cache.put(cache_key, hit)
        if hit.get('id'):
            return int(hit['id'])
    return None


def external_imdb_id(kind, tmdb, season=None, episode=None):
    """IMDb id ('tt...') for a TMDB movie, show or episode (cached). None when TMDB is not configured or unknown."""
    if not tmdb or not configured():
        return None
    if kind == 'movie':
        path, ckey = '/movie/{}/external_ids'.format(tmdb), 'tmdb|ext|movie|{}'.format(tmdb)
    elif kind == 'show':
        path, ckey = '/tv/{}/external_ids'.format(tmdb), 'tmdb|ext|tv|{}'.format(tmdb)
    elif kind == 'episode' and season is not None and episode is not None:
        path = '/tv/{}/season/{}/episode/{}/external_ids'.format(tmdb, season, episode)
        ckey = 'tmdb|ext|ep|{}|{}|{}'.format(tmdb, season, episode)
    else:
        return None
    hit = cache.get(ckey)
    if hit is None:
        res = request(3, 'GET', path)
        if not res.ok:
            return None
        val = str(res.body.get('imdb_id') or '').strip()
        hit = {'imdb': val} if val.startswith('tt') and val[2:].isdigit() else {}
        cache.put(ckey, hit)
    return hit.get('imdb') or None


ANIMATION_GENRE = 16
ANIME_LANGS = frozenset({'ja', 'zh', 'ko'})


def is_anime_row(row):
    """True when a TMDB movie/show row has Animation genre (16) and East Asian country or language (or neither)."""
    if ANIMATION_GENRE not in (row.get('genre_ids') or ()):
        return False
    country = row.get('country') or ()
    lang = str(row.get('lang') or '').lower()
    if country and syncmap.is_anime(['animation'], country):
        return True
    if lang:
        return lang in ANIME_LANGS
    return not country


def search_anime_id(kind, title, year):
    """Search TMDB for an anime movie ('movie') or show ('tv') by exact normalized title + year + Animation genre (16).
    Cached on disk; returns int TMDB id or None."""
    if not (title and year):
        return None
    ckey = 'tmdb|anime|{}|{}|{}'.format(kind, parsing.normalize(title), year)
    hit = cache.get(ckey)
    if hit is None:
        params = {'query': title, 'year' if kind == 'movie' else 'first_air_date_year': year}
        res = request(3, 'GET', '/search/' + kind, params=params)
        if not res.ok:
            return None
        wanted = parsing.normalize(title)
        hit = {}
        for r in res.body.get('results') or []:
            if not isinstance(r, dict) or not r.get('id'):
                continue
            if ANIMATION_GENRE not in (r.get('genre_ids') or ()):
                continue
            date = str(r.get('release_date' if kind == 'movie' else 'first_air_date') or '')[:4]
            if not date.isdigit() or int(date) != int(year):
                continue
            names = {parsing.normalize(n) for n in (r.get('title'), r.get('original_title'), r.get('name'), r.get('original_name')) if n}
            if wanted in names:
                hit = {'id': int(r['id'])}
                break
        cache.put(ckey, hit)
        log.debug('tmdb anime search {} "{}" ({}) -> {}'.format(kind, title, year, hit or 'no match'))
    return int(hit['id']) if hit.get('id') else None
def rating_path(kind, tmdb, season=None, episode=None):
    if kind == 'movie':
        return '/movie/{}/rating'.format(tmdb)
    if kind == 'show':
        return '/tv/{}/rating'.format(tmdb)
    return '/tv/{}/season/{}/episode/{}/rating'.format(tmdb, season, episode)


def rate(kind, tmdb, value, season=None, episode=None):
    return request(3, 'POST', rating_path(kind, tmdb, season, episode), json_data={'value': float(value)}, session=True)


def unrate(kind, tmdb, season=None, episode=None):
    return request(3, 'DELETE', rating_path(kind, tmdb, season, episode), session=True)


# ------------------------------------------------------------------------------ the user's rated lists (for the sync)
MAX_PAGES = 1000


def v3_id():
    """The v3 id of the account (the v3 lists need it): kept at login, else asked now. None when TMDB does not tell."""
    stored = account().load()
    if stored.get('v3_id'):
        return int(stored['v3_id'])
    info = request(3, 'GET', '/account', session=True)
    if info.ok and info.body.get('id'):
        stored['v3_id'] = info.body['id']
        account()._save(stored)
        return int(info.body['id'])
    return None


def _all(version, path, user=False, session=False):
    """Every row of a paged list (20 a page). Raises RuntimeError when TMDB stops answering."""
    rows, page, total = [], 1, 1
    while page <= total and page <= MAX_PAGES:
        net.check_cancel()
        res = request(version, 'GET', path, params={'page': page}, user=user, session=session)
        if not res.ok or not isinstance(res.body.get('results'), list):
            raise RuntimeError('TMDB answered {}'.format(net.summarize(res)))
        rows += res.body['results']
        total = int(res.body.get('total_pages') or 1)
        if total > 1:
            net.sync_note('Reading TMDB: page {} of {}...'.format(page, total))
        page += 1
    return rows


def _score(value):
    """A TMDB rating (half steps) as a whole number 1-10, half up: 8.5 -> 9, 7.5 -> 8, 0.5 -> 1."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return max(1, min(10, int(math.floor(number + 0.5)))) if number > 0 else None


def read_rated(kind):
    """The user's ratings of 'movie' or 'tv' -> [{'id', 'title', 'year', 'rating', 'rated_at'}]. The v4 list carries the date of
    each rating; when it does not answer the v3 list is used (no dates). Raises RuntimeError."""
    stored = account().load()
    rows = None
    if stored.get('account_id'):
        try:
            rows = _all(4, '/account/{}/{}/rated'.format(stored['account_id'], kind), user=True)
        except RuntimeError as e:
            log.debug('tmdb: the v4 {} ratings are not available ({}), using v3'.format(kind, e))
    if rows is None:
        vid = v3_id()
        if vid is None:
            raise RuntimeError('TMDB would not tell which account this is; log in again')
        rows = _all(3, '/account/{}/rated/{}'.format(vid, 'movies' if kind == 'movie' else 'tv'), session=True)
    out = []
    for row in rows:
        mine = row.get('account_rating') if isinstance(row.get('account_rating'), dict) else {}
        score = _score(mine.get('value', row.get('rating')))
        if score is None or not row.get('id'):
            continue
        year = str(row.get('release_date') or row.get('first_air_date') or '')[:4]
        out.append({'id': int(row['id']), 'title': row.get('title') or row.get('name') or '',
                    'year': int(year) if year.isdigit() else None, 'rating': score, 'rated_at': mine.get('created_at'),
                    'genre_ids': row.get('genre_ids') or [], 'lang': str(row.get('original_language') or '').lower(),
                    'country': row.get('origin_country') or []})
    return out


def read_rated_episodes():
    """The user's episode ratings -> [{'show', 'season', 'episode', 'rating'}] (v3 only: no dates). None when the account id is
    unknown. Raises RuntimeError."""
    vid = v3_id()
    if vid is None:
        log.debug('tmdb: episode ratings skipped (no v3 account id)')
        return None
    out = []
    for row in _all(3, '/account/{}/rated/tv/episodes'.format(vid), session=True):
        score = _score(row.get('rating'))
        if score is None or not row.get('show_id') or row.get('season_number') is None or row.get('episode_number') is None:
            continue
        out.append({'show': int(row['show_id']), 'season': int(row['season_number']), 'episode': int(row['episode_number']),
                    'rating': score})
    return out
