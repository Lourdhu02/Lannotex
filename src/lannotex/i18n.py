"""Interface translation.

Source strings are English. ``tr()`` looks them up in the Qt catalogue for the chosen language,
so with no catalogue installed every string comes back unchanged. ``N_()`` only marks a string
for extraction, for text that is defined in one place and translated where it is shown.

Catalogues live in ``lannotex/locale`` as Qt ``.ts`` sources and compiled ``.qm`` files; see
``scripts/i18n.py`` and the translation section of CONTRIBUTING.md. Command-line output and
exported files stay in English, so scripts and datasets do not depend on the user's language.
"""
from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QLibraryInfo, QLocale, QSettings, QTranslator

CONTEXT = 'Lannotex'
# Codes are Qt locale names. Each name is written in its own language, so anyone can find theirs.
LANGUAGES = {'en': 'English', 'ja': '日本語', 'zh_CN': '简体中文'}
LOCALE_DIR = Path(__file__).with_name('locale')
_installed: list[QTranslator] = []


def tr(text: str) -> str:
    """The translation of ``text`` in the installed language, or ``text`` itself."""
    return QCoreApplication.translate(CONTEXT, text)


def N_(text: str) -> str:
    """Mark ``text`` for the catalogue without translating it here."""
    return text


def settings() -> QSettings:
    return QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, 'Lannotex', 'Desktop')


def choose(preference: str | None, system: Iterable[str]) -> str:
    """The language to use: an explicit choice if it is known, else the first system match."""
    if preference in LANGUAGES: return preference
    for name in system:
        parts = name.replace('_', '-').split('-')
        if parts[0] == 'en': return 'en'
        if parts[0] == 'ja': return 'ja'
        # Simplified Chinese only. Traditional Chinese users are better served by English than by
        # characters they do not use, until a zh_TW catalogue exists.
        if parts[0] == 'zh' and not {'Hant', 'TW', 'HK', 'MO'} & set(parts[1:]): return 'zh_CN'
    return 'en'


def install(app: QCoreApplication, preference: str | None = None) -> str:
    """Load the catalogue for the chosen language into ``app`` and return its code.

    The choice comes from ``preference``, then ``LANNOTEX_LANG``, then the saved setting, then the
    system language. Qt's own catalogue is loaded too, so standard buttons such as Cancel match.
    """
    for translator in _installed: app.removeTranslator(translator)
    _installed.clear()
    if preference is None: preference = os.environ.get('LANNOTEX_LANG') or str(settings().value('language', 'system'))
    code = choose(preference, QLocale.system().uiLanguages())
    if code == 'en': return code
    ours = QTranslator(app)
    if not ours.load(str(LOCALE_DIR / f'lannotex_{code}.qm')): return 'en'
    app.installTranslator(ours); _installed.append(ours)
    qt = QTranslator(app)
    if qt.load(f'qtbase_{code}', QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(qt); _installed.append(qt)
    return code
