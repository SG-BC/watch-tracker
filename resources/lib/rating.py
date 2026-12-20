"""Rating prompt: Kodi's own list dialog (uses the active skin's fonts and colours, so it is readable
everywhere and works with a remote), then the rating goes to every service that supports it."""
import urllib.parse

import xbmcgui

from . import cfg, log, providers, qrwindow, tmdbapi, ui

LABELS = {10: 'Masterpiece', 9: 'Excellent', 8: 'Great', 7: 'Good', 6: 'Fine',
          5: 'Average', 4: 'Mediocre', 3: 'Poor', 2: 'Bad', 1: 'Awful'}
SKIP = "Don't rate"
IMDB_URL = 'https://www.imdb.com/title/{}/'
IMDB_SEARCH_URL = 'https://www.imdb.com/find/?q={}&s=tt'


def imdb_enabled():
    return cfg.get_bool('rate_imdb', False)


def _valid_imdb(value):
    val = str(value or '').strip()
    return val if val.startswith('tt') and val[2:].isdigit() else None


def _find_title_imdb(kind, ref):
    """IMDb id ('tt...') for a movie or show, checking ref ids, MDBList search, Simkl bridge and TMDB external_ids."""
    ids = ref.get('ids') or {}
    found = _valid_imdb(ids.get('imdb'))
    if found:
        return found
    title, year = ref.get('title'), ref.get('year')
    mdb = providers.get('mdblist')
    if mdb and mdb.logged_in() and title:
        found = _valid_imdb((mdb.search_ids(kind, title, year) or {}).get('imdb'))
        if found:
            return found
    sim = providers.get('simkl')
    if sim and sim.logged_in() and ids:
        found = _valid_imdb((sim.resolve_ids(kind, ids) or {}).get('imdb'))
        if found:
            return found
    if tmdbapi.configured():
        tv = 'movie' if kind == 'movie' else 'tv'
        tid = tmdbapi.tmdb_id(tv, ids)
        if tid:
            found = _valid_imdb(tmdbapi.external_imdb_id(kind, tid))
            if found:
                return found
    return None


def resolve_imdb(ref):
    """-> (imdb_id or None, is_show_fallback). For episodes, prefers the episode's own IMDb id over the show's."""
    kind = ref.get('kind')
    if kind == 'episode':
        show_imdb = _valid_imdb((ref.get('ids') or {}).get('imdb'))
        ep_imdb = _valid_imdb(ref.get('episode_imdb'))
        if ep_imdb and ep_imdb != show_imdb:
            return ep_imdb, False
        if tmdbapi.configured() and ref.get('season') is not None and ref.get('episode') is not None:
            tid = tmdbapi.tmdb_id('tv', ref.get('ids'))
            if tid:
                ep_imdb = _valid_imdb(tmdbapi.external_imdb_id('episode', tid, ref['season'], ref['episode']))
                if ep_imdb:
                    return ep_imdb, False
        show_imdb = show_imdb or _find_title_imdb('show', ref)
        return (show_imdb, True) if show_imdb else (None, False)
    return _find_title_imdb('movie' if kind == 'movie' else 'show', ref), False


def show_imdb(ref, name, value=None, notify_missing=False):
    """Open a QR window for the title's IMDb page, or an IMDb search page when no IMDb id is known."""
    imdb_id, show_fallback = resolve_imdb(ref)
    if imdb_id:
        url = IMDB_URL.format(imdb_id)
        label = name
        if show_fallback and ref.get('title'):
            label = '{} ({})'.format(ref['title'], ref['year']) if ref.get('year') else ref['title']
        title = 'IMDb rating: ' + label
        note = ('Scan with your phone to give it {}/10 on IMDb.'.format(value) if value
                else 'Scan with your phone to rate it on IMDb.')
    else:
        log.debug('imdb: no imdb id found for {!r}'.format(name or ref.get('title') or ''))
        title_text = (ref.get('title') or '').strip()
        year = ref.get('year')
        query = '{} {}'.format(title_text, year) if (title_text and year) else (title_text or (name or '').strip())
        if not query:
            if notify_missing:
                ui.notify('Could not find this title on IMDb', error=True)
            return False
        url = IMDB_SEARCH_URL.format(urllib.parse.quote_plus(query))
        label = name or query
        title = 'IMDb rating: ' + label
        note = ('No direct IMDb page found. Scan with your phone to search IMDb and give it {}/10.'.format(value)
                if value else 'No direct IMDb page found. Scan with your phone to search IMDb.')
    if not qrwindow.show_qr(title, url, note, button_text='Done'):
        xbmcgui.Dialog().ok(title, '{}\n\n{}'.format(note, url))
    return True


def display_name(info, ref):
    if ref['kind'] == 'movie':
        title = info.get('title') or (info.get('_parsed') or {}).get('title') or 'Movie'
        year = info.get('year')
        return '{} ({})'.format(title, year) if year else title
    show = info.get('showtitle') or (info.get('_parsed') or {}).get('show_title') or 'Episode'
    return '{} S{:02d}E{:02d}'.format(show, ref['season'], ref['episode'])


def rows():
    return [SKIP] + ['{} - {}'.format(n, LABELS[n]) for n in range(10, 0, -1)]


def preselect_index(default):
    """default 1..10 highlights that rating; 0 (or anything else) highlights "Don't rate"."""
    return 11 - default if isinstance(default, int) and 1 <= default <= 10 else 0


def prompt(name, default=6):
    """-> rating 1..10, or None when skipped (Don't rate row, or Back)."""
    try:
        index = xbmcgui.Dialog().select('Rate: ' + name, rows(), preselect=preselect_index(default))
    except Exception as e:
        log.error('rating list failed: {!r}'.format(e))
        return None
    if index is None or index <= 0:
        return None
    return 11 - index


def submit(ref, value, name, targets, when=None, plex=False):
    """Send the rating to every service that supports it; one summary notification.
    `when` (epoch seconds) dates it with the watch instead of the moment the list was answered."""
    done, failed = [], []
    for provider in targets:
        try:
            res = provider.rate(ref, value, when=when)
        except Exception as e:
            log.error('rating via {} failed: {!r}'.format(provider.label, e))
            failed.append(provider.label)
            continue
        if res.ok:
            if res.note != 'no match':
                done.append(provider.label)
        else:
            failed.append(provider.label)
    if plex:
        from . import plexlive
        try:
            plex_done, plex_failed = plexlive.rate(ref, value, when=when)
        except Exception as e:
            log.error('rating via Plex failed: {!r}'.format(e))
            plex_done, plex_failed = [], ['Plex']
        done.extend(plex_done)
        failed.extend(plex_failed)
    if done:
        ui.notify('Rated {}: {}/10 ({})'.format(name, value, ', '.join(done)))
    if failed:
        ui.notify('Could not save the rating on {}'.format(', '.join(failed)), error=True)
    return bool(done)
