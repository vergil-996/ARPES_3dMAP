"""Choose a UI language before storage recovery or plugin activation."""
from __future__ import annotations

import logging
from pathlib import Path

from bandscope.core import i18n
from bandscope.kernel.storage_location import _legacy_content
from bandscope.kernel.storage_paths import old_root


def initialize_language(app, data_root: Path | None, *, installed: bool):
    from PyQt5.QtCore import QLocale
    from bandscope.kernel.lifecycle import KernelSettingsStore
    from bandscope.ui.i18n import install

    legacy = old_root() if data_root is None else Path(data_root)
    # The installed application needs its language even with the data disk disconnected.
    folder = legacy.with_name("BandScopeStorage") if installed else legacy / "settings"
    store = KernelSettingsStore("kernel.language", path=folder / "kernel.language.json")
    requested = store.get("language")
    if requested not in (*i18n.LANGUAGES, i18n.SYSTEM):
        try:
            existing = (installed and (folder / "locations.json").is_file()) or _legacy_content(legacy)
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("Cannot inspect old profile", exc_info=True)
            existing = False
        requested = "zh" if existing else i18n.SYSTEM
    locale = QLocale.system()
    languages = locale.uiLanguages()
    i18n.configure(requested, languages[0] if languages else locale.name(),
                   store.get("publication", "en"))
    # Numerical input/output uses the same decimal dot, independent of UI language.
    QLocale.setDefault(QLocale.c())
    app._bs_language_store = store
    handler = install()
    if handler is not None:
        handler.install_qt_language()
    return store
