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


def _waiting(title, message, page, code, qr_url=None):
    """The 'waiting for approval' dialog: a window with a QR code of the page when one can be shown, else the text dialog."""
    window = qrwindow.waiting(title, page, code, qr_url or None)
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


def login_with_token(name):
    """AniList: open the authorize page, copy the token it shows, paste it here."""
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


def login(name):
    if name == 'plex':
        return login_plex()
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
        account.logout()
        if name != 'plex':                             # Plex has no on/off switch: it is used when logged in
            _set_enabled(name, False)
        status.set_status(name, False)
        ui.notify('{}: logged out'.format(label))
