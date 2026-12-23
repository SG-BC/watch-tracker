"""plex.tv sign-in, the account's server list, and calls to Plex Media Servers.

* Sign-in: plex.tv's PIN flow (legacy tokens): POST /api/v2/pins -> the user enters the short code at plex.tv/link ->
  poll GET /api/v2/pins/{id} until `authToken` is set. The token is kept in the profile folder (plex_auth.json, through
  auth.Account like every other service), never in settings or code.
* X-Plex-Client-Identifier is "an opaque identifier unique to the client": a UUID made once per install
  (plex_client.json). Nothing is registered with Plex.
* Each server has its own token and connections (GET clients.plex.tv/api/v2/resources). No test request is made:
  the address tried first is the one that worked last time (plex_connections.json), else local, then remote, then
  relay ("bandwidth on relay connections is limited"); the first real request moves on to the next address when
  one does not answer.
* Every server keeps its own watch state, ratings and history, so each chosen server is read and written by itself.
* Reads are paged (X-Plex-Container-Start / -Size), paced, and back off; a server that keeps failing is skipped.
Never logs addresses or tokens: log lines name the server and the path only (and go through redact anyway)."""
import json
import os
import queue
import threading
import time
import uuid

from . import auth, cfg, log, net, services_config

PLEX_TV = 'https://plex.tv'
CLIENTS = 'https://clients.plex.tv'
LINK_PAGE = 'https://plex.tv/link'
LIBRARY = 'com.plexapp.plugins.library'
PAGE = 500                 # rows per page; halved (down to MIN_PAGE) when a page times out
MIN_PAGE = 25
PACE = 0.5                 # seconds between two requests to the same server
TIMEOUT = 20
TRY_TIMEOUT = 5             # an address never seen to answer, while another one is left to try
KINDS = ('movie', 'show')  # library types we sync

NONE_CHOSEN = 'Choose Plex servers and libraries in the settings first (Accounts > Plex).'


_conn_lock = threading.Lock()
_global_lock = threading.Lock()
_no_global = set()


def global_blocked(server_id):
    with _global_lock:
        return bool(server_id and server_id in _no_global)


def mark_no_global(server_id):
    if server_id:
        with _global_lock:
            _no_global.add(server_id)


def clear_global_cache():
    with _global_lock:
        _no_global.clear()


class ServerDown(Exception):
    pass


# ------------------------------------------------------------------------------ identity + headers
def _profile(name):
    return os.path.join(cfg.profile_dir(), name)


def _load(name):
    try:
        with open(_profile(name), 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _store(name, data):
    try:
        with open(_profile(name), 'w', encoding='utf-8') as f:
            json.dump(data, f)
    except OSError as e:
        log.warning('could not save {}: {}'.format(name, e))


def client_id():
    data = _load('plex_client.json')
    if not data.get('id'):
        data['id'] = str(uuid.uuid4())
        _store('plex_client.json', data)
    return data['id']


def headers(token=None):
    h = {'Accept': 'application/json', 'User-Agent': auth.user_agent(),
         'X-Plex-Client-Identifier': client_id(), 'X-Plex-Product': services_config.SERVICES['plex']['product'],
         'X-Plex-Version': cfg.version() or '1.0.0', 'X-Plex-Platform': 'Kodi', 'X-Plex-Device-Name': 'Kodi'}
    if token:
        h['X-Plex-Token'] = token
    return h


# ------------------------------------------------------------------------------ plex.tv account
def account():
    return auth.get('plex')


def logged_in():
    return account().is_logged_in()


def _token():
    return account().access_token()


def start_pin():
    """-> {'id', 'code', 'expires_in'}. Raises auth.LoginError."""
    res = net.request('POST', PLEX_TV + '/api/v2/pins', headers=headers())
    if res.ok and res.body.get('id') and res.body.get('code'):
        return {'id': res.body['id'], 'code': res.body['code'], 'expires_in': int(res.body.get('expiresIn') or 900)}
    raise auth.LoginError('Plex did not return a login code ({}).'.format(net.summarize(res)))


def poll_pin(pin):
    """One poll: 'ok' | 'pending' | 'expired' | 'error'."""
    res = net.request('GET', '{}/api/v2/pins/{}'.format(PLEX_TV, pin['id']), headers=headers())
    token = res.body.get('authToken') if res.ok else None
    if token:
        account()._save({'access_token': token, 'refresh_token': None, 'scope': '', 'expires_at': None, 'username': ''})
        return 'ok'
    if res.ok or res.network_error:
        return 'pending'
    if res.status in (404, 410):
        return 'expired'
    log.warning('plex login poll: {}'.format(net.summarize(res)))
    return 'error'


def fetch_username():
    token = _token()
    if not token:
        return ''
    res = net.request('GET', PLEX_TV + '/api/v2/user', headers=headers(token))
    log.debug('plex GET /api/v2/user -> {}'.format(net.summarize(res)))
    name = (res.body.get('username') or res.body.get('title') or '') if res.ok else ''
    if name:
        account().set_username(name)
    return name


def check():
    """Status row: Connected as @username / Disconnected."""
    from . import status
    if not logged_in():
        status.set_status('plex', False)
        return
    res = net.request('GET', PLEX_TV + '/api/v2/user', headers=headers(_token()))
    if res.ok:
        name = res.body.get('username') or res.body.get('title')
        if name:
            account().set_username(name)
        status.set_status('plex', True)
    elif res.auth_error or res.network_error:
        status.set_status('plex', False)


def logout():
    account().logout()


def servers():
    """Every Plex Media Server the account can reach -> [{'id','name','owned','token','connections'}], or None."""
    token = _token()
    if not token:
        return None
    res = net.request('GET', CLIENTS + '/api/v2/resources', params={'includeHttps': 1, 'includeRelay': 1},
                      headers=headers(token))
    log.debug('plex GET /api/v2/resources -> {}'.format(net.summarize(res)))
    if not res.ok or not isinstance(res.raw, list):
        return None
    out = []
    for r in res.raw:
        if not isinstance(r, dict) or 'server' not in str(r.get('provides') or ''):
            continue
        out.append({'id': r.get('clientIdentifier'), 'name': r.get('name') or 'Plex server',
                    'owned': bool(r.get('owned')), 'token': r.get('accessToken') or token,
                    'connections': [c for c in (r.get('connections') or []) if isinstance(c, dict) and c.get('uri')]})
    return out


# ------------------------------------------------------------------------------ the user's choice
def chosen():
    """-> {'servers': [{'id','name','libraries': [{'key','title','type'}]}]}"""
    data = _load('plex_libraries.json')
    data['servers'] = [s for s in (data.get('servers') or []) if isinstance(s, dict) and s.get('libraries')]
    return data


def save_choice(server_list):
    data = chosen()
    data['servers'] = server_list
    _store('plex_libraries.json', data)


def ready():
    """None when Plex can be used, else the reason."""
    if not logged_in():
        return 'Log in to Plex in the settings first.'
    if not chosen()['servers']:
        return NONE_CHOSEN
    return None


# ------------------------------------------------------------------------------ one server
def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class Server:
    def __init__(self, info):
        self.id, self.name, self.owned = info.get('id'), info.get('name') or 'Plex server', info.get('owned', False)
        self.token, self.connections = info.get('token'), info.get('connections') or []
        self.uri, self.kept, self._uris, self._relay, self._proven, self._dead = None, None, [], set(), False, False
        self._last = 0.0

    @staticmethod
    def _rank(c):
        return 0 if c.get('local') and not c.get('relay') else (2 if c.get('relay') else 1)

    def connect(self):
        """Choose the address to try first, without sending anything: the one that worked last time, else local, then
        remote, then relay. -> False when the server lists no address. An address that does not answer shows on the first
        real request, which moves on to the next one (see call)."""
        uris, relay = [], set()
        for c in sorted(self.connections, key=self._rank):
            u = c['uri'].rstrip('/')
            if u not in uris:
                uris.append(u)
                if c.get('relay'):
                    relay.add(u)
        kept = _load('plex_connections.json').get(self.id)
        if kept in uris:
            uris.remove(kept)
            uris.insert(0, kept)
        self.kept = kept if kept in uris else None
        self._uris, self._relay, self._proven, self._dead = uris, relay, False, False
        self.uri = uris[0] if uris else None
        return bool(uris)

    def describe(self):
        return '{} - {}'.format(self.name, 'owned' if self.owned else 'shared')

    def _remember(self):
        with _conn_lock:
            saved = _load('plex_connections.json')
            if self.id and saved.get(self.id) != self.uri:
                saved[self.id] = self.uri
                _store('plex_connections.json', saved)

    def _send_uri(self, uri, method, path, params, headers_, timeout):
        res = net.request(method, uri + path, params=params, headers=headers_, timeout=timeout)
        if res.status == 429:                                   # asked too much: wait once, then try again
            net.sleep(min(30, res.retry_after or 5))
            res = net.request(method, uri + path, params=params, headers=headers_, timeout=timeout)
        return res

    def _probe_parallel(self, uris, path, params, headers_, timeout, cancel=None):
        """Probe multiple GET candidate URIs concurrently; return the first non-network-error (uri, res)."""
        q = queue.Queue()

        def worker(uri):
            try:
                res = self._send_uri(uri, 'GET', path, params, headers_, timeout)
            except Exception:
                res = net.Result(network_error=True)
            q.put((uri, res))

        for uri in uris:
            threading.Thread(target=worker, args=(uri,), daemon=True).start()
        seen = 0
        while seen < len(uris):
            if cancel and cancel():
                raise net.Cancelled()
            if net.sync_active():
                net.check_cancel()
            try:
                uri, res = q.get(timeout=0.1)
            except queue.Empty:
                continue
            seen += 1
            if not res.network_error:
                return uri, res
        return None, net.Result(network_error=True)

    def _pace(self):
        wait = PACE - (time.time() - self._last)
        if wait > 0:
            net.sleep(wait)
        self._last = time.time()

    def call(self, method, path, params=None, start=None, size=None, cancel=None, on_status=None):
        if cancel and cancel():
            raise net.Cancelled()
        if not self.uri:
            raise ServerDown('{}: not connected'.format(self.name))
        if self._dead:
            raise ServerDown('{}: no answer'.format(self.name))
        h = headers(self.token)
        if start is not None:
            h['X-Plex-Container-Start'], h['X-Plex-Container-Size'] = str(start), str(size)
        self._pace()
        res = None
        if self._proven:
            res = self._send_uri(self.uri, method, path, params, h, TIMEOUT)
        else:
            remaining = list(self._uris)
            if self.kept and self.uri == self.kept:
                first_timeout = TRY_TIMEOUT if len(self._uris) > 1 else TIMEOUT
                res = self._send_uri(self.kept, method, path, params, h, first_timeout)
                if res.network_error and len(self._uris) > 1:
                    log.debug('plex {}: no answer, trying another address'.format(self.name))
                    remaining = [u for u in self._uris if u != self.kept]
                    res = None
            if res is None:
                if method == 'GET' and len(remaining) > 1:
                    direct = [u for u in remaining if u not in self._relay]
                    relays = [u for u in remaining if u in self._relay]
                    if direct:
                        if len(direct) > 1:
                            log.debug('plex {}: trying {} addresses in parallel'.format(self.name, len(direct)))
                            if on_status:
                                on_status('finding a working address')
                            uri, res = self._probe_parallel(direct, path, params, h, TRY_TIMEOUT, cancel=cancel)
                        else:
                            if cancel and cancel():
                                raise net.Cancelled()
                            uri = direct[0]
                            res = self._send_uri(uri, method, path, params, h, TRY_TIMEOUT if relays else TIMEOUT)
                        if not res.network_error:
                            self.uri = uri
                    if (res is None or res.network_error) and relays:
                        if cancel and cancel():
                            raise net.Cancelled()
                        log.debug('plex {}: no direct answer, trying relay'.format(self.name))
                        if on_status:
                            on_status('trying relay connection')
                        if len(relays) > 1:
                            uri, res = self._probe_parallel(relays, path, params, h, TIMEOUT, cancel=cancel)
                        else:
                            uri = relays[0]
                            res = self._send_uri(uri, method, path, params, h, TIMEOUT)
                        if not res.network_error:
                            self.uri = uri
                    if res is None:
                        res = net.Result(network_error=True)
                else:
                    for idx, uri in enumerate(remaining):
                        if cancel and cancel():
                            raise net.Cancelled()
                        self.uri = uri
                        guess = idx < len(remaining) - 1 and uri != self.kept
                        res = self._send_uri(uri, method, path, params, h, TRY_TIMEOUT if guess else TIMEOUT)
                        if not res.network_error:
                            break
                        if idx < len(remaining) - 1:
                            log.debug('plex {}: no answer, trying another address'.format(self.name))
                    if res is None:
                        res = net.Result(network_error=True)
        if res.network_error:
            self._dead = not self._proven                                        # every address tried: skip this server
        elif not self._proven:
            self._proven = True
            self._remember()
        log.debug('plex {} {} {} -> {}'.format(self.name, method, path, 'network error' if res.network_error else res.status))
        return res

    def pages(self, path, params=None, label=None, base=None, span=0):
        """Yield every row of a paged list (Metadata or Directory). Raises ServerDown."""
        start, size, page_no = 0, PAGE, 0
        ctx = net.sync_ctx()
        prefix = 'Plex ({} / {})'.format(self.name, label) if label else 'Plex ({})'.format(self.name)
        while True:
            net.check_cancel()
            res = self.call('GET', path, params, start, size)
            if res.network_error or (res.status or 0) >= 500:  # slow or struggling: a smaller page, once
                size = max(MIN_PAGE, size // 2)
                res = self.call('GET', path, params, start, size)
            if not res.ok:
                raise ServerDown('{}: {}'.format(self.name, 'no answer' if res.network_error else 'HTTP {}'.format(res.status)))
            mc = res.body.get('MediaContainer') or {}
            rows = mc.get('Metadata') or mc.get('Directory') or []
            for row in rows:
                yield row
            start += len(rows)
            page_no += 1
            total = _int(res.headers.get('x-plex-container-total-size'))
            if total is None:
                total = _int(mc.get('totalSize'))
            if ctx is not None and (rows or total):
                if total:
                    pages_total = max(page_no, -(-total // max(1, size)))
                    suffix = ' (page {}/{})'.format(page_no, pages_total) if pages_total > 1 else ''
                    text = '{}: {:,} / {:,} items{}'.format(prefix, min(start, total), total, suffix)
                    if base is not None and span > 0:
                        ctx.update(base + int(span * min(1.0, start / float(total))), text)
                    else:
                        ctx.note(text)
                else:
                    text = '{}: {:,} items (page {})'.format(prefix, start, page_no)
                    if base is not None:
                        ctx.update(base, text)
                    else:
                        ctx.note(text)
            if not rows or (total is not None and start >= total) or (total is None and len(rows) < size):
                return

    def global_pages(self, params, allowed_keys, label=None, base=None, span=0):
        """Read GET /library/all in pages, keeping rows in allowed_keys.
        Returns None when the server refuses or lacks /library/all so callers can fall back to sections."""
        if global_blocked(self.id):
            return None
        start, size, page_no, out = 0, PAGE, 0, []
        ctx = net.sync_ctx()
        prefix = 'Plex ({} / {})'.format(self.name, label) if label else 'Plex ({})'.format(self.name)
        while True:
            net.check_cancel()
            res = self.call('GET', '/library/all', params, start, size)
            if res.network_error or (res.status or 0) >= 500:  # slow or struggling: a smaller page, once
                size = max(MIN_PAGE, size // 2)
                res = self.call('GET', '/library/all', params, start, size)
            if not res.ok:
                if not res.network_error and start == 0 and (res.status or 0) < 500:
                    mark_no_global(self.id)
                    log.debug('plex {}: /library/all unavailable (HTTP {}), using chosen libraries'.format(
                        self.name, res.status))
                    return None
                raise ServerDown('{}: {}'.format(self.name, 'no answer' if res.network_error else 'HTTP {}'.format(res.status)))
            mc = res.body.get('MediaContainer') or {}
            rows = mc.get('Metadata') or mc.get('Directory') or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                sec = row.get('librarySectionID')
                if sec is None or str(sec) in allowed_keys:
                    out.append(row)
            start += len(rows)
            page_no += 1
            total = _int(res.headers.get('x-plex-container-total-size'))
            if total is None:
                total = _int(mc.get('totalSize'))
            if ctx is not None and (rows or total):
                if total:
                    pages_total = max(page_no, -(-total // max(1, size)))
                    suffix = ' (page {}/{})'.format(page_no, pages_total) if pages_total > 1 else ''
                    text = '{}: {:,} / {:,} items{}'.format(prefix, min(start, total), total, suffix)
                    if base is not None and span > 0:
                        ctx.update(base + int(span * min(1.0, start / float(total))), text)
                    else:
                        ctx.note(text)
                else:
                    text = '{}: {:,} items (page {})'.format(prefix, start, page_no)
                    if base is not None:
                        ctx.update(base, text)
                    else:
                        ctx.note(text)
            if not rows or (total is not None and start >= total) or (total is None and len(rows) < size):
                return out

    def metadata(self, keys, params=None, batch=50):
        """Fetch GET /library/metadata/{id1,id2,...} in batches.
        Returns None when the server rejects the batch request so callers can fall back cleanly."""
        unique = list(dict.fromkeys(str(k) for k in keys if k is not None and str(k)))
        if not unique:
            return []
        out = []
        for i in range(0, len(unique), batch):
            net.check_cancel()
            chunk = unique[i:i + batch]
            res = self.call('GET', '/library/metadata/' + ','.join(chunk), params)
            if res.network_error:
                raise ServerDown('{}: no answer'.format(self.name))
            if not res.ok:
                return None
            rows = (res.body.get('MediaContainer') or {}).get('Metadata') or []
            out.extend(r for r in rows if isinstance(r, dict))
        return out

    def sections(self, cancel=None, on_status=None):
        """Movie and show libraries -> [{'key','title','type'}]. Raises ServerDown."""
        res = self.call('GET', '/library/sections', cancel=cancel, on_status=on_status)
        if not res.ok:
            raise ServerDown('{}: {}'.format(self.name, 'no answer' if res.network_error else 'HTTP {}'.format(res.status)))
        rows = (res.body.get('MediaContainer') or {}).get('Directory') or []
        return [{'key': str(d.get('key')), 'title': d.get('title') or '?', 'type': d.get('type')}
                for d in rows if isinstance(d, dict) and d.get('type') in KINDS]

    # ---- writes
    def scrobble(self, key):
        return self.call('PUT', '/:/scrobble', {'identifier': LIBRARY, 'key': key})

    def unscrobble(self, key):
        return self.call('PUT', '/:/unscrobble', {'identifier': LIBRARY, 'key': key})

    def rate(self, key, value, rated_at=None):
        params = {'identifier': LIBRARY, 'key': key, 'rating': value}
        if rated_at and rated_at < time.time():                # a future ratedAt is refused (400)
            params['ratedAt'] = int(rated_at)
        return self.call('PUT', '/:/rate', params)


def connect_chosen(ui=None):
    """-> ([(Server, [library, ...])], [(name, reason)]): the chosen servers, and the ones skipped because they are no
    longer in the account. Nothing is sent to a server here: one that does not answer shows on its first real request."""
    choice = chosen()['servers']
    known = {s['id']: s for s in (servers() or [])}
    if not known and choice:
        return [], [(c.get('name') or 'Plex', 'plex.tv did not answer') for c in choice]
    ready_, skipped = [], []
    for c in choice:
        info = known.get(c.get('id'))
        if info is None:
            skipped.append((c.get('name') or 'Plex', 'no longer in your Plex account'))
            continue
        server = Server(info)
        if not server.connect():
            skipped.append((server.name, 'no address'))
            continue
        ready_.append((server, c['libraries']))
    return ready_, skipped
