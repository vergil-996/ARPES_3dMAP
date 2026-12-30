"""Process display language and offline catalogues. No GUI or file I/O at import."""
from __future__ import annotations

import json
import logging
import string
from pathlib import Path
from typing import Any

from bandscope.core.resources import resource_path

LANGUAGES = {"zh": "简体中文", "en": "English", "de": "Deutsch"}
SYSTEM = "system"
_log = logging.getLogger(__name__)
_language = "zh"
_preference = "zh"
_publication = "en"
_system = "en"


def system_language(locale: str) -> str:
    code = str(locale).lower().replace("-", "_").split("_")[0]
    return code if code in LANGUAGES else "en"


def configure(preference: str, system: str, publication: str = "en") -> None:
    """Resolve user preferences on startup, before creating the main window."""
    global _system
    _system = system_language(system)
    set_language(preference if preference in (*LANGUAGES, SYSTEM) else SYSTEM)
    set_publication_language(publication if isinstance(publication, str) and publication in LANGUAGES else "en")


def set_language(preference: str) -> None:
    global _preference, _language
    if not isinstance(preference, str) or (preference not in LANGUAGES and preference != SYSTEM):
        raise ValueError(preference)
    _preference = preference
    _language = _system if preference == SYSTEM else preference


def current_language() -> str:
    return _language


def language_preference() -> str:
    return _preference


def publication_language() -> str:
    return _publication


def set_publication_language(code: str) -> None:
    global _publication
    if not isinstance(code, str) or code not in LANGUAGES:
        raise ValueError(code)
    _publication = code


def read_catalog(directory: Path, code: str) -> dict[str, str]:
    """Use ordinary data files only, including for disabled plugins."""
    if code not in LANGUAGES:
        return {}
    path = directory / (code + ".json")
    try:
        if path.is_symlink() or directory.is_symlink() or path.stat().st_size > 4 * 1024 * 1024:
            return {}
        content = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(content, dict):
            return {k: v for k, v in content.items() if isinstance(v, str) and v.strip()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        _log.warning("Cannot read translation catalogue %s", path, exc_info=True)
    return {}


class Catalog:
    def __init__(self, directory: Path):
        self.tables = {code: read_catalog(directory, code) for code in LANGUAGES}
        self.keys = {source: key for key, source in self.tables["zh"].items()}

    def lookup(self, source: str, language: str) -> str | None:
        key = self.keys.get(source, source)
        return (self.tables[language].get(key) or self.tables["en"].get(key)
                or self.tables["zh"].get(key))


_common: Catalog | None = None
_plugins: dict[str, dict[object, Catalog]] = {}
_revision = 0


def common_catalog() -> Catalog:
    global _common
    if _common is None:
        _common = Catalog(Path(resource_path("assets/ui/i18n")))
    return _common


def revision() -> int:
    return _revision


def catalogs():
    yield "", common_catalog()
    for name, owners in tuple(_plugins.items()):
        if owners:
            yield name, next(reversed(owners.values()))


def register_catalog(scope: str, directory: Path, owner: object) -> None:
    global _revision
    _plugins.setdefault(scope, {})[owner] = Catalog(Path(directory) / "i18n")
    _revision += 1


def unregister_catalog(scope: str, owner: object) -> None:
    global _revision
    if scope in _plugins and owner in _plugins[scope]:
        del _plugins[scope][owner]
        if not _plugins[scope]:
            del _plugins[scope]
        _revision += 1


def tr(source: str, *, scope: str = "", language: str | None = None, **values: Any) -> str:
    """Translate a keyed message. Only substitute named parameters supplied by the caller."""
    code = language if language in LANGUAGES else _language
    entry = _plugins.get(scope)
    result = next(reversed(entry.values())).lookup(source, code) if entry else None
    if result is None:
        result = common_catalog().lookup(source, code) or source
    if not values:
        return result
    # Neither user-provided text nor plugin catalogues may traverse Python objects.
    def render(pattern):
        for _, field, spec, _ in string.Formatter().parse(pattern):
            if field is not None and (not field.isidentifier() or "{" in spec or len(spec) > 16):
                raise ValueError("Invalid translation parameter")
        return pattern.format_map(values)
    try:
        return render(result)
    except (KeyError, ValueError, TypeError, IndexError):
        try:
            return render(source)
        except (KeyError, ValueError, TypeError, IndexError):
            return source


class LanguageService:
    """Read-only public plugin service. Language selection belongs to the shell."""

    current_language = staticmethod(current_language)
    publication_language = staticmethod(publication_language)
    tr = staticmethod(tr)
