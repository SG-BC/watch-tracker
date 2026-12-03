"""A small pairing page on the home network: the user hands the add-on their own TMDB "API Read Access Token" from a phone.

Typing a 200-character token with a remote control is hopeless, so the add-on serves one page while the login screen is open.
The TV shows a QR code (the page address with the pairing code in it) and the code itself; the phone pastes the token.

* Only the device's home-network address is used, never a public server: the token goes from the phone to the Kodi device and
  to TMDB, nowhere else. The page is plain HTTP, so on the home network the token travels unencrypted.
* The page needs the pairing code, allows 5 wrong codes, closes after 10 minutes or as soon as a token is accepted.
* The token is checked with TMDB before it is kept. Neither the token, the code nor the address is ever logged.
"""
import hmac
import html
import re
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = 8765                     # tried first; a free port is used when it is busy
MAX_ATTEMPTS = 5
MAX_BODY = 8192
LIFETIME = 600                  # seconds
ACTIVE = None                   # the pairing that is open right now (the tests reach the page through it)
_TOKEN = re.compile(r'^[A-Za-z0-9._-]{40,4096}$')


class PairingError(Exception):
    pass


def lan_address():
    """This device's IPv4 address on the home network, or None when there is none."""
    candidates = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('10.255.255.255', 1))                    # nothing is sent: it only picks the outgoing interface
            candidates.append(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    try:
        candidates.append(socket.gethostbyname(socket.gethostname()))
    except OSError:
        pass
    return next((ip for ip in candidates if ip and not ip.startswith('127.') and ip != '0.0.0.0'), None)


_STYLE = ('body{font-family:sans-serif;max-width:34em;margin:1em auto;padding:0 1em;line-height:1.4}'
          'textarea,input{width:100%;box-sizing:border-box;font-size:1em;padding:.5em;margin:.3em 0 1em}'
          'button{font-size:1.1em;padding:.6em 1.2em}.ok{color:#0a7d2c}.err{color:#b3261e}')


def _html(body):
    return ('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Watch Tracker: TMDB</title><style>{}</style></head><body><h2>Watch Tracker: TMDB</h2>{}</body></html>'
            ).format(_STYLE, body).encode('utf-8')


def form_page(code='', message='', ok=False):
    note = '<p class="{}"><b>{}</b></p>'.format('ok' if ok else 'err', html.escape(message)) if message else ''
    return _html(note + (
        '<p>To rate on TMDB you need <b>your own free developer app</b>. If you do not have one yet: log in at themoviedb.org, '
        'open <i>Settings &gt; API</i> and create an app (a name, a website and a short description are enough; it is '
        'free for personal use).</p>'
        '<p>Copy its <b>API Read Access Token</b> (the long one that starts with <i>eyJ</i>, not the shorter API Key), '
        'paste it below and press Send.</p>'
        '<form method="post" action="/pair"><label>Code shown on the TV</label>'
        '<input name="code" inputmode="numeric" autocomplete="off" value="{}">'
        '<label>API Read Access Token</label><textarea name="token" rows="5" autocomplete="off"></textarea>'
        '<button type="submit">Send</button></form>'
        '<p>Next, the TV shows a second QR code: scan it and log in to your TMDB account so your ratings can be saved.</p>'
    ).format(html.escape(code, quote=True)))


def done_page():
    return _html('<p class="ok"><b>Done!</b> Your token is saved. Look at the TV: it now shows the TMDB login.</p>')


def closed_page():
    return _html('<p class="err"><b>This page is closed.</b> Please start again on the TV.</p>')


class Pairing:
    """verify(token) -> True / False / None (TMDB could not be reached); save(token) keeps it."""

    def __init__(self, verify, save, host=None, port=None, lifetime=LIFETIME):
        self.verify, self.save, self.host, self.port, self.lifetime = verify, save, host, port, lifetime
        self.code = '{:06d}'.format(secrets.randbelow(10 ** 6))
        self.attempts_left = MAX_ATTEMPTS
        self.done = threading.Event()
        self.result = None                                      # 'ok' | 'locked'
        self.url = None
        self._lock = threading.Lock()
        self._deadline = 0.0
        self._httpd = None

    def start(self):
        global ACTIVE
        host = self.host or lan_address()
        if not host:
            raise PairingError('no home network address')
        handler = self._handler()
        errors = []
        for port in ((PORT if self.port is None else self.port), 0):
            try:
                self._httpd = ThreadingHTTPServer((host, port), handler)
                break
            except OSError as e:
                errors.append(str(e))
        else:
            raise PairingError('could not open a port ({})'.format('; '.join(errors)))
        self._httpd.daemon_threads = True
        self.url = 'http://{}:{}'.format(host, self._httpd.server_address[1])
        self._deadline = time.time() + self.lifetime
        threading.Thread(target=self._httpd.serve_forever, kwargs={'poll_interval': 0.3}, name='tracker-pairing',
                         daemon=True).start()
        ACTIVE = self

    def close(self):
        global ACTIVE
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if ACTIVE is self:
            ACTIVE = None

    def _open(self):
        return not self.done.is_set() and time.time() <= self._deadline

    def submit(self, code, token):
        """-> (http status, message to show, ok)."""
        with self._lock:
            if not self._open():
                return 410, 'This page is closed. Please start again on the TV.', False
            if not hmac.compare_digest(code.strip().encode('utf-8'), self.code.encode('utf-8')):
                self.attempts_left -= 1
                if self.attempts_left <= 0:
                    self.result = 'locked'
                    self.done.set()
                    return 403, 'Too many wrong codes. Please start again on the TV.', False
                return 403, 'Wrong code. {} tries left.'.format(self.attempts_left), False
        token = ''.join(token.split())                          # a pasted token may carry line breaks or spaces
        if not _TOKEN.match(token):
            return 400, 'That does not look like the API Read Access Token (a long text starting with eyJ).', False
        verdict = self.verify(token)
        if verdict is None:
            return 502, 'Could not reach TMDB. Please try again in a moment.', False
        if not verdict:
            return 400, 'TMDB did not accept this token. Make sure you copied the long API Read Access Token, not the API Key.', False
        self.save(token)
        with self._lock:
            self.result = 'ok'
            self.done.set()
        return 200, 'Done.', True

    def _handler(self):
        pairing = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 10                                        # a stalled connection cannot hold the page
            server_version = 'WatchTracker'
            sys_version = ''
            protocol_version = 'HTTP/1.0'

            def log_message(self, *args):                       # never logs: the address and the form are private
                pass

            def _send(self, status, body):
                self.send_response(status)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlparse(self.path)
                if url.path != '/':
                    return self._send(404, closed_page())
                if not pairing._open():
                    return self._send(410, closed_page())
                code = (parse_qs(url.query).get('c') or [''])[0]
                self._send(200, form_page(code if code.isdigit() and len(code) == 6 else ''))

            def do_POST(self):
                if urlparse(self.path).path != '/pair':
                    return self._send(404, closed_page())
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY:
                    return self._send(413, form_page(message='That is too much text.'))
                fields = parse_qs(self.rfile.read(length).decode('utf-8', 'replace'))
                code, token = (fields.get('code') or [''])[0], (fields.get('token') or [''])[0]
                status, message, ok = pairing.submit(code, token)
                if ok:
                    return self._send(200, done_page())
                if status == 410:
                    return self._send(410, closed_page())
                self._send(status, form_page(code if status != 403 else '', message))

        return Handler
