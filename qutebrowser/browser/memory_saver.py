# SPDX-FileCopyrightText: Freya Bruhin (The Compiler) <mail@qutebrowser.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Chrome-style tab memory saver (discarding & lazy reload) for qutebrowser."""

import dataclasses
import time
from typing import TYPE_CHECKING

from qutebrowser.qt.core import QObject, QTimer, QUrl, pyqtSlot

from qutebrowser.browser import browsertab
from qutebrowser.config import config
from qutebrowser.utils import log, message, objreg, usertypes

if TYPE_CHECKING:
    from qutebrowser.mainwindow import tabbedbrowser


@dataclasses.dataclass
class _DiscardedTabState:

    """Saved metadata/history for a discarded (unloaded) tab."""

    url: QUrl
    title: str
    history: bytes | None
    pinned: bool
    scroll_pos: tuple[int, int]
    discarded_at: float


class MemorySaver(QObject):

    """Discards inactive tabs to free RAM and reloads them on focus."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._last_active: dict[int, float] = {}
        self._discarded: dict[int, _DiscardedTabState] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(60_000)
        self._timer.timeout.connect(self._check_idle_tabs)

    def start(self) -> None:
        """Start periodic idle-tab evaluation."""
        if not self._timer.isActive():
            self._timer.start()

    def stop(self) -> None:
        """Stop periodic idle-tab evaluation."""
        if self._timer.isActive():
            self._timer.stop()

    def record_activity(self, tab: 'browsertab.AbstractTab') -> None:
        """Update last-active timestamp for a tab."""
        self._last_active[tab.tab_id] = time.monotonic()

    def is_discarded(self, tab: 'browsertab.AbstractTab') -> bool:
        """Return whether a tab is currently discarded."""
        return tab.tab_id in self._discarded

    def cleanup_tab(self, tab_id: int) -> None:
        """Drop tracking state for a closed tab."""
        self._discarded.pop(tab_id, None)
        self._last_active.pop(tab_id, None)

    def _tab_browser(self, tab: 'browsertab.AbstractTab') -> 'tabbedbrowser.TabbedBrowser | None':
        try:
            return objreg.get('tabbed-browser', scope='window', window=tab.win_id)
        except KeyError:
            return None

    def _can_discard(
        self,
        tab: 'browsertab.AbstractTab',
        tb: 'tabbedbrowser.TabbedBrowser',
        *,
        force: bool = False,
    ) -> bool:
        if tab.pending_removal or self.is_discarded(tab):
            return False
        if tb.widget.currentWidget() is tab:
            return False
        if not force:
            if config.val.tabs.memory_saver.skip_pinned and tab.data.pinned:
                return False
            if config.val.tabs.memory_saver.skip_audio and tab.audio.recently_audible:
                return False
            if tab.data.fullscreen:
                return False
        url = tab.url()
        if url.isEmpty() or url.scheme() in ('qute', 'about'):
            return False
        return True

    def discard_tab(self, tab: 'browsertab.AbstractTab', *, force: bool = False) -> bool:
        """Unload a tab's webview state while keeping its tab slot and history."""
        tb = self._tab_browser(tab)
        if tb is None or not self._can_discard(tab, tb, force=force):
            return False

        idx = tb.widget.indexOf(tab)
        if idx == -1:
            return False

        url = tab.url()
        title = tb.widget.page_title(idx) or url.toDisplayString()
        try:
            history_data = tab.history.private_api.serialize()
        except Exception:  # noqa: BLE001
            history_data = None

        scroll = tab.scroller.pos_px()
        state = _DiscardedTabState(
            url=url,
            title=title,
            history=history_data,
            pinned=tab.data.pinned,
            scroll_pos=(scroll.x(), scroll.y()),
            discarded_at=time.monotonic(),
        )
        self._discarded[tab.tab_id] = state

        # Replace the heavy webview in-place with a lightweight placeholder tab
        # so the tab strip, pinned state, and undo/session metadata remain intact.
        placeholder = browsertab.create(
            win_id=tab.win_id,
            private=tab.private_api.is_private if hasattr(tab.private_api, 'is_private') else tb.is_private,
            parent=tb.widget,
        )
        placeholder.data.pinned = tab.data.pinned
        placeholder.data.discarded = True
        placeholder.data.discarded_from_id = tab.tab_id

        # Re-key tracking to the placeholder's tab_id so restoration works seamlessly.
        self._discarded.pop(tab.tab_id, None)
        self._discarded[placeholder.tab_id] = state

        tb._connect_tab_signals(placeholder)
        tb.widget.insertTab(idx, placeholder, title)
        tb.widget.setTabToolTip(idx, f"[Discarded] {title}")
        if tab.data.pinned:
            placeholder.set_pinned(True)

        tab.pending_removal = True
        tab.private_api.shutdown()
        tb.widget.removeTab(idx + 1)
        tab.deleteLater()

        log.webview.debug(f"MemorySaver discarded tab {placeholder.tab_id} ({url.toString()})")
        return True

    def restore_tab(self, tab: 'browsertab.AbstractTab') -> bool:
        """Reload a previously discarded tab when it is focused."""
        state = self._discarded.pop(tab.tab_id, None)
        if state is None:
            return False

        tab.data.discarded = False
        tab.data.discarded_from_id = None
        if state.history:
            try:
                tab.history.private_api.deserialize(state.history)
            except Exception:  # noqa: BLE001
                tab.load_url(state.url)
        else:
            tab.load_url(state.url)

        def _restore_scroll(ok: bool) -> None:
            self._safe_disconnect(tab, _restore_scroll)
            if ok:
                x, y = state.scroll_pos
                tab.scroller.to_point(tab.scroller.pos_px().__class__(x, y))

        tab.load_finished.connect(_restore_scroll)
        QTimer.singleShot(15_000, lambda: self._safe_disconnect(tab, _restore_scroll))
        log.webview.debug(f"MemorySaver restored tab {tab.tab_id} ({state.url.toString()})")
        return True

    @staticmethod
    def _safe_disconnect(tab: 'browsertab.AbstractTab', slot) -> None:
        try:
            tab.load_finished.disconnect(slot)
        except (TypeError, RuntimeError):
            pass

    @pyqtSlot()
    def _check_idle_tabs(self) -> None:
        if not config.val.tabs.memory_saver.enabled:
            return
        timeout_sec = config.val.tabs.memory_saver.idle_timeout * 60
        if timeout_sec <= 0:
            return
        now = time.monotonic()
        for win_id in list(objreg.window_registry):
            try:
                tb = objreg.get('tabbed-browser', scope='window', window=win_id)
            except KeyError:
                continue
            current = tb.widget.currentWidget()
            for tab in tb.widgets():
                if tab is current:
                    continue
                last = self._last_active.get(tab.tab_id, now)
                if now - last >= timeout_sec:
                    self.discard_tab(tab)

    def discard_inactive_tabs(self, win_id: int, *, force: bool = False) -> int:
        """Discard all eligible background tabs in the given window."""
        tb = objreg.get('tabbed-browser', scope='window', window=win_id)
        current = tb.widget.currentWidget()
        count = 0
        for tab in tb.widgets():
            if tab is current:
                continue
            if self.discard_tab(tab, force=force):
                count += 1
        message.info(f"Discarded {count} inactive tab(s) to free memory.")
        return count


def init() -> MemorySaver:
    """Initialize and register the global MemorySaver instance."""
    saver = MemorySaver()
    objreg.register('memory-saver', saver)
    saver.start()
    return saver
