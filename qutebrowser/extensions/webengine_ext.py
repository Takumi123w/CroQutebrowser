# SPDX-FileCopyrightText: Freya Bruhin (The Compiler) <mail@qutebrowser.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""QtWebEngine browser extension manager integration for qutebrowser."""

import hashlib
import io
import json
import pathlib
import struct
import zipfile
from dataclasses import dataclass, asdict
from typing import Any

from qutebrowser.qt.core import QObject, QUrl, pyqtSignal, pyqtSlot
from qutebrowser.qt.webenginecore import (
    QWebEngineExtensionInfo,
    QWebEngineExtensionManager,
    QWebEngineProfile,
)

from qutebrowser.api import cmdutils
from qutebrowser.browser.webengine import webenginesettings
from qutebrowser.utils import log, message, standarddir, usertypes


@dataclass
class ExtensionRecord:
    """Persisted metadata for a user-managed WebEngine extension."""

    path: str
    enabled: bool = True
    ext_id: str = ""
    name: str = ""


_CRX_MAGIC = b"Cr24"


def _has_service_worker(path_str: str) -> bool:
    """Return True if the unpacked extension's manifest uses background.service_worker."""
    if not path_str:
        return False
    manifest_path = pathlib.Path(path_str) / "manifest.json"
    if not manifest_path.is_file():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    bg = manifest.get("background")
    return isinstance(bg, dict) and bool(bg.get("service_worker"))


def _is_crx_file(path: pathlib.Path) -> bool:
    """Return True if path has a .crx suffix or starts with CRX magic bytes."""
    if path.suffix.lower() == ".crx":
        return True
    try:
        with path.open("rb") as fh:
            return fh.read(4) == _CRX_MAGIC
    except OSError:
        return False


def _extract_crx_zip_bytes(data: bytes) -> bytes:
    """Strip CRX2/CRX3 header from a CRX archive and return the inner ZIP bytes."""
    if len(data) < 12 or data[:4] != _CRX_MAGIC:
        raise ValueError("Not a valid CRX file (missing Cr24 header)")

    (version,) = struct.unpack("<I", data[4:8])
    if version == 3:
        (header_len,) = struct.unpack("<I", data[8:12])
        offset = 12 + header_len
    elif version == 2:
        if len(data) < 16:
            raise ValueError("Truncated CRX2 header")
        pub_key_len, sig_len = struct.unpack("<II", data[8:16])
        offset = 16 + pub_key_len + sig_len
    else:
        raise ValueError(f"Unsupported CRX format version: {version}")

    if offset >= len(data):
        raise ValueError("CRX header length exceeds file size")

    zip_bytes = data[offset:]
    if not zipfile.is_zipfile(io.BytesIO(zip_bytes)):
        raise ValueError("CRX payload is not a valid ZIP archive")
    return zip_bytes


def _extract_archive_to_dir(path: pathlib.Path, out_root: pathlib.Path) -> pathlib.Path:
    """Extract a .crx or .zip extension archive safely into an unpacked directory.

    QtWebEngine 6.11's installExtension() path crashes on some MV3 extensions,
    whereas loading the extracted directory via loadExtension() runs stably.
    """
    data = path.read_bytes()
    if data[:4] == _CRX_MAGIC:
        zip_bytes = _extract_crx_zip_bytes(data)
    elif zipfile.is_zipfile(io.BytesIO(data)):
        zip_bytes = data
    else:
        raise ValueError(f"File is neither a valid CRX nor ZIP archive: {path}")

    digest = hashlib.sha256(zip_bytes).hexdigest()[:12]
    target_dir = out_root / f"{path.stem}-{digest}"

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        if "manifest.json" not in names:
            raise ValueError("Archive does not contain a root manifest.json")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        mv = manifest.get("manifest_version")
        if isinstance(mv, int) and mv < 3:
            raise ValueError(
                f"Unsupported manifest version ({mv}); QtWebEngine 6.11 requires Manifest V3"
            )

        if not (target_dir / "manifest.json").exists():
            out_root.mkdir(parents=True, exist_ok=True)
            target_dir.mkdir(parents=True, exist_ok=True)
            resolved_root = target_dir.resolve()
            for member in zf.infolist():
                dest = (target_dir / member.filename).resolve()
                if resolved_root not in dest.parents and dest != resolved_root:
                    raise ValueError(f"Unsafe archive entry path: {member.filename}")
                if member.is_dir():
                    dest.mkdir(parents=True, exist_ok=True)
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(member, "r") as src, dest.open("wb") as dst:
                        dst.write(src.read())

    return target_dir


class WebEngineExtensionController(QObject):
    """Wraps QWebEngineExtensionManager for qutebrowser profiles."""

    extensions_changed = pyqtSignal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._records: dict[str, ExtensionRecord] = {}
        self._pending_install_paths: list[pathlib.Path] = []
        self._store_path = pathlib.Path(standarddir.data()) / "webengine_extensions.json"
        self._unpacked_dir = pathlib.Path(standarddir.data()) / "webengine_extensions_unpacked"
        self._load_store()

    def _load_store(self) -> None:
        if not self._store_path.exists():
            return
        try:
            data = json.loads(self._store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            log.extensions.warning(f"Failed to read extension store: {err}")
            return
        if not isinstance(data, list):
            return
        for item in data:
            if isinstance(item, dict) and item.get("path"):
                rec = ExtensionRecord(
                    path=str(item["path"]),
                    enabled=bool(item.get("enabled", True)),
                    ext_id=str(item.get("ext_id", "")),
                    name=str(item.get("name", "")),
                )
                self._records[rec.path] = rec

    def _save_store(self) -> None:
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            payload = [asdict(r) for r in self._records.values()]
            self._store_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError as err:
            log.extensions.warning(f"Failed to save extension store: {err}")

    def _manager(self, private: bool = False) -> QWebEngineExtensionManager | None:
        profile: QWebEngineProfile | None = (
            webenginesettings.private_profile
            if private
            else webenginesettings.default_profile
        )
        if profile is None:
            return None
        if profile.isOffTheRecord() and not private:
            return None
        try:
            mgr = profile.extensionManager()
        except AttributeError:
            return None
        return mgr

    def attach_profile(self, profile: QWebEngineProfile, *, is_private: bool = False) -> None:
        """Connect signals and restore persisted extensions for a profile."""
        if is_private or profile.isOffTheRecord():
            return
        try:
            mgr = profile.extensionManager()
        except AttributeError:
            log.extensions.debug("QWebEngineExtensionManager unavailable in this Qt build")
            return
        if mgr is None:
            return

        mgr.loadFinished.connect(self._on_load_finished)
        mgr.installFinished.connect(self._on_install_finished)
        mgr.uninstallFinished.connect(self._on_uninstall_finished)

        already_loaded_paths = {
            (info.path().toLocalFile() if isinstance(info.path(), QUrl) else str(info.path()))
            for info in mgr.extensions()
        }
        for rec in list(self._records.values()):
            p = pathlib.Path(rec.path)
            if not p.exists():
                continue
            if rec.path in already_loaded_paths:
                continue
            if rec.enabled and p.is_dir():
                mgr.loadExtension(str(p))

    @pyqtSlot(QWebEngineExtensionInfo)
    def _on_load_finished(self, info: QWebEngineExtensionInfo) -> None:
        if not info.isLoaded():
            log.extensions.warning(f"Extension load failed ({info.name()}): {info.error()}")
        else:
            log.extensions.info(f"Loaded extension: {info.name()} [{info.id()}]")
            path_str = info.path().toLocalFile() if isinstance(info.path(), QUrl) else str(info.path())
            if path_str in self._records:
                self._records[path_str].ext_id = info.id()
                self._records[path_str].name = info.name()
                self._save_store()
        self.extensions_changed.emit()

    @pyqtSlot(QWebEngineExtensionInfo)
    def _on_install_finished(self, info: QWebEngineExtensionInfo) -> None:
        if not info.isInstalled():
            err_msg = info.error() or "Unknown error"
            log.extensions.warning(f"Extension install failed ({info.name()}): {err_msg}")
            message.error(f"Extension install failed: {err_msg}")
        else:
            log.extensions.info(f"Installed extension: {info.name()} [{info.id()}]")
            message.info(f"Installed extension: {info.name()}")
            path_str = info.path().toLocalFile() if isinstance(info.path(), QUrl) else str(info.path())
            rec = self._records.get(path_str) or ExtensionRecord(path=path_str, enabled=True)
            rec.ext_id = info.id()
            rec.name = info.name()
            self._records[path_str] = rec
            self._save_store()
        self.extensions_changed.emit()

    @pyqtSlot(QWebEngineExtensionInfo)
    def _on_uninstall_finished(self, info: QWebEngineExtensionInfo) -> None:
        log.extensions.info(f"Uninstalled extension: {info.name()} [{info.id()}]")
        self.extensions_changed.emit()

    def list_extensions(self) -> list[dict[str, Any]]:
        """Return combined live manager entries and persisted records."""
        mgr = self._manager(private=False)
        live_by_id: dict[str, QWebEngineExtensionInfo] = {}
        result: list[dict[str, Any]] = []
        if mgr is not None:
            for info in mgr.extensions():
                live_by_id[info.id()] = info
                path_str = info.path().toLocalFile() if isinstance(info.path(), QUrl) else str(info.path())
                popup_url = info.actionPopupUrl().toString() if hasattr(info, "actionPopupUrl") else ""
                result.append({
                    "id": info.id(),
                    "name": info.name(),
                    "description": info.description(),
                    "path": path_str,
                    "enabled": bool(info.isEnabled()),
                    "installed": bool(info.isInstalled()),
                    "loaded": bool(info.isLoaded()),
                    "error": info.error(),
                    "popup_url": popup_url,
                })
        return result

    def load_unpacked(self, path: str) -> bool:
        mgr = self._manager(private=False)
        if mgr is None:
            return False
        resolved_path = pathlib.Path(path).expanduser().resolve()
        if resolved_path.is_file():
            return self.install_package(str(resolved_path))
        resolved = str(resolved_path)
        self._records[resolved] = ExtensionRecord(path=resolved, enabled=True)
        self._save_store()
        mgr.loadExtension(resolved)
        return True

    def install_package(self, path: str) -> bool:
        mgr = self._manager(private=False)
        if mgr is None:
            return False
        resolved_path = pathlib.Path(path).expanduser().resolve()
        if not resolved_path.exists():
            log.extensions.warning(f"Extension path does not exist: {resolved_path}")
            message.error(f"Extension not found: {resolved_path}")
            return False
        if resolved_path.is_dir():
            return self.load_unpacked(str(resolved_path))
        try:
            unpacked_dir = _extract_archive_to_dir(resolved_path, self._unpacked_dir)
        except (OSError, ValueError, zipfile.BadZipFile) as err:
            log.extensions.warning(f"Failed to prepare CRX/archive {resolved_path}: {err}")
            message.error(f"Extension install failed: {err}")
            return False
        log.extensions.info(f"Extracted extension package to {unpacked_dir}")
        unpacked_str = str(unpacked_dir)
        self._records[unpacked_str] = ExtensionRecord(path=unpacked_str, enabled=True)
        self._save_store()
        mgr.loadExtension(unpacked_str)
        return True

    def set_enabled(self, ext_id: str, enabled: bool) -> bool:
        mgr = self._manager(private=False)
        if mgr is None:
            return False
        for info in mgr.extensions():
            if info.id() == ext_id:
                path_str = info.path().toLocalFile() if isinstance(info.path(), QUrl) else str(info.path())
                if enabled and _has_service_worker(path_str):
                    name = info.name() or ext_id
                    msg = (
                        f"Cannot enable '{name}': QtWebEngine 6.11 crashes when enabling "
                        "extensions that use background.service_worker."
                    )
                    log.extensions.warning(msg)
                    message.warning(msg)
                    return False
                if path_str in self._records:
                    self._records[path_str].enabled = enabled
                    self._save_store()
                try:
                    mgr.setExtensionEnabled(info, enabled)
                except Exception as err:
                    log.extensions.warning(f"setExtensionEnabled failed, falling back to unload: {err}")
                    if not enabled:
                        mgr.unloadExtension(info)
                self.extensions_changed.emit()
                return True
        return False

    def uninstall(self, ext_id: str) -> bool:
        import shutil
        mgr = self._manager(private=False)
        if mgr is None:
            return False
        for info in mgr.extensions():
            if info.id() == ext_id:
                path_str = info.path().toLocalFile() if isinstance(info.path(), QUrl) else str(info.path())
                self._records.pop(path_str, None)
                self._save_store()
                if info.isInstalled():
                    mgr.uninstallExtension(info)
                else:
                    mgr.unloadExtension(info)
                try:
                    p = pathlib.Path(path_str).resolve()
                    if self._unpacked_dir.resolve() in p.parents and p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                except OSError:
                    pass
                self.extensions_changed.emit()
                return True
        return False


_controller: WebEngineExtensionController | None = None


def get_controller() -> WebEngineExtensionController:
    global _controller
    if _controller is None:
        _controller = WebEngineExtensionController()
    return _controller


def open_crx_and_show(path: str) -> bool:
    """Install a local .crx package and open qute://extensions to show status."""
    from qutebrowser.utils import objreg

    ok = get_controller().install_package(path)
    win = objreg.get("last-focused-main-window", scope="global", default=None)
    if win is not None:
        try:
            tb = objreg.get("tabbed-browser", scope="window", window=win.win_id)
            cur = tb.widget.currentWidget()
            if cur is None or cur.url().toString().rstrip('/') != 'qute://extensions':
                tb.tabopen(QUrl("qute://extensions"), background=False)
        except KeyError:
            pass
    return ok


@cmdutils.register(name="extension-load")
def extension_load(path: str) -> None:
    """Load an unpacked browser extension directory via QtWebEngine."""
    if not get_controller().load_unpacked(path):
        message.error("Extension manager unavailable on current profile")
    else:
        message.info(f"Loading extension from {path}")


@cmdutils.register(name="extension-install")
def extension_install(path: str) -> None:
    """Install a packaged (.crx / archive) extension via QtWebEngine."""
    if not get_controller().install_package(path):
        message.error("Extension manager unavailable on current profile")
    else:
        message.info(f"Installing extension from {path}")


@cmdutils.register(name="extension-list")
def extension_list() -> None:
    """List loaded/installed QtWebEngine extensions."""
    items = get_controller().list_extensions()
    if not items:
        message.info("No QtWebEngine extensions loaded")
        return
    lines = [
        f"{'[ON]' if it['enabled'] else '[OFF]'} {it['name']} ({it['id']}) - {it['path']}"
        for it in items
    ]
    message.info("\n".join(lines))


@cmdutils.register(name="extension-enable")
def extension_enable(ext_id: str, enabled: bool = True) -> None:
    """Enable or disable a QtWebEngine extension by ID."""
    if not get_controller().set_enabled(ext_id, enabled):
        message.error(f"Extension not found: {ext_id}")


@cmdutils.register(name="extension-uninstall")
def extension_uninstall(ext_id: str) -> None:
    """Uninstall a QtWebEngine extension by ID."""
    if not get_controller().uninstall(ext_id):
        message.error(f"Extension not found: {ext_id}")


@cmdutils.register(name="extensions-page")
def extensions_page(tab: bool = True) -> None:
    """Open Chrome-style qute://extensions manager."""
    from qutebrowser.misc import objects
    from qutebrowser.utils import objreg

    win = objreg.get("last-focused-main-window", scope="global", default=None)
    if win is None:
        return
    cmd = f"open -t qute://extensions" if tab else "open qute://extensions"
    dispatcher = objreg.get("command-dispatcher", scope="window", window=win.win_id)
    dispatcher.run_command(cmd)
