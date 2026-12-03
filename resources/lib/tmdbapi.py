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
import os
import threading
import time

from . import auth, cache, cfg, log, net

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
            time.sleep(wait)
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
            time.sleep(min(30, res.retry_after or 2))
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


# ------------------------------------------------------------------------------ ratings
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
