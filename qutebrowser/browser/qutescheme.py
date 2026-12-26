# SPDX-FileCopyrightText: Freya Bruhin (The Compiler) <mail@qutebrowser.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Backend-independent qute://* code.

Module attributes:
    pyeval_output: The output of the last :pyeval command.
    _HANDLERS: The handlers registered via decorators.
"""

import sys
import html
import json
import os
import pathlib
import time
import textwrap
import urllib
import collections
import secrets
from typing import TypeAlias, TypeVar
from collections.abc import Sequence, Callable

from qutebrowser.qt.core import QUrlQuery, QUrl

import qutebrowser
from qutebrowser.browser import pdfjs, downloads, history
from qutebrowser.config import config, configdata, configexc
from qutebrowser.utils import (version, utils, jinja, log, message, docutils,
                               resources, objreg, standarddir)
from qutebrowser.misc import guiprocess, quitter
from qutebrowser.qt import sip


pyeval_output = ":pyeval was never called"
csrf_token: str | None = None


_HANDLERS: dict[str, "_HandlerCallable"] = {}


class Error(Exception):

    """Exception for generic errors on a qute:// page."""


class NotFoundError(Error):

    """Raised when the given URL was not found."""


class SchemeOSError(Error):

    """Raised when there was an OSError inside a handler."""


class UrlInvalidError(Error):

    """Raised when an invalid URL was opened."""


class RequestDeniedError(Error):

    """Raised when the request is forbidden."""


class Redirect(Exception):

    """Exception to signal a redirect should happen.

    Attributes:
        url: The URL to redirect to, as a QUrl.
    """

    def __init__(self, url: QUrl):
        super().__init__(url.toDisplayString())
        self.url = url


# Return value: (mimetype, data) (encoded as utf-8 if a str is returned)
_HandlerRet: TypeAlias = tuple[str, str | bytes]
_HandlerCallable: TypeAlias = Callable[[QUrl], _HandlerRet]
_Handler = TypeVar('_Handler', bound=_HandlerCallable)


class add_handler:  # noqa: N801,N806 pylint: disable=invalid-name

    """Decorator to register a qute://* URL handler.

    Attributes:
        _name: The 'foo' part of qute://foo
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._function: _HandlerCallable | None = None

    def __call__(self, function: _Handler) -> _Handler:
        self._function = function
        _HANDLERS[self._name] = self.wrapper
        return function

    def wrapper(self, url: QUrl) -> _HandlerRet:
        """Call the underlying function."""
        assert self._function is not None
        return self._function(url)


def data_for_url(url: QUrl) -> tuple[str, bytes]:
    """Get the data to show for the given URL.

    Args:
        url: The QUrl to show.

    Return:
        A (mimetype, data) tuple.
    """
    norm_url = url.adjusted(
        QUrl.UrlFormattingOption.NormalizePathSegments |
        QUrl.UrlFormattingOption.StripTrailingSlash)
    if norm_url != url:
        raise Redirect(norm_url)

    path = url.path()
    host = url.host()
    # A url like "qute:foo" is split as "scheme:path", not "scheme:host".
    log.misc.debug("url: {}, path: {}, host {}".format(
        url.toDisplayString(), path, host))

    if not host:
        # Redirect qute:help -> qute://help/
        new_url = QUrl(url)
        new_url.setHost(path)
        new_url.setPath('/')
        if not new_url.host():  # Valid path but not valid host
            raise UrlInvalidError(f"Invalid host (from path): {path!r}")
        raise Redirect(new_url)

    if not path:
        # Redirect qute://help -> qute://help/
        new_url = QUrl(url)
        new_url.setPath('/')
        raise Redirect(new_url)

    try:
        handler = _HANDLERS[host]
    except KeyError:
        raise NotFoundError("No handler found for {}".format(
            url.toDisplayString()))

    try:
        mimetype, data = handler(url)
    except OSError as e:
        raise SchemeOSError(e)

    assert mimetype is not None, url
    if mimetype in ['text/html', 'text/javascript'] and isinstance(data, str):
        # We let handlers return HTML as text
        data = data.encode('utf-8', errors='xmlcharrefreplace')
    assert isinstance(data, bytes)

    return mimetype, data


@add_handler('bookmarks')
def qute_bookmarks(_url: QUrl) -> _HandlerRet:
    """Handler for qute://bookmarks. Display all quickmarks / bookmarks."""
    bookmarks = sorted(objreg.get('bookmark-manager').marks.items(),
                       key=lambda x: x[1])  # Sort by title
    quickmarks = sorted(objreg.get('quickmark-manager').marks.items(),
                        key=lambda x: x[0])  # Sort by name

    src = jinja.render('bookmarks.html',
                       title='Bookmarks',
                       bookmarks=bookmarks,
                       quickmarks=quickmarks)
    return 'text/html', src


@add_handler('tabs')
def qute_tabs(_url: QUrl) -> _HandlerRet:
    """Handler for qute://tabs. Display information about all open tabs."""
    tabs: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    for win_id, window in objreg.window_registry.items():
        if sip.isdeleted(window):
            continue
        tabbed_browser = objreg.get('tabbed-browser',
                                    scope='window',
                                    window=win_id)
        for tab in tabbed_browser.widgets():
            if tab.url() not in [QUrl("qute://tabs/"), QUrl("qute://tabs")]:
                urlstr = tab.url().toDisplayString()
                tabs[str(win_id)].append((tab.title(), urlstr))

    src = jinja.render('tabs.html',
                       title='Tabs',
                       tab_list_by_window=tabs)
    return 'text/html', src


def history_data(
        start_time: float,
        offset: int | None = None
) -> Sequence[dict[str, str | int]]:
    """Return history data.

    Arguments:
        start_time: select history starting from this timestamp.
        offset: number of items to skip
    """
    # history atimes are stored as ints, ensure start_time is not a float
    start_time = int(start_time)
    if offset is not None:
        entries = history.web_history.entries_before(start_time, limit=1000,
                                                     offset=offset)
    else:
        # end is 24hrs earlier than start
        end_time = start_time - 24*60*60
        entries = history.web_history.entries_between(end_time, start_time)

    return [{"url": e.url,
             "title": html.escape(e.title) or html.escape(e.url),
             "time": e.atime} for e in entries]


@add_handler('history')
def qute_history(url: QUrl) -> _HandlerRet:
    """Handler for qute://history. Display and serve history."""
    if url.path() == '/data':
        q_offset = QUrlQuery(url).queryItemValue("offset")
        try:
            offset = int(q_offset) if q_offset else None
        except ValueError:
            raise UrlInvalidError("Query parameter offset is invalid")

        # Use start_time in query or current time.
        q_start_time = QUrlQuery(url).queryItemValue("start_time")
        try:
            start_time = float(q_start_time) if q_start_time else time.time()
        except ValueError:
            raise UrlInvalidError("Query parameter start_time is invalid")

        return 'text/html', json.dumps(history_data(start_time, offset))
    else:
        return 'text/html', jinja.render(
            'history.html',
            title='History',
            gap_interval=config.val.history_gap_interval
        )


@add_handler('javascript')
def qute_javascript(url: QUrl) -> _HandlerRet:
    """Handler for qute://javascript.

    Return content of file given as query parameter.
    """
    path = url.path()
    if path:
        path = "javascript" + os.sep.join(path.split('/'))
        return 'text/html', resources.read_file(path)
    else:
        raise UrlInvalidError("No file specified")


@add_handler('pyeval')
def qute_pyeval(_url: QUrl) -> _HandlerRet:
    """Handler for qute://pyeval."""
    src = jinja.render('pre.html', title='pyeval', content=pyeval_output)
    return 'text/html', src


@add_handler('process')
def qute_process(url: QUrl) -> _HandlerRet:
    """Handler for qute://process."""
    path = url.path()[1:]
    try:
        pid = int(path)
    except ValueError:
        raise UrlInvalidError(f"Invalid PID {path}")

    try:
        proc = guiprocess.all_processes[pid]
    except KeyError:
        raise NotFoundError(f"No process {pid}")

    if proc is None:
        raise NotFoundError(f"Data for process {pid} got cleaned up.")

    src = jinja.render('process.html', title=f'Process {pid}', proc=proc)
    return 'text/html', src


@add_handler('version')
@add_handler('verizon')
def qute_version(_url: QUrl) -> _HandlerRet:
    """Handler for qute://version."""
    src = jinja.render('version.html', title='Version info',
                       version=version.version_info(),
                       copyright=qutebrowser.__copyright__)
    return 'text/html', src


@add_handler('log')
def qute_log(url: QUrl) -> _HandlerRet:
    """Handler for qute://log.

    There are three query parameters:

    - level: The minimum log level to print.
    For example, qute://log?level=warning prints warnings and errors.
    Level can be one of: vdebug, debug, info, warning, error, critical.

    - plain: If given (and not 'false'), plaintext is shown.

    - logfilter: A filter string like the --logfilter commandline argument
      accepts.
    """
    query = QUrlQuery(url)
    plain = (query.hasQueryItem('plain') and
             query.queryItemValue('plain').lower() != 'false')

    if log.ram_handler is None:
        content = "Log output was disabled." if plain else None
    else:
        level = query.queryItemValue('level')
        if not level:
            level = 'vdebug'

        filter_str = query.queryItemValue('logfilter')

        try:
            logfilter = (log.LogFilter.parse(filter_str, only_debug=False)
                         if filter_str else None)
        except log.InvalidLogFilterError as e:
            raise UrlInvalidError(e)

        content = log.ram_handler.dump_log(html=not plain,
                                           level=level, logfilter=logfilter)

    template = 'pre.html' if plain else 'log.html'
    src = jinja.render(template, title='log', content=content)
    return 'text/html', src


@add_handler('gpl')
def qute_gpl(_url: QUrl) -> _HandlerRet:
    """Handler for qute://gpl. Return HTML content as string."""
    return 'text/html', resources.read_file('html/license.html')


def _asciidoc_fallback_path(html_path: str) -> str | None:
    """Fall back to plaintext asciidoc if the HTML is unavailable."""
    path = html_path.replace('.html', '.asciidoc')
    try:
        return resources.read_file(path)
    except OSError:
        return None


@add_handler('help')
def qute_help(url: QUrl) -> _HandlerRet:
    """Handler for qute://help."""
    urlpath = url.path()
    if not urlpath or urlpath == '/':
        urlpath = 'index.html'
    else:
        urlpath = urlpath.lstrip('/')
    if not docutils.docs_up_to_date(urlpath):
        message.error("Your documentation is outdated! Please re-run "
                      "scripts/asciidoc2html.py.")

    path = 'html/doc/{}'.format(urlpath)
    if not urlpath.endswith('.html'):
        try:
            bdata = resources.read_file_binary(path)
        except OSError as e:
            raise SchemeOSError(e)
        mimetype = utils.guess_mimetype(urlpath)
        return mimetype, bdata

    try:
        data = resources.read_file(path)
    except OSError:
        asciidoc = _asciidoc_fallback_path(path)

        if asciidoc is None:
            raise

        preamble = textwrap.dedent("""
            There was an error loading the documentation!

            This most likely means the documentation was not generated
            properly. If you are running qutebrowser from the git repository,
            please (re)run scripts/asciidoc2html.py and reload this page.

            If you're running a released version this is a bug, please use
            :report to report it.

            Falling back to the plaintext version.

            ---------------------------------------------------------------


        """)
        return 'text/plain', (preamble + asciidoc).encode('utf-8')
    else:
        return 'text/html', data


def _qute_settings_set(url: QUrl) -> _HandlerRet:
    """Handler for qute://settings/set."""
    query = QUrlQuery(url)
    option = query.queryItemValue('option', QUrl.ComponentFormattingOption.FullyDecoded)
    value = query.queryItemValue('value', QUrl.ComponentFormattingOption.FullyDecoded)

    # https://github.com/qutebrowser/qutebrowser/issues/727
    if option == 'content.javascript.enabled' and value == 'false':
        msg = ("Refusing to disable javascript via qute://settings "
               "as it needs javascript support.")
        message.error(msg)
        return 'text/html', b'error: ' + msg.encode('utf-8')

    try:
        config.instance.set_str(option, value, save_yaml=True)
        return 'text/html', b'ok'
    except configexc.Error as e:
        message.error(str(e))
        return 'text/html', b'error: ' + str(e).encode('utf-8')


@add_handler('settings')
def qute_settings(url: QUrl) -> _HandlerRet:
    """Handler for qute://settings. View/change qute configuration."""
    global csrf_token

    if url.path() == '/set':
        if url.password() != csrf_token:
            message.error("Invalid CSRF token for qute://settings!")
            raise RequestDeniedError("Invalid CSRF token!")
        if quitter.instance.is_shutting_down:
            log.config.debug("Ignoring /set request during shutdown")
            return 'text/html', b'error: ignored'
        return _qute_settings_set(url)

    # Requests to qute://settings/set should only be allowed from
    # qute://settings. As an additional security precaution, we generate a CSRF
    # token to use here.
    csrf_token = secrets.token_urlsafe()

    src = jinja.render('settings.html', title='Settings',
                       configdata=configdata,
                       confget=config.instance.get_str,
                       csrf_token=csrf_token)
    return 'text/html', src


@add_handler('flags')
def qute_flags(_url: QUrl) -> _HandlerRet:
    """Handler for qute://flags. View/change all advanced settings."""
    global csrf_token
    csrf_token = secrets.token_urlsafe()

    src = jinja.render('flags.html', title='Experiments & Flags',
                       configdata=configdata,
                       confget=config.instance.get_str,
                       csrf_token=csrf_token)
    return 'text/html', src


@add_handler('downloads')
def qute_downloads(url: QUrl) -> _HandlerRet:
    """Handler for qute://downloads. Chrome-style browser download history."""
    import datetime
    from urllib.parse import urlparse
    from qutebrowser.browser import download_history

    hist = download_history.get_history()
    query = QUrlQuery(url)
    action = url.path().lstrip('/')

    if action == 'open':
        rec_id = query.queryItemValue('id', QUrl.ComponentFormattingOption.FullyDecoded)
        if rec_id:
            hist.open_file(rec_id)
    elif action == 'folder':
        rec_id = query.queryItemValue('id', QUrl.ComponentFormattingOption.FullyDecoded)
        if rec_id:
            hist.show_in_folder(rec_id)
    elif action == 'remove':
        rec_id = query.queryItemValue('id', QUrl.ComponentFormattingOption.FullyDecoded)
        if rec_id:
            hist.remove(rec_id)
    elif action == 'clear':
        hist.clear(keep_active=True)

    search = query.queryItemValue('q', QUrl.ComponentFormattingOption.FullyDecoded).strip()
    filter_mode = query.queryItemValue('filter', QUrl.ComponentFormattingOption.FullyDecoded) or 'all'

    all_entries = hist.entries()
    items = hist.entries(query=search, status=filter_mode)
    has_active = hist.has_active()

    count_all = len(all_entries)
    count_active = sum(1 for it in all_entries if it['status'] == 'in_progress')
    count_done = sum(1 for it in all_entries if it['status'] == 'completed')
    count_interrupted = sum(1 for it in all_entries if it['status'] in ('failed', 'cancelled'))

    def _fmt_size(n: int) -> str:
        if n < 0:
            return ''
        if n >= 1024 * 1024 * 1024:
            return f"{n / (1024 ** 3):.2f} GB"
        if n >= 1024 * 1024:
            return f"{n / (1024 ** 2):.2f} MB"
        if n >= 1024:
            return f"{n / 1024:.1f} KB"
        return f"{n} B"

    def _file_icon(name: str) -> str:
        ext = os.path.splitext(name.lower())[1]
        if ext in ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp'):
            return 'IMG'
        if ext in ('.zip', '.tar', '.gz', '.bz2', '.xz', '.7z', '.rar', '.crx'):
            return 'ZIP'
        if ext in ('.mp4', '.mkv', '.webm', '.avi', '.mov'):
            return 'VID'
        if ext in ('.mp3', '.flac', '.wav', '.ogg', '.m4a'):
            return 'AUD'
        if ext == '.pdf':
            return 'PDF'
        if ext in ('.py', '.js', '.ts', '.html', '.css', '.json', '.sh', '.c', '.cpp'):
            return 'CODE'
        return 'FILE'

    def _date_label(ts: float) -> str:
        if not ts:
            return 'Earlier'
        d = datetime.date.fromtimestamp(ts)
        today = datetime.date.today()
        if d == today:
            return 'Today'
        if d == today - datetime.timedelta(days=1):
            return 'Yesterday'
        return d.strftime('%B %d, %Y')

    def _render_card(it: dict, *, compact: bool = False) -> str:
        rid = html.escape(it['id'])
        name = html.escape(it['filename'])
        icon = _file_icon(it['filename'])
        dl_url = it.get('url') or ''
        esc_url = html.escape(dl_url)
        domain = ''
        if dl_url:
            try:
                domain = urlparse(dl_url).netloc or dl_url
            except ValueError:
                domain = dl_url
        esc_domain = html.escape(domain)
        status = it['status']
        exists = bool(it.get('exists'))
        done = int(it.get('bytes_done') or 0)
        total = int(it.get('bytes_total') if it.get('bytes_total') is not None else -1)
        ts = float(it.get('finished_at') or it.get('started_at') or 0.0)
        time_str = datetime.datetime.fromtimestamp(ts).strftime('%H:%M') if ts else ''

        progress_html = ''
        if status == 'in_progress':
            pct = int(min(100, (done * 100) / total)) if total > 0 else 0
            size_part = f"{_fmt_size(done)} / {_fmt_size(total)}" if total > 0 else _fmt_size(done)
            meta_status = f"Downloading · {size_part}" + (f" ({pct}%)" if total > 0 else '')
            progress_html = (
                f"<div class='bar'><div class='fill' style='width:{pct if total > 0 else 40}%'></div></div>"
            )
            title_html = f"<span class='fname'>{name}</span>"
            card_cls = 'item active'
        elif status == 'completed':
            size_part = _fmt_size(total if total > 0 else done)
            if exists:
                meta_status = f"Completed · {size_part} · {time_str}" if size_part else f"Completed · {time_str}"
                title_html = f"<a class='fname' href='qute://downloads/open?id={rid}'>{name}</a>"
                card_cls = 'item'
            else:
                meta_status = f"Removed from disk · {time_str}"
                title_html = f"<span class='fname deleted'>{name}</span>"
                card_cls = 'item missing'
        elif status == 'failed':
            err_txt = html.escape(it.get('error_msg') or 'Download failed')
            meta_status = f"Failed · {err_txt}"
            title_html = f"<span class='fname failed'>{name}</span>"
            card_cls = 'item failed'
        else:
            meta_status = f"Cancelled · {time_str}"
            title_html = f"<span class='fname deleted'>{name}</span>"
            card_cls = 'item missing'

        actions = []
        if status == 'completed' and exists:
            actions.append(f"<a class='btn primary' href='qute://downloads/open?id={rid}'>Open</a>")
            actions.append(f"<a class='btn' href='qute://downloads/folder?id={rid}'>Show in folder</a>")
        actions.append(f"<a class='btn danger' href='qute://downloads/remove?id={rid}' title='Remove from history'>✕</a>")
        actions_html = ''.join(actions)

        url_line = f"<div class='src'><a href='{esc_url}'>{esc_domain}</a></div>" if esc_url and not compact else ''
        if compact:
            return (
                f"<article class='recent-card {status}'>"
                f"<div class='r-top'><span class='badge-icon'>{icon}</span>"
                f"<div class='r-meta'>{title_html}<div class='sub'>{html.escape(meta_status)}</div></div></div>"
                f"{progress_html}"
                f"</article>"
            )
        return (
            f"<article class='{card_cls}'>"
            f"<div class='icon'>{icon}</div>"
            f"<div class='meta'>{title_html}{url_line}"
            f"<div class='sub'>{html.escape(meta_status)}</div>{progress_html}</div>"
            f"<div class='actions'>{actions_html}</div>"
            f"</article>"
        )

    recent_html = ''
    if filter_mode == 'all' and not search and all_entries:
        recent_cards = ''.join(_render_card(it, compact=True) for it in all_entries[:3])
        recent_html = (
            "<section class='section'>"
            "<div class='section-title'>Recent downloads</div>"
            f"<div class='recent-grid'>{recent_cards}</div>"
            "</section>"
        )

    if items:
        groups: dict[str, list[dict]] = {}
        for it in items:
            lbl = _date_label(float(it.get('started_at') or 0.0))
            groups.setdefault(lbl, []).append(it)
        sections = []
        for lbl, grp in groups.items():
            cards = '\n'.join(_render_card(it) for it in grp)
            sections.append(
                f"<section class='section'>"
                f"<div class='section-title'>{html.escape(lbl)}</div>"
                f"<div class='list'>{cards}</div>"
                f"</section>"
            )
        body_html = recent_html + '\n'.join(sections)
    else:
        body_html = (
            "<div class='empty'>"
            "<div class='empty-title'>No browser downloads yet</div>"
            "<div class='empty-sub'>Only files downloaded through this browser appear in download history.</div>"
            "</div>"
        )

    q_esc = html.escape(search)
    refresh_meta = "<meta http-equiv='refresh' content='2'>" if has_active else ''
    clear_btn = (
        "<a class='btn danger' href='qute://downloads/clear'>Clear all</a>"
        if all_entries else ''
    )

    page = (
        f"<!doctype html><html><head><meta charset='utf-8'>{refresh_meta}<title>Downloads</title>"
        "<style>"
        ":root{--bg:#f8f9fa;--surface:#fff;--text:#202124;--muted:#5f6368;--line:#dadce0;--blue:#1a73e8;--blue-soft:rgba(26,115,232,.12);--danger:#c5221f}"
        "@media(prefers-color-scheme:dark){:root{--bg:#202124;--surface:#292a2d;--text:#e8eaed;--muted:#9aa0a6;--line:#3c4043;--blue:#8ab4f8;--blue-soft:rgba(138,180,248,.16);--danger:#f28b82}}"
        "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,sans-serif}"
        ".topbar{position:sticky;top:0;z-index:2;display:flex;align-items:center;gap:16px;padding:12px 24px;background:var(--surface);border-bottom:1px solid var(--line)}"
        ".brand{display:flex;align-items:center;gap:8px;font-weight:600;font-size:18px;white-space:nowrap}"
        ".search{flex:1;max-width:560px}.search input{width:100%;padding:8px 14px;border:1px solid var(--line);border-radius:999px;background:var(--bg);color:var(--text);outline:none}"
        ".search input:focus{border-color:var(--blue)}"
        ".layout{display:grid;grid-template-columns:220px 1fr;min-height:calc(100vh - 58px)}"
        ".sidebar{padding:16px 12px;border-right:1px solid var(--line);background:var(--surface)}"
        ".nav-link{display:block;padding:9px 14px;border-radius:0 999px 999px 0;color:var(--text);text-decoration:none;margin-bottom:4px;font-size:13px}"
        ".nav-link.active{background:var(--blue-soft);color:var(--blue);font-weight:600}"
        ".main{padding:20px 28px;max-width:960px;width:100%}"
        ".section{margin-bottom:22px}.section-title{font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:0 0 10px 4px}"
        ".recent-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px}"
        ".recent-card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:12px 14px;display:flex;flex-direction:column;gap:8px}"
        ".r-top{display:flex;align-items:center;gap:10px;min-width:0}.r-meta{min-width:0;flex:1}"
        ".badge-icon{flex-shrink:0;width:34px;height:34px;border-radius:8px;display:grid;place-items:center;background:var(--blue-soft);color:var(--blue);font-size:10px;font-weight:700}"
        ".list{display:flex;flex-direction:column;gap:10px}"
        ".item{display:flex;align-items:center;gap:14px;background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px 16px}"
        ".item.active{border-color:var(--blue)}"
        ".icon{flex-shrink:0;width:42px;height:42px;border-radius:10px;display:grid;place-items:center;background:var(--blue-soft);color:var(--blue);font-size:11px;font-weight:700}"
        ".meta{flex:1;min-width:0}"
        ".fname{color:var(--blue);text-decoration:none;font-weight:600;word-break:break-all;display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
        ".fname.deleted{color:var(--muted);text-decoration:line-through}"
        ".fname.failed{color:var(--danger)}"
        ".src{font-size:12px;margin-top:2px}.src a{color:var(--muted);text-decoration:none}"
        ".sub{color:var(--muted);font-size:12px;margin-top:2px}"
        ".bar{height:5px;border-radius:999px;background:var(--line);overflow:hidden;margin-top:6px}.fill{height:100%;background:var(--blue);border-radius:999px}"
        ".actions{display:flex;align-items:center;gap:6px;flex-shrink:0}"
        ".btn{padding:6px 12px;border:1px solid var(--line);border-radius:999px;color:var(--text);text-decoration:none;font-size:12px;white-space:nowrap}"
        ".btn.primary{background:var(--blue);color:#fff;border-color:var(--blue)}"
        ".btn.danger{color:var(--danger)}"
        ".empty{padding:48px 24px;text-align:center;color:var(--muted);background:var(--surface);border:1px solid var(--line);border-radius:12px}"
        ".empty-title{font-size:16px;font-weight:600;color:var(--text);margin-bottom:6px}"
        ".empty-sub{font-size:13px}"
        "</style></head><body>"
        "<header class='topbar'><div class='brand'>⬇ Downloads</div>"
        "<form class='search' action='qute://downloads' method='get'>"
        f"<input name='q' value='{q_esc}' placeholder='Search download history'>"
        f"<input type='hidden' name='filter' value='{html.escape(filter_mode)}'></form>"
        f"{clear_btn}</header>"
        "<div class='layout'><aside class='sidebar'>"
        f"<a class='nav-link {'active' if filter_mode=='all' else ''}' href='qute://downloads?filter=all'>All downloads ({count_all})</a>"
        f"<a class='nav-link {'active' if filter_mode=='active' else ''}' href='qute://downloads?filter=active'>In progress ({count_active})</a>"
        f"<a class='nav-link {'active' if filter_mode=='completed' else ''}' href='qute://downloads?filter=completed'>Completed ({count_done})</a>"
        f"<a class='nav-link {'active' if filter_mode=='interrupted' else ''}' href='qute://downloads?filter=interrupted'>Interrupted ({count_interrupted})</a>"
        "</aside><main class='main'>"
        f"{body_html}</main></div></body></html>"
    )
    return 'text/html', page


@add_handler('extensions')
def qute_extensions(url: QUrl) -> _HandlerRet:
    """Handler for qute://extensions. Manage QtWebEngine extensions."""
    import html
    from qutebrowser.extensions import webengine_ext

    ctrl = webengine_ext.get_controller()
    query = QUrlQuery(url)
    action = url.path().lstrip('/')

    if action == 'load':
        path = query.queryItemValue('path', QUrl.ComponentFormattingOption.FullyDecoded)
        if path:
            ctrl.load_unpacked(path)
    elif action == 'install':
        path = query.queryItemValue('path', QUrl.ComponentFormattingOption.FullyDecoded)
        if path:
            ctrl.install_package(path)
    elif action == 'toggle':
        ext_id = query.queryItemValue('id', QUrl.ComponentFormattingOption.FullyDecoded)
        enabled = query.queryItemValue('enabled', QUrl.ComponentFormattingOption.FullyDecoded) == '1'
        if ext_id:
            ctrl.set_enabled(ext_id, enabled)
    elif action == 'uninstall':
        ext_id = query.queryItemValue('id', QUrl.ComponentFormattingOption.FullyDecoded)
        if ext_id:
            ctrl.uninstall(ext_id)

    search = query.queryItemValue('q', QUrl.ComponentFormattingOption.FullyDecoded).strip()
    filter_mode = query.queryItemValue('filter', QUrl.ComponentFormattingOption.FullyDecoded) or 'all'
    dev_mode = query.queryItemValue('dev', QUrl.ComponentFormattingOption.FullyDecoded) == '1'

    items = ctrl.list_extensions()
    if search:
        q_low = search.lower()
        items = [
            it for it in items
            if q_low in (it['name'] or '').lower()
            or q_low in (it['description'] or '').lower()
            or q_low in (it['id'] or '').lower()
        ]
    if filter_mode == 'enabled':
        items = [it for it in items if it['enabled']]
    elif filter_mode == 'disabled':
        items = [it for it in items if not it['enabled']]

    enabled_count = sum(1 for it in ctrl.list_extensions() if it['enabled'])
    total_count = len(ctrl.list_extensions())

    rows = []
    for it in items:
        eid = html.escape(it['id'])
        name = html.escape(it['name'] or eid)
        desc = html.escape(it['description'])
        path = html.escape(it['path'])
        popup_url = html.escape(it.get('popup_url') or '')
        enabled = it['enabled']
        checked = 'checked' if enabled else ''
        next_enabled = '0' if enabled else '1'
        status_cls = 'on' if enabled else 'off'
        status_text = 'Enabled' if enabled else 'Disabled'
        popup_link = (
            f"<a class='btn' href='{popup_url}' target='_blank'>Popup</a>"
            if popup_url else ''
        )
        dev_meta = f"<div class='meta mono'>ID: {eid} · {path}</div>" if dev_mode else ''
        rows.append(
            f"<article class='card {status_cls}'>"
            f"<div class='card-top'>"
            f"<div><div class='title'>{name}</div>"
            f"<div class='desc'>{desc or 'No description available.'}</div></div>"
            f"<span class='badge'>{status_text}</span>"
            f"</div>"
            f"{dev_meta}"
            f"<div class='card-bottom'>"
            f"<div class='actions'>"
            f"<a class='btn danger' href='qute://extensions/uninstall?id={eid}'>Remove</a>"
            f"{popup_link}"
            f"</div>"
            f"<a class='switch' href='qute://extensions/toggle?id={eid}&enabled={next_enabled}' aria-label='Toggle {name}'>"
            f"<input type='checkbox' {checked} tabindex='-1'><span></span></a>"
            f"</div></article>"
        )
    cards = '\n'.join(rows) if rows else "<div class='empty'>No matching extensions.</div>"
    q_esc = html.escape(search)
    dev_next = '0' if dev_mode else '1'
    dev_active = 'active' if dev_mode else ''
    dev_panel = (
        "<section class='dev-bar'>"
        "<form action='qute://extensions/load' method='get'>"
        "<input name='path' placeholder='Load unpacked extension folder (/path/to/ext)'>"
        "<button type='submit'>Load unpacked</button></form>"
        "<form action='qute://extensions/install' method='get'>"
        "<input name='path' placeholder='Install package (.crx / archive)'>"
        "<button type='submit'>Install .crx</button></form>"
        "</section>"
    ) if dev_mode else ''

    page = (
        "<!doctype html><html><head><meta charset='utf-8'><title>Extensions</title>"
        "<style>"
        ":root{--bg:#f8f9fa;--surface:#fff;--text:#202124;--muted:#5f6368;--line:#dadce0;--blue:#1a73e8;--danger:#c5221f}"
        "@media(prefers-color-scheme:dark){:root{--bg:#202124;--surface:#292a2d;--text:#e8eaed;--muted:#9aa0a6;--line:#3c4043;--blue:#8ab4f8;--danger:#f28b82}}"
        "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,sans-serif}"
        ".topbar{position:sticky;top:0;z-index:2;display:flex;align-items:center;gap:16px;padding:12px 20px;background:var(--surface);border-bottom:1px solid var(--line)}"
        ".brand{font-weight:600;font-size:18px;white-space:nowrap}"
        ".search{flex:1;max-width:560px}.search input{width:100%;padding:8px 12px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--text)}"
        ".dev-toggle{padding:7px 14px;border:1px solid var(--line);border-radius:999px;text-decoration:none;color:var(--text);font-size:13px;white-space:nowrap}"
        ".dev-toggle.active{background:var(--blue);color:#fff;border-color:var(--blue)}"
        ".layout{display:grid;grid-template-columns:220px 1fr;min-height:calc(100vh - 57px)}"
        ".sidebar{padding:16px 12px;border-right:1px solid var(--line);background:var(--surface)}"
        ".nav-link{display:block;padding:9px 14px;border-radius:0 999px 999px 0;color:var(--text);text-decoration:none;margin-bottom:4px}"
        ".nav-link.active{background:color-mix(in srgb,var(--blue) 16%,transparent);color:var(--blue);font-weight:600}"
        ".main{padding:20px 28px;max-width:1120px}"
        ".dev-bar{display:grid;grid-template-columns:1fr 1fr;gap:12px;padding:14px;margin-bottom:18px;background:var(--surface);border:1px solid var(--line);border-radius:10px}"
        ".dev-bar form{display:flex;gap:8px}.dev-bar input{flex:1;padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--text)}"
        ".dev-bar button{padding:7px 12px;border:0;border-radius:6px;background:var(--blue);color:#fff;cursor:pointer}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:14px}"
        ".card{display:flex;flex-direction:column;justify-content:space-between;background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:16px;min-height:150px}"
        ".card.off{opacity:.75}.card-top{display:flex;justify-content:space-between;gap:12px}"
        ".title{font-weight:600;font-size:15px}.desc{color:var(--muted);font-size:13px;margin-top:4px}"
        ".badge{font-size:11px;padding:2px 8px;border-radius:999px;border:1px solid var(--line);height:fit-content;color:var(--muted)}"
        ".meta{color:var(--muted);font-size:12px;margin-top:10px;word-break:break-all}.mono{font-family:ui-monospace,monospace}"
        ".card-bottom{display:flex;align-items:center;justify-content:space-between;margin-top:14px;padding-top:10px;border-top:1px solid var(--line)}"
        ".actions{display:flex;gap:8px}.btn{padding:5px 10px;border:1px solid var(--line);border-radius:6px;color:var(--text);text-decoration:none;font-size:12px}"
        ".btn.danger{color:var(--danger)}.switch input{display:none}"
        ".switch span{display:inline-block;width:36px;height:20px;border-radius:999px;background:#80868b;position:relative;vertical-align:middle}"
        ".switch span::after{content:'';position:absolute;top:2px;left:2px;width:16px;height:16px;border-radius:50%;background:#fff;transition:.15s}"
        ".switch input:checked+span{background:var(--blue)}.switch input:checked+span::after{transform:translateX(16px)}"
        ".empty{padding:32px;text-align:center;color:var(--muted);background:var(--surface);border:1px solid var(--line);border-radius:10px}"
        "</style></head><body>"
        "<header class='topbar'><div class='brand'>Extensions</div>"
        "<form class='search' action='qute://extensions' method='get'>"
        f"<input name='q' value='{q_esc}' placeholder='Search extensions'>"
        f"<input type='hidden' name='filter' value='{html.escape(filter_mode)}'>"
        f"<input type='hidden' name='dev' value='{'1' if dev_mode else '0'}'></form>"
        f"<a class='dev-toggle {dev_active}' href='qute://extensions?filter={html.escape(filter_mode)}&dev={dev_next}'>Developer mode</a></header>"
        "<div class='layout'><aside class='sidebar'>"
        f"<a class='nav-link {'active' if filter_mode=='all' else ''}' href='qute://extensions?filter=all&dev={'1' if dev_mode else '0'}'>All ({total_count})</a>"
        f"<a class='nav-link {'active' if filter_mode=='enabled' else ''}' href='qute://extensions?filter=enabled&dev={'1' if dev_mode else '0'}'>Enabled ({enabled_count})</a>"
        f"<a class='nav-link {'active' if filter_mode=='disabled' else ''}' href='qute://extensions?filter=disabled&dev={'1' if dev_mode else '0'}'>Disabled ({total_count - enabled_count})</a>"
        "<a class='nav-link' href='qute://bindings'>Keyboard shortcuts</a>"
        "</aside><main class='main'>"
        f"{dev_panel}<div class='grid'>{cards}</div>"
        "</main></div></body></html>"
    )
    return 'text/html', page


@add_handler('bindings')
def qute_bindings(_url: QUrl) -> _HandlerRet:
    """Handler for qute://bindings. View keybindings."""
    bindings = {}
    defaults = config.val.bindings.default

    config_modes = set(defaults.keys()).union(config.val.bindings.commands)
    config_modes.remove('normal')

    modes = ['normal'] + sorted(config_modes)
    for mode in modes:
        bindings[mode] = config.key_instance.get_bindings_for(mode)

    src = jinja.render('bindings.html', title='Bindings',
                       bindings=bindings)
    return 'text/html', src


@add_handler('back')
def qute_back(url: QUrl) -> _HandlerRet:
    """Handler for qute://back.

    Simple page to free ram / lazy load a site, goes back on focusing the tab.
    """
    src = jinja.render(
        'back.html',
        title='Suspended: ' + urllib.parse.unquote(url.fragment()))
    return 'text/html', src


@add_handler('configdiff')
def qute_configdiff(url: QUrl) -> _HandlerRet:
    """Handler for qute://configdiff."""
    include_hidden = QUrlQuery(url).queryItemValue('include_hidden') == 'true'
    dump = config.instance.dump_userconfig(include_hidden=include_hidden)
    return 'text/plain', dump.encode('utf-8')


@add_handler('pastebin-version')
def qute_pastebin_version(_url: QUrl) -> _HandlerRet:
    """Handler that pastebins the version string."""
    version.pastebin_version()
    return 'text/plain', b'Paste called.'


def _pdf_path(filename: str) -> str:
    """Get the path of a temporary PDF file."""
    return os.path.join(downloads.temp_download_manager.get_tmpdir().name,
                        filename)


@add_handler('pdfjs')
def qute_pdfjs(url: QUrl) -> _HandlerRet:
    """Handler for qute://pdfjs.

    Return the pdf.js viewer or redirect to original URL if the file does not
    exist.
    """
    if url.path() == '/file':
        filename = QUrlQuery(url).queryItemValue('filename')
        if not filename:
            raise UrlInvalidError("Missing filename")
        if '/' in filename or os.sep in filename:
            raise RequestDeniedError("Path separator in filename.")

        path = _pdf_path(filename)
        with open(path, 'rb') as f:
            data = f.read()

        mimetype = utils.guess_mimetype(filename, fallback=True)
        return mimetype, data

    if url.path() == '/web/viewer.html':
        query = QUrlQuery(url)
        filename = query.queryItemValue("filename")
        if not filename:
            raise UrlInvalidError("Missing filename")

        path = _pdf_path(filename)
        if not os.path.isfile(path):
            source = query.queryItemValue('source')
            if not source:  # This may happen with old URLs stored in history
                raise UrlInvalidError("Missing source")
            raise Redirect(QUrl(source))

        text_data = pdfjs.generate_pdfjs_page(filename, url)
        return 'text/html', text_data
    elif url.path() == "/qb.js":
        text_data = pdfjs.generate_pdfjs_script()
        return 'text/javascript', text_data

    try:
        data = pdfjs.get_pdfjs_res(url.path())
    except pdfjs.PDFJSNotFound as e:
        # Logging as the error might get lost otherwise since we're not showing
        # the error page if a single asset is missing. This way we don't lose
        # information, as the failed pdfjs requests are still in the log.
        log.misc.warning(
            "pdfjs resource requested but not found: {}".format(e.path))
        raise NotFoundError("Can't find pdfjs resource '{}'".format(e.path))
    mimetype = utils.guess_mimetype(url.fileName(), fallback=True)
    return mimetype, data


@add_handler('warning')
def qute_warning(url: QUrl) -> _HandlerRet:
    """Handler for qute://warning."""
    path = url.path()
    if path == '/webkit':
        src = jinja.render('warning-webkit.html',
                           title='QtWebKit backend warning')
    elif path == '/sessions':
        src = jinja.render('warning-sessions.html',
                           title='Qt 5.15 sessions warning',
                           datadir=standarddir.data(),
                           sep=os.sep)
    elif path == '/qt5':
        is_venv = hasattr(sys, 'real_prefix') or sys.base_prefix != sys.prefix
        src = jinja.render('warning-qt5.html',
                           title='Switch to Qt 6',
                           is_venv=is_venv,
                           prefix=sys.prefix)
    else:
        raise NotFoundError("Invalid warning page {}".format(path))
    return 'text/html', src


@add_handler('resource')
def qute_resource(url: QUrl) -> _HandlerRet:
    """Handler for qute://resource."""
    path = url.path().lstrip('/')
    mimetype = utils.guess_mimetype(path, fallback=True)
    try:
        data = resources.read_file_binary(path)
    except FileNotFoundError as e:
        raise NotFoundError(str(e))
    return mimetype, data


@add_handler('start')
def qute_start(_url: QUrl) -> _HandlerRet:
    """Handler for qute://start."""
    bookmarks = sorted(objreg.get('bookmark-manager').marks.items(),
                       key=lambda x: x[1])  # Sort by title
    quickmarks = sorted(objreg.get('quickmark-manager').marks.items(),
                        key=lambda x: x[0])  # Sort by name
    searchurl = config.val.url.searchengines['DEFAULT']
    page = jinja.render('startpage.html',
                        title='Welcome to qutebrowser',
                        bookmarks=bookmarks,
                        search_url=searchurl,
                        quickmarks=quickmarks)
    return 'text/html', page
