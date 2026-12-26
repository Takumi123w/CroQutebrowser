# SPDX-FileCopyrightText: Freya Bruhin (The Compiler) <mail@qutebrowser.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Chrome-style navigation toolbar with omnibox."""

from qutebrowser.qt.core import pyqtSignal, pyqtSlot, Qt, QUrl, QSize
from qutebrowser.qt.widgets import (
    QWidget, QHBoxLayout, QToolButton, QLineEdit, QFrame, QLabel, QMenu,
    QSizePolicy,
)

from qutebrowser.config import config
from qutebrowser.utils import urlmatch, objreg, urlutils, usertypes, log


def _toolbar_stylesheet(*, private: bool) -> str:
    if private:
        bg = '#323639'
        border = '#202124'
        btn_fg = '#E8EAED'
        btn_hover = '#464A4D'
        btn_pressed = '#555A5E'
        btn_disabled = '#7F8488'
        omni_bg = '#202124'
        omni_focus_bg = '#202124'
        omni_focus_border = '#8AB4F8'
        omni_fg = '#E8EAED'
        omni_icon_fg = '#9AA0A6'
        menu_bg = '#292A2D'
        menu_fg = '#E8EAED'
        menu_sel_bg = '#3C4043'
    else:
        bg = '#FFFFFF'
        border = '#E1E3E1'
        btn_fg = '#444746'
        btn_hover = '#EFF1F3'
        btn_pressed = '#E1E3E1'
        btn_disabled = '#B5B7B8'
        omni_bg = '#F1F3F4'
        omni_focus_bg = '#FFFFFF'
        omni_focus_border = '#0B57D0'
        omni_fg = '#1F1F1F'
        omni_icon_fg = '#5F6368'
        menu_bg = '#FFFFFF'
        menu_fg = '#1F1F1F'
        menu_sel_bg = '#EFF1F3'

    return f"""
        QWidget#ChromeToolbar {{
            background-color: {bg};
            border-bottom: 1px solid {border};
        }}
        QToolButton#ChromeNavBtn {{
            background-color: transparent;
            color: {btn_fg};
            border: none;
            border-radius: 15px;
            font-size: 15px;
            font-weight: 500;
            padding: 0px;
        }}
        QToolButton#ChromeNavBtn:hover {{
            background-color: {btn_hover};
        }}
        QToolButton#ChromeNavBtn:pressed {{
            background-color: {btn_pressed};
        }}
        QToolButton#ChromeNavBtn:disabled {{
            color: {btn_disabled};
        }}
        QFrame#ChromeOmnibox {{
            background-color: {omni_bg};
            border: 2px solid transparent;
            border-radius: 16px;
        }}
        QFrame#ChromeOmnibox[focused="true"] {{
            background-color: {omni_focus_bg};
            border: 2px solid {omni_focus_border};
        }}
        QToolButton#ChromeSecurityIcon {{
            color: {omni_icon_fg};
            background-color: {btn_hover};
            border: none;
            border-radius: 12px;
            font-size: 12px;
            padding: 0px 6px;
            min-width: 24px;
            max-height: 24px;
        }}
        QToolButton#ChromeSecurityIcon:hover {{
            background-color: {btn_pressed};
        }}
        QMenu {{
            background-color: {bg};
            color: {btn_fg};
            border: 1px solid {border};
            border-radius: 10px;
            padding: 4px;
        }}
        QMenu::item {{
            border-radius: 6px;
            padding: 5px 12px;
        }}
        QMenu::item:selected {{
            background-color: {btn_hover};
        }}
        QLineEdit#ChromeAddressInput {{
            background: transparent;
            border: none;
            color: {omni_fg};
            font-size: 13px;
            padding: 0px 4px;
            selection-background-color: #C2E7FF;
            selection-color: #001D35;
        }}
        QMenu#ChromeMenu {{
            background-color: {menu_bg};
            color: {menu_fg};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 6px 0px;
        }}
        QMenu#ChromeMenu::item {{
            padding: 6px 24px 6px 16px;
            font-size: 13px;
        }}
        QMenu#ChromeMenu::item:selected {{
            background-color: {menu_sel_bg};
        }}
        QMenu#ChromeMenu::separator {{
            height: 1px;
            background-color: {border};
            margin: 4px 0px;
        }}
    """


class _OmniboxInput(QLineEdit):
    """Line edit that notifies its parent frame when focus changes."""

    focus_changed = pyqtSignal(bool)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.focus_changed.emit(True)
        # Select all text like Chrome when clicking into the address bar.
        self.selectAll()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.focus_changed.emit(False)


class ChromeToolbar(QWidget):
    """A modern Chrome-style navigation bar and omnibox."""

    HEIGHT = 42

    def __init__(self, *, win_id: int, private: bool = False,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName('ChromeToolbar')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(self.HEIGHT)

        self._win_id = win_id
        self._private = private
        self._loading = False
        self._current_url = QUrl()

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(4)

        self.back_btn = self._make_nav_button('\u2190', 'Back')
        self.forward_btn = self._make_nav_button('\u2192', 'Forward')
        self.reload_btn = self._make_nav_button('\u21bb', 'Reload')
        self.home_btn = self._make_nav_button('\u2302', 'Home')

        self.back_btn.clicked.connect(self._on_back)
        self.forward_btn.clicked.connect(self._on_forward)
        self.reload_btn.clicked.connect(self._on_reload_or_stop)
        self.home_btn.clicked.connect(self._on_home)

        layout.addWidget(self.back_btn)
        layout.addWidget(self.forward_btn)
        layout.addWidget(self.reload_btn)
        layout.addWidget(self.home_btn)

        # Omnibox pill container
        self._omnibox = QFrame(self)
        self._omnibox.setObjectName('ChromeOmnibox')
        self._omnibox.setProperty('focused', False)
        self._omnibox.setFixedHeight(32)
        self._omnibox.setSizePolicy(QSizePolicy.Policy.Expanding,
                                    QSizePolicy.Policy.Fixed)

        omni_layout = QHBoxLayout(self._omnibox)
        omni_layout.setContentsMargins(10, 0, 10, 0)
        omni_layout.setSpacing(4)

        self._security_icon = self._make_nav_button('\u24d8', 'Site permissions')
        self._security_icon.setObjectName('ChromeSecurityIcon')
        self._security_icon.setToolTip('Site information')

        self.url_input = _OmniboxInput(self._omnibox)
        self.url_input.setObjectName('ChromeAddressInput')
        self.url_input.setPlaceholderText('Search or type a URL')
        self.url_input.returnPressed.connect(self._on_address_submitted)
        self.url_input.focus_changed.connect(self._on_omnibox_focus_changed)

        self._security_icon.setFixedHeight(24)
        self._security_icon.setMinimumWidth(24)
        omni_layout.addWidget(self._security_icon)
        self._security_icon.setCursor(Qt.CursorShape.PointingHandCursor)
        self._security_icon.setToolTip('Site permissions')
        self._security_icon.clicked.connect(self._show_site_permissions_menu)
        omni_layout.addWidget(self.url_input)
        layout.addWidget(self._omnibox, 1)

        # Chrome-style Extensions shortcut right after the URL bar (outside omnibox)
        self.extensions_btn = self._make_nav_button('\U0001f9e9', 'Extensions (Ctrl+Shift+E)')
        self.extensions_btn.clicked.connect(self._show_extensions_menu)
        layout.addWidget(self.extensions_btn)

        # Chrome-style Recent Downloads popover button
        self.downloads_btn = self._make_nav_button('\u2b07', 'Recent downloads (Ctrl+J)')
        self.downloads_btn.clicked.connect(self._show_downloads_menu)
        layout.addWidget(self.downloads_btn)

        # Overflow / Chrome menu button
        self.menu_btn = self._make_nav_button('\u22ee', 'Menu')
        self.menu_btn.clicked.connect(self._show_menu)
        layout.addWidget(self.menu_btn)

        self.setStyleSheet(_toolbar_stylesheet(private=private))

    def _make_nav_button(self, text: str, tooltip: str) -> QToolButton:
        btn = QToolButton(self)
        btn.setObjectName('ChromeNavBtn')
        btn.setText(text)
        btn.setToolTip(tooltip)
        btn.setFixedSize(QSize(30, 30))
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        return btn

    def _tabbed_browser(self):
        return objreg.get('tabbed-browser', scope='window',
                          window=self._win_id)

    def _current_tab(self):
        try:
            return self._tabbed_browser().widget.currentWidget()
        except KeyError:
            return None

    def _update_nav_enabled(self, tab) -> None:
        if tab is None:
            self.back_btn.setEnabled(False)
            self.forward_btn.setEnabled(False)
            return
        try:
            self.back_btn.setEnabled(tab.history.can_go_back())
            self.forward_btn.setEnabled(tab.history.can_go_forward())
        except Exception:  # pragma: no cover - safety during teardown
            self.back_btn.setEnabled(True)
            self.forward_btn.setEnabled(True)

    @pyqtSlot(bool)
    def _on_omnibox_focus_changed(self, focused: bool) -> None:
        self._omnibox.setProperty('focused', focused)
        style = self._omnibox.style()
        if style is not None:
            style.unpolish(self._omnibox)
            style.polish(self._omnibox)
        if not focused:
            self.set_url(self._current_url)

    @pyqtSlot(QUrl)
    def set_url(self, url: QUrl) -> None:
        """Update the displayed URL and security icon."""
        self._current_url = url
        if not self.url_input.hasFocus():
            self.url_input.setText(url.toDisplayString())
            self.url_input.setCursorPosition(0)

        scheme = url.scheme().lower()
        if scheme == 'https':
            self._security_icon.setText('\U0001f512')
            self._security_icon.setToolTip('Connection is secure (HTTPS)')
        elif scheme in ('http', 'ftp'):
            self._security_icon.setText('\u24d8')
            self._security_icon.setToolTip('Connection is not secure')
        else:
            self._security_icon.setText('\U0001f50d')
            self._security_icon.setToolTip('Internal page or search')

        self._update_nav_enabled(self._current_tab())

    @pyqtSlot()
    def on_load_started(self) -> None:
        self._loading = True
        self.reload_btn.setText('\u2715')
        self.reload_btn.setToolTip('Stop')

    @pyqtSlot(bool)
    def on_load_finished(self, _ok: bool = True) -> None:
        self._loading = False
        self.reload_btn.setText('\u21bb')
        self.reload_btn.setToolTip('Reload')
        self._update_nav_enabled(self._current_tab())

    def on_current_tab_changed(self, tab) -> None:
        if tab is None:
            self.set_url(QUrl())
            return
        self.set_url(tab.url())
        if tab.load_status() == usertypes.LoadStatus.loading:
            self.on_load_started()
        else:
            self.on_load_finished()
        self._update_nav_enabled(tab)

    @pyqtSlot()
    def _on_back(self) -> None:
        tab = self._current_tab()
        if tab is not None:
            tab.history.back()

    @pyqtSlot()
    def _on_forward(self) -> None:
        tab = self._current_tab()
        if tab is not None:
            tab.history.forward()

    @pyqtSlot()
    def _on_reload_or_stop(self) -> None:
        tab = self._current_tab()
        if tab is None:
            return
        if self._loading:
            tab.stop()
        else:
            tab.reload()

    @pyqtSlot()

    def _set_site_permission(self, option: str, value: str) -> None:
        tab = self._current_tab()
        if tab is None:
            return
        url = tab.url()
        if not url.isValid() or not url.host():
            return
        pattern = urlmatch.UrlPattern(f'*://{url.host()}/*')
        if option == 'content.cookies.accept':
            config.instance.set_obj(option, value, pattern=pattern)
        else:
            config.instance.set_obj(option, value == 'allow', pattern=pattern)
        tab.reload()

    @pyqtSlot()
    def _show_site_permissions_menu(self) -> None:
        tab = self._current_tab()
        url = tab.url() if tab is not None else QUrl()
        host = url.host() if url.isValid() else ''
        menu = QMenu(self)
        header = menu.addAction(host or 'Site permissions')
        header.setEnabled(False)
        menu.addSeparator()

        perms = [
            ('Notifications', 'content.notifications.enabled'),
            ('JavaScript', 'content.javascript.enabled'),
            ('Images', 'content.images'),
            ('Cookies', 'content.cookies.accept'),
            ('Popups', 'content.javascript.can_open_popups'),
        ]
        for label, opt in perms:
            sub = menu.addMenu(label)
            if opt == 'content.cookies.accept':
                for mode in ('all', 'no-3rdparty', 'never'):
                    act = sub.addAction(mode)
                    act.triggered.connect(lambda _=False, o=opt, m=mode: self._set_site_permission(o, m))
            else:
                for state in ('allow', 'block'):
                    act = sub.addAction(state)
                    act.triggered.connect(lambda _=False, o=opt, s=state: self._set_site_permission(o, s))

        menu.exec(self._security_icon.mapToGlobal(
            self._security_icon.rect().bottomLeft()
        ))

    def _on_home(self) -> None:
        pages = config.val.url.start_pages
        target = pages[0] if pages else config.val.url.default_page
        self._tabbed_browser().load_url(target, False)

    @pyqtSlot()
    def _on_address_submitted(self) -> None:
        text = self.url_input.text().strip()
        if not text:
            return
        try:
            url = urlutils.fuzzy_url(text)
        except urlutils.InvalidUrlError as err:
            log.misc.debug("Invalid URL entered in omnibox: %s", err)
            return
        self._tabbed_browser().load_url(url, False)
        tab = self._current_tab()
        if tab is not None:
            tab.setFocus()

    def _open_new_window(self, *, private: bool = False) -> None:
        from qutebrowser.mainwindow import mainwindow
        win = mainwindow.MainWindow(private=private)
        win.show()
        win.tabbed_browser.tabopen(config.val.url.default_page)

    def _run_cmd(self, command: str) -> None:
        if command == 'new-tab':
            self._tabbed_browser().tabopen(config.val.url.default_page)
        elif command == 'new-window':
            self._open_new_window(private=False)
        elif command == 'new-private-window':
            self._open_new_window(private=True)
        elif command == 'bookmarks':
            self._tabbed_browser().tabopen(QUrl('qute://bookmarks'))
        elif command == 'history':
            self._tabbed_browser().tabopen(QUrl('qute://history'))
        elif command == 'downloads':
            self._tabbed_browser().tabopen(QUrl('qute://downloads'))
        elif command == 'settings':
            self._tabbed_browser().tabopen(QUrl('qute://settings'))
        elif command == 'flags':
            self._tabbed_browser().tabopen(QUrl('qute://flags'))
        elif command == 'extensions':
            self._tabbed_browser().tabopen(QUrl('qute://extensions'))
        elif command == 'toggle-statusbar':
            cur = config.val.statusbar.show
            config.instance.set_obj(
                'statusbar.show', 'in-mode' if cur == 'always' else 'always')
        elif command == 'quit':
            window = objreg.get('main-window', scope='window',
                                window=self._win_id)
            window.close()

    def _open_extension_popup(self, popup_url: str) -> None:
        url = QUrl(popup_url)
        if not url.isValid():
            return
        try:
            from qutebrowser.qt.webenginewidgets import QWebEngineView
            from qutebrowser.browser.webengine import webenginesettings
            profile = (webenginesettings.private_profile
                       if self._private and webenginesettings.private_profile is not None
                       else webenginesettings.default_profile)
            view = QWebEngineView()
            view.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            view.setWindowTitle(f"Extension Popup - {url.host() or url.scheme()}")
            view.resize(420, 560)
            if profile is not None:
                from qutebrowser.qt.webenginecore import QWebEnginePage
                page = QWebEnginePage(profile, view)
                view.setPage(page)
            view.load(url)
            view.show()
            if not hasattr(self, '_ext_popups'):
                self._ext_popups = []
            self._ext_popups.append(view)
            view.destroyed.connect(
                lambda _=None, v=view: self._ext_popups.remove(v) if v in self._ext_popups else None
            )
        except Exception as err:
            log.extensions.warning(f"Popup window failed, falling back to tab: {err}")
            self._tabbed_browser().tabopen(url)

    @pyqtSlot()
    def _show_extensions_menu(self) -> None:
        menu = QMenu(self)
        menu.setObjectName('ChromeMenu')
        menu.setStyleSheet(_toolbar_stylesheet(private=self._private))

        header = menu.addAction('Extensions')
        header.setEnabled(False)
        menu.addSeparator()

        items = []
        try:
            from qutebrowser.extensions import webengine_ext
            items = [it for it in webengine_ext.get_controller().list_extensions()
                     if it.get('loaded') or it.get('enabled')]
        except Exception as err:
            log.extensions.warning(f"Failed to list extensions for menu: {err}")

        if not items:
            empty = menu.addAction('No loaded extensions')
            empty.setEnabled(False)
        else:
            for it in items:
                name = it.get('name') or it.get('id') or 'Extension'
                ext_id = it.get('id') or ''
                popup_url = (it.get('popup_url') or '').strip()
                enabled = bool(it.get('enabled'))
                prefix = '\u25cf ' if enabled else '\u25cb '
                if popup_url:
                    act = menu.addAction(f"{prefix}{name}")
                    act.setToolTip(popup_url)
                    act.triggered.connect(
                        lambda _=False, u=popup_url: self._open_extension_popup(u)
                    )
                else:
                    act = menu.addAction(f"{prefix}{name} (no popup)")
                    act.setToolTip(ext_id)
                    act.setEnabled(False)

        menu.addSeparator()
        menu.addAction('Manage extensions\tCtrl+Shift+E',
                       lambda: self._run_cmd('extensions'))

        pos = self.extensions_btn.mapToGlobal(self.extensions_btn.rect().bottomRight())
        pos.setX(pos.x() - menu.sizeHint().width())
        menu.exec(pos)

    @pyqtSlot()
    def _show_downloads_menu(self) -> None:
        menu = QMenu(self)
        menu.setObjectName('ChromeMenu')
        menu.setStyleSheet(_toolbar_stylesheet(private=self._private))

        header = menu.addAction('Recent download history')
        header.setEnabled(False)
        menu.addSeparator()

        items = []
        hist = None
        try:
            from qutebrowser.browser import download_history
            hist = download_history.get_history()
            items = hist.recent(limit=8)
        except Exception as err:
            log.downloads.warning(f"Failed to load recent downloads for menu: {err}")

        if not items or hist is None:
            empty = menu.addAction('No browser downloads yet')
            empty.setEnabled(False)
        else:
            for it in items:
                name = it.get('filename') or 'download'
                status = it.get('status')
                exists = bool(it.get('exists'))
                rid = it.get('id') or ''
                if status == 'in_progress':
                    done = int(it.get('bytes_done') or 0)
                    total = int(it.get('bytes_total') if it.get('bytes_total') is not None else -1)
                    pct = f" {int(min(100, done * 100 / total))}%" if total > 0 else ''
                    label = f"\u23f3 {name}{pct}"
                    act = menu.addAction(label)
                    act.triggered.connect(lambda: self._run_cmd('downloads'))
                elif status == 'completed' and exists:
                    act = menu.addAction(f"\u2713 {name}")
                    act.triggered.connect(
                        lambda _=False, h=hist, r=rid: h.open_file(r)
                    )
                elif status == 'completed':
                    act = menu.addAction(f"\u2713 {name} (removed)")
                    act.setEnabled(False)
                elif status == 'failed':
                    act = menu.addAction(f"\u26a0 {name} (failed)")
                    act.setEnabled(False)
                else:
                    act = menu.addAction(f"\u2715 {name} (cancelled)")
                    act.setEnabled(False)

        menu.addSeparator()
        menu.addAction('Show all downloads\tCtrl+J',
                       lambda: self._run_cmd('downloads'))
        if items and hist is not None:
            menu.addAction('Clear download history',
                           lambda h=hist: h.clear(keep_active=True))

        pos = self.downloads_btn.mapToGlobal(self.downloads_btn.rect().bottomRight())
        pos.setX(pos.x() - menu.sizeHint().width())
        menu.exec(pos)

    @pyqtSlot()
    def _show_menu(self) -> None:
        menu = QMenu(self)
        menu.setObjectName('ChromeMenu')
        menu.setStyleSheet(_toolbar_stylesheet(private=self._private))

        menu.addAction('New tab\tCtrl+T', lambda: self._run_cmd('new-tab'))
        menu.addAction('New window\tCtrl+N',
                       lambda: self._run_cmd('new-window'))
        menu.addAction('New incognito window\tCtrl+Shift+N',
                       lambda: self._run_cmd('new-private-window'))
        menu.addAction('Reload\tCtrl+R', self._on_reload_or_stop)
        menu.addSeparator()
        menu.addAction('Bookmarks', lambda: self._run_cmd('bookmarks'))
        menu.addAction('History\tCtrl+H', lambda: self._run_cmd('history'))
        menu.addAction('Downloads\tCtrl+J', lambda: self._run_cmd('downloads'))
        menu.addSeparator()
        menu.addAction('Toggle statusbar',
                       lambda: self._run_cmd('toggle-statusbar'))
        menu.addAction('Settings', lambda: self._run_cmd('settings'))
        menu.addAction('Flags', lambda: self._run_cmd('flags'))
        menu.addSeparator()
        menu.addAction('Exit\tCtrl+Q', lambda: self._run_cmd('quit'))

        pos = self.menu_btn.mapToGlobal(self.menu_btn.rect().bottomRight())
        pos.setX(pos.x() - menu.sizeHint().width())
        menu.exec(pos)
