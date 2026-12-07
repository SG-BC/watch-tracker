"""The login window: a QR code of the page to open, its address under the picture, the code to type, and the status.

Plain xbmcgui controls (no skin file), laid out from the window's own size so it fits any skin. The pictures are written to
the profile folder and removed when the window closes. When the window cannot be built (or the address is too long for the
QR encoder) the functions return None and login.py falls back to the text dialog."""
import os
import zlib

import xbmcgui

from . import cfg, log, qr

WHITE, MUTED = '0xFFFFFFFF', '0xFFB0B8C0'
PREFIX = 'qr_'
WAIT_NOTE = 'Waiting for approval... Press Back to cancel.'
TOKEN_NOTE = 'Log in and approve. The page then shows a long code: copy it, then choose the button below.'
LONG_ADDRESS = 60            # longer addresses go in a text box that wraps
ADDRESS_CHARS = 80           # about how many characters of the address fit on one row of that box


def _back_actions():
    return (getattr(xbmcgui, 'ACTION_PREVIOUS_MENU', 10), getattr(xbmcgui, 'ACTION_NAV_BACK', 92))


def _remove_pictures():
    try:
        folder = cfg.profile_dir()
        for name in os.listdir(folder):
            if name.startswith(PREFIX) and name.endswith('.png'):
                os.remove(os.path.join(folder, name))
    except OSError:
        pass


def _write_pictures(url):
    """-> {'qr', 'panel', 'button', 'focus'}: file paths. A new name per address, so Kodi never shows a cached older code."""
    modules = qr.encode(url)                                  # ValueError when too long
    scale = max(4, 480 // (len(modules) + 8))
    tag = '{:08x}'.format(zlib.crc32(url.encode('utf-8')) & 0xFFFFFFFF)
    files = {'qr': qr.qr_png(modules, scale)[0], 'panel': qr.solid_png((27, 31, 36)),
             'button': qr.solid_png((58, 64, 72)), 'focus': qr.solid_png((30, 136, 229))}
    _remove_pictures()
    paths = {}
    for key, data in files.items():
        path = os.path.join(cfg.profile_dir(), '{}{}_{}.png'.format(PREFIX, key, tag))
        with open(path, 'wb') as f:
            f.write(data)
        paths[key] = path
    return paths


def _make(title, page_url, qr_url, note, code=None, button_text=None):
    pics = _write_pictures(qr_url)

    class QrWindow(xbmcgui.WindowDialog):
        def __init__(self):
            super().__init__()
            self.cancelled, self.pressed, self.button = False, False, None

        def onAction(self, action):
            if action.getId() in _back_actions():
                self.cancelled = True
                self.close()

        def onControl(self, control):
            if self.button is not None and control.getId() == self.button.getId():
                self.pressed = True
                self.close()

        # the same three calls as xbmcgui.DialogProgress, so login.py treats both alike
        def iscanceled(self):
            return self.cancelled

        def update(self, percent, message=''):
            pass

        def close(self):
            try:
                super().close()
            finally:
                _remove_pictures()

    win = QrWindow()
    w, h = win.getWidth(), win.getHeight()
    gap, line, small = int(h * 0.02), int(h * 0.055), int(h * 0.04)
    long_address = len(page_url) > LONG_ADDRESS
    rows = min(5, -(-len(page_url) // ADDRESS_CHARS)) if long_address else 1
    address_h = small * rows if long_address else line
    below = [address_h] + ([line] if code else []) + [line * 2] + ([line + gap] if button_text else [])
    fixed = line + sum(below) + gap * (len(below) + 1)
    q = max(int(h * 0.28), min(int(h * 0.5), int(h * 0.92) - fixed))   # the picture takes what the text leaves
    total = fixed + q
    top = max(gap, (h - total) // 2)
    pw = int(w * 0.74)
    px = (w - pw) // 2
    center = getattr(xbmcgui, 'ALIGN_CENTER_X', 2)

    def label(y, height, text, color=WHITE):
        win.addControl(xbmcgui.ControlLabel(px, y, pw, height, text, textColor=color, alignment=center))

    win.addControl(xbmcgui.ControlImage(px, max(0, top - 2 * gap), pw, total + 4 * gap, pics['panel']))
    y = top
    label(y, line, '[B]{}[/B]'.format(title))
    y += line + gap
    win.addControl(xbmcgui.ControlImage((w - q) // 2, y, q, q, pics['qr']))
    y += q + gap
    if long_address:
        box = xbmcgui.ControlTextBox(px + gap * 2, y, pw - gap * 4, address_h, textColor=MUTED)
        win.addControl(box)
        box.setText(page_url)
    else:
        label(y, address_h, page_url, MUTED)
    y += address_h + gap
    if code:
        label(y, line, 'Enter this code if asked: [B]{}[/B]'.format(code))
        y += line + gap
    note_box = xbmcgui.ControlTextBox(px + gap * 2, y, pw - gap * 4, line * 2, textColor=MUTED)
    win.addControl(note_box)
    note_box.setText(note)                                    # a text box wraps; a label would cut a long note
    y += line * 2 + gap
    if button_text:
        bw = int(pw * 0.6)
        button = xbmcgui.ControlButton(px + (pw - bw) // 2, y, bw, line + gap, button_text,
                                       focusTexture=pics['focus'], noFocusTexture=pics['button'], textColor=WHITE,
                                       alignment=getattr(xbmcgui, 'ALIGN_CENTER', 6))
        win.addControl(button)
        win.button = button
        win.setFocus(button)
    return win


def _discard(win):
    try:
        if win is not None:
            win.close()
    except Exception:
        pass
    _remove_pictures()


def waiting(title, page_url, code, qr_url=None, note=None):
    """The 'waiting for approval' window, already shown -> an object with iscanceled / update / close, or None.

    page_url is printed under the picture; the picture holds qr_url (the address with the code in it, when the service
    gives one) or else page_url. `note` replaces the line under the code."""
    win = None
    try:
        win = _make(title, page_url, qr_url or page_url, note or WAIT_NOTE, code=code)
        win.show()
        return win
    except Exception as e:
        log.debug('login window not available: {!r}'.format(e))
        _discard(win)
        return None


def paste_page(title, page_url, button_text):
    """Window for a login that ends with a pasted code (AniList). -> True: the button was chosen, False: Back, None: no window."""
    win = None
    try:
        win = _make(title, page_url, page_url, TOKEN_NOTE, button_text=button_text)
        win.doModal()
        _remove_pictures()                                    # whatever way the window ended
        return bool(win.pressed)
    except Exception as e:
        log.debug('login window not available: {!r}'.format(e))
        _discard(win)
        return None


def show_qr(title, page_url, note, button_text='Done', on_button=None):
    """Modal QR window with a note and a close/action button. -> True when shown, False when unavailable."""
    win = None
    try:
        win = _make(title, page_url, page_url, note, button_text=button_text)
        win.doModal()
        _remove_pictures()
        if win.pressed and on_button is not None:
            on_button()
        return True
    except Exception as e:
        log.debug('qr window not available: {!r}'.format(e))
        _discard(win)
        return False
