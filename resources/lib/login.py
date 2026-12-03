"""Settings-button flows: login with a code shown on screen, plus a QR code of the page when it can be shown
(works with a remote), and logout."""
import time

import xbmc
import xbmcaddon
import xbmcgui

from . import auth, cfg, log, net, providers, qrwindow, status, ui

POLL_LIMIT_SECONDS = 600     # give up earlier than the code lifetime


def _set_enabled(name, value):
    try:
        xbmcaddon.Addon(cfg.ADDON_ID).setSettingBool(name + '_enabled', value)
    except Exception:
        pass


def _label(name):
    provider = providers.get(name)
    return provider.label if provider else 'Plex'


def _waiting(title, message, page, code, qr_url=None, note=None):
    """The 'waiting for approval' dialog: a window with a QR code of the page when one can be shown, else the text dialog."""
    window = qrwindow.waiting(title, page, code, qr_url or None, note=note)
    if window is not None:
        return window
    dialog = xbmcgui.DialogProgress()
    dialog.create(title, message)
    return dialog


def fetch_username(name):
    """Ask the service who is signed in and remember it for the status line. Returns the name or ''."""
    if name == 'plex':
        from . import plexapi
        return plexapi.fetch_username()
    provider = providers.get(name)
    if provider is None:
        return ''
    try:
        username = provider.fetch_username()
    except Exception as e:
        log.debug('{} username lookup failed: {!r}'.format(name, e))
        return ''
    if username:
        auth.get(name).set_username(username)
    return username or ''


def pair_login_token(name):
    """AniList from a phone: the same small page as TMDB's token (a QR code and a code on the screen). The page sends the phone to
    AniList to approve and takes the long code AniList shows. -> True when logged in, False when cancelled or failed, None when
    the page cannot be opened (no home-network address): the caller then lets the user paste the code with the keyboard."""
    from . import tmdbpair
    label = providers.get(name).label
    account = auth.get(name)

    def verify(token):
        previous = account.load()
        account.store_pasted_token(token)
        try:
            ok = bool(providers.get(name).fetch_username())
        except Exception as e:
            log.debug('{} code check failed: {!r}'.format(name, e))
            ok = False
        if not ok:                                              # a wrong code must not cost an earlier working login
            if previous.get('access_token'):
                account._save(previous)
            else:
                account.logout()
        return ok

    pairing = tmdbpair.Pairing(verify, lambda token: None, page=tmdbpair.anilist_page(account.authorize_url()))
    try:
        pairing.start()
    except tmdbpair.PairingError as e:
        log.debug('{} pairing page not available: {}'.format(name, e))
        return None
    message = ('On your phone, open:\n[B]{}[/B]\nEnter the code [B]{}[/B]. The page sends you to {} to approve: copy the long code '
               'it shows and paste it on the page.\n\nYour phone must use the same Wi-Fi as this device. Waiting...'
               ).format(pairing.url, pairing.code, label)
    note = ('Scan the QR code (same Wi-Fi as this device). The page sends you to {} to approve: copy the long code it shows and '
            'paste it back on the page. Press Back to cancel.').format(label)
    result = _wait_for_pairing(pairing, label + ' login', message, note)
    if result != 'ok':
        if result is None:
            ui.notify('{} login cancelled'.format(label))
        return False
    fetch_username(name)
    _set_enabled(name, True)
    status.set_status(name, True)
    ui.notify('{}: logged in'.format(label))
    return True


def login_with_token(name):
    """AniList: from a phone when possible, else open the authorize page, copy the token it shows and paste it here."""
    if pair_login_token(name) is not None:
        return
    label = providers.get(name).label
    account = auth.get(name)
    url = account.authorize_url()
    go = qrwindow.paste_page(label + ' login', url, 'I have the code: paste it')
    if go is None:                                                  # no window possible: the plain text dialog
        xbmcgui.Dialog().ok(label + ' login', 'On your phone or computer open:\n[B]{}[/B]\nlog in and approve. The page then '
                                             'shows a long code: copy it and paste it on the next screen.'.format(url))
    elif not go:
        ui.notify('{} login cancelled'.format(label))
        return
    token = (xbmcgui.Dialog().input(label + ' - paste the code') or '').strip()
    if not token:
        ui.notify('{} login cancelled'.format(label))
        return
    account.store_pasted_token(token)
    username = fetch_username(name)
    if not username:
        account.logout()
        xbmcgui.Dialog().ok(label + ' login', '{} did not accept that code. Please try again.'.format(label))
        return
    _set_enabled(name, True)
    status.set_status(name, True)
    ui.notify('{}: logged in'.format(label))


def login_plex():
    """plex.tv PIN: show the short code, the user enters it at plex.tv/link, we poll until it is claimed."""
    from . import plexapi
    try:
        pin = plexapi.start_pin()
    except auth.LoginError as e:
        log.warning(str(e))
        xbmcgui.Dialog().ok('Plex login', 'Could not start the login.\n\n{}'.format(e))
        return
    total = min(pin['expires_in'], POLL_LIMIT_SECONDS)
    deadline = time.time() + total
    message = ('On your phone or computer open:\n[B]{}[/B]\nand enter the code:\n[B]{}[/B]\n\n'
               'Waiting for approval...').format(plexapi.LINK_PAGE, pin['code'])
    dialog = _waiting('Plex login', message, plexapi.LINK_PAGE, pin['code'])
    monitor = xbmc.Monitor()
    result = 'timeout'
    try:
        while time.time() < deadline:
            if monitor.waitForAbort(3) or dialog.iscanceled():
                result = 'cancelled'
                break
            result = plexapi.poll_pin(pin)
            if result != 'pending':
                break
            dialog.update(int(100 * (1 - (deadline - time.time()) / total)), message)
        else:
            result = 'timeout'
    finally:
        dialog.close()
    if result == 'ok':
        fetch_username('plex')
        status.set_status('plex', True)
        ui.notify('Plex: logged in. Now choose your servers and libraries.')
    elif result == 'cancelled':
        ui.notify('Plex login cancelled')
    else:
        xbmcgui.Dialog().ok('Plex login', 'The login did not complete ({}). Please try again.'.format(result))


def _type_tmdb_token():
    """No home-network address for the pairing page: type or paste the app token with the keyboard. -> True when saved."""
    from . import tmdbapi
    token = ''.join(xbmcgui.Dialog().input('TMDB API Read Access Token (themoviedb.org > Settings > API)').split())
    if not token:
        return False
    verdict = tmdbapi.check_token(token)
    if verdict is None:
        xbmcgui.Dialog().ok('TMDB', 'Could not reach TMDB to check the token. Please try again.')
        return False
    if not verdict:
        xbmcgui.Dialog().ok('TMDB', 'TMDB did not accept this token. Make sure you copied the long API Read Access Token, not the API Key.')
        return False
    tmdbapi.save_app_token(token)
    ui.notify('TMDB: token saved')
    return True


def _wait_for_pairing(pairing, title, message, note):
    """The pairing screen (QR code and code) until the phone is done, Back is pressed or the time is up.
    -> 'ok', 'locked' or None (cancelled / timed out). The page is closed on the way out."""
    from . import tmdbpair
    dialog = _waiting(title, message, pairing.url, pairing.code, qr_url='{}/?c={}'.format(pairing.url, pairing.code), note=note)
    monitor = xbmc.Monitor()
    try:
        deadline = time.time() + tmdbpair.LIFETIME
        while time.time() < deadline and not pairing.done.is_set():
            if monitor.waitForAbort(1) or dialog.iscanceled():
                break
    finally:
        dialog.close()
        pairing.close()
    if pairing.result == 'locked':
        xbmcgui.Dialog().ok(title, 'Too many wrong codes. Please start the login again.')
    return pairing.result


def pair_tmdb_token():
    """Get the user's own TMDB app token from their phone (a small page on the home network; a QR code and a code on the
    screen), or typed in when the device has no home-network address. -> True when it is saved."""
    from . import tmdbapi, tmdbpair
    pairing = tmdbpair.Pairing(verify=tmdbapi.check_token, save=tmdbapi.save_app_token)
    try:
        pairing.start()
    except tmdbpair.PairingError as e:
        log.debug('tmdb pairing page not available: {}'.format(e))
        return _type_tmdb_token()
    message = ('On your phone, open:\n[B]{}[/B]\nEnter the code [B]{}[/B] and paste your TMDB API Read Access Token.\n\n'
               'Your phone must use the same Wi-Fi as this device. Waiting...').format(pairing.url, pairing.code)
    note = ('Scan the QR code (same Wi-Fi as this device) and paste your TMDB API Read Access Token. No token yet? Create a '
            'free developer app at themoviedb.org > Settings > API. Press Back to cancel.')
    if _wait_for_pairing(pairing, 'TMDB token', message, note) == 'ok':
        ui.notify('TMDB: token saved')
        return True
    return False


def forget_tmdb_token():
    """Settings button: remove the TMDB app token from this device (the TMDB login itself is kept until logout)."""
    from . import tmdbapi
    if not tmdbapi.configured():
        ui.notify('TMDB: no token saved')
        return
    if xbmcgui.Dialog().yesno('TMDB', 'Remove your TMDB token from this device? To log in again you will need to send it '
                                      'again from your phone.'):
        tmdbapi.forget_app_token()
        ui.notify('TMDB: token removed')


def login_tmdb():
    """TMDB: the user's own app token first (sent from a phone), then the approval of a request token on themoviedb.org."""
    from . import tmdbapi
    if not tmdbapi.configured():
        if not xbmcgui.Dialog().yesno('TMDB login', 'To rate on TMDB you need your own free developer app. Create one at '
                                      'themoviedb.org (Settings > API) and have its API Read Access Token ready.\n\nNext you '
                                      'send that token from your phone. Then a second QR code logs you in to your TMDB account.',
                                      nolabel='Cancel', yeslabel='Continue'):
            return
        if not pair_tmdb_token():
            return
    try:
        session = tmdbapi.start_login()
    except auth.LoginError as e:
        log.warning(str(e))
        xbmcgui.Dialog().ok('TMDB login', 'Could not start the login.\n\n{}'.format(e))
        return
    total = min(session['expires_in'], POLL_LIMIT_SECONDS)
    deadline = time.time() + total
    message = ('On your phone or computer open this address, log in to TMDB if asked and approve:\n[B]{}[/B]\n\n'
               'Waiting for approval...').format(session['page'])
    note = 'Scan the QR code with your phone and approve the login on TMDB. Press Back to cancel.'
    dialog = _waiting('TMDB login', message, tmdbapi.APPROVE_SHORT, None, qr_url=session['page'], note=note)
    monitor = xbmc.Monitor()
    result = 'timeout'
    try:
        while time.time() < deadline:
            if monitor.waitForAbort(3) or dialog.iscanceled():
                result = 'cancelled'
                break
            result = tmdbapi.poll_login(session)
            if result != 'pending':
                break
            dialog.update(int(100 * (1 - (deadline - time.time()) / total)), message)
        else:
            result = 'timeout'
    finally:
        dialog.close()
    if result == 'ok':
        _set_enabled('tmdb', True)
        status.set_status('tmdb', True)
        fetch_username('tmdb')
        ui.notify('TMDB: logged in')
    elif result == 'cancelled':
        ui.notify('TMDB login cancelled')
    else:
        log.debug('tmdb login ended: {}'.format(result))
        xbmcgui.Dialog().ok('TMDB login', 'The login did not finish. Please try again.')


def login(name):
    if name == 'plex':
        return login_plex()
    if name == 'tmdb':
        return login_tmdb()
    if auth.ENDPOINTS[name].get('token_paste'):
        return login_with_token(name)
    label = providers.get(name).label
    account = auth.get(name)
    try:
        session = account.start_login()
    except auth.LoginError as e:
        log.warning(str(e))
        xbmcgui.Dialog().ok(label + ' login', 'Could not start the login.\n\n{}'.format(e))
        return
    total = min(session['expires_in'], POLL_LIMIT_SECONDS)
    deadline = time.time() + total
    interval = max(5, session['interval'])
    message = ('On your phone or computer open:\n[B]{}[/B]\nand enter the code:\n[B]{}[/B]\n\n'
               'Waiting for approval...').format(session['verification_uri'], session['user_code'])
    dialog = _waiting(label + ' login', message, session['verification_uri'], session['user_code'],
                      session['verification_uri_complete'])
    monitor = xbmc.Monitor()
    result = 'pending'
    try:
        while time.time() < deadline:
            if monitor.waitForAbort(interval) or dialog.iscanceled():
                result = 'cancelled'
                break
            result = account.poll_login(session)
            if result == 'slow_down':
                interval += 5
            elif result in ('ok', 'ok_readonly', 'expired', 'denied', 'error'):
                break
            dialog.update(int(100 * (1 - (deadline - time.time()) / total)), message)
        else:
            result = 'timeout'
    finally:
        dialog.close()
    if result in ('ok', 'ok_readonly'):
        _set_enabled(name, True)
        fetch_username(name)
        status.set_status(name, True)
        if result == 'ok_readonly':
            xbmcgui.Dialog().ok(label + ' login', 'Logged in, but {} granted read-only access, so tracking cannot '
                                                  'write. Please log in again.'.format(label))
        else:
            ui.notify('{}: logged in'.format(label))
    elif result == 'cancelled':
        ui.notify('{} login cancelled'.format(label))
    elif result == 'denied':
        xbmcgui.Dialog().ok(label + ' login', 'Access was denied on the {} website.'.format(label))
    else:
        xbmcgui.Dialog().ok(label + ' login', 'The login did not complete ({}). Please try again.'.format(result))


def logout(name):
    label = _label(name)
    account = auth.get(name)
    if not account.is_logged_in():
        ui.notify('{}: not logged in'.format(label))
        return
    if xbmcgui.Dialog().yesno(label, 'Log out of {} on this device?'.format(label)):
        if name == 'tmdb':
            from . import tmdbapi
            tmdbapi.revoke()                           # ends the sessions on TMDB too (best effort)
        account.logout()
        if name != 'plex':                             # Plex has no on/off switch: it is used when logged in
            _set_enabled(name, False)
        status.set_status(name, False)
        ui.notify('{}: logged out'.format(label))
