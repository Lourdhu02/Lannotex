"""Interface translations: language choice, catalogue health, and no unmarked interface text."""
import ast
import importlib.util
import os
import tempfile
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('LANNOTEX_CACHE_DIR', tempfile.mkdtemp(prefix='lannotex-cache-'))

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from lannotex import i18n

ROOT = Path(__file__).resolve().parents[1]
GUI = ['app.py', 'home.py', 'canvas.py', 'palette.py', 'models.py', 'widgets.py']
# Qt calls whose string argument is shown to the user, and which positions hold that text.
TEXT_ARGS = {
    'button': [0], 'label': [0], 'text': [0], 'QPushButton': [0], 'QLabel': [0], 'QCheckBox': [0], 'QAction': [0],
    'setText': [0], 'setToolTip': [0], 'setWindowTitle': [0], 'setPlaceholderText': [0], 'setAccessibleName': [0],
    'set_title': [0], 'addMenu': [0], 'notice': [0], 'set_save_state': [0], 'Section': [0], 'addItem': [0],
    'addButton': [0], 'information': [1, 2], 'warning': [1, 2], 'question': [1, 2], 'getText': [1, 2], 'getItem': [1, 2],
    'getExistingDirectory': [1], 'getOpenFileName': [1], 'getOpenFileNames': [1], 'getSaveFileName': [1], 'fail': [0, 1],
    'show_report': [0], 'add': [1],
}
NOT_TEXT = {'Lannotex', 'Lannotex Desktop'}


def load_tool():
    spec = importlib.util.spec_from_file_location('i18n_tool', ROOT / 'scripts' / 'i18n.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def qt(tmp_path_factory):
    app = QApplication.instance() or QApplication([])
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path_factory.mktemp('settings')))
    yield app
    i18n.install(app, 'en')


@pytest.mark.parametrize('preference,system,expected', [
    ('ja', ['en-US'], 'ja'), ('zh_CN', ['en-US'], 'zh_CN'), ('en', ['ja-JP'], 'en'),
    ('system', ['ja-JP', 'en-US'], 'ja'), ('system', ['zh-Hans-CN'], 'zh_CN'), ('system', ['zh-CN'], 'zh_CN'),
    ('system', ['zh-Hant-TW'], 'en'), ('system', ['zh-TW', 'ja-JP'], 'ja'), ('system', ['de-DE', 'fr-FR'], 'en'),
    (None, ['ja_JP'], 'ja'), ('klingon', ['en-GB'], 'en'),
])
def test_language_choice(preference, system, expected):
    assert i18n.choose(preference, system) == expected


def test_catalogues_are_complete_and_compiled():
    tool = load_tool()
    strings = tool.collect()
    assert len(strings) > 300
    assert [p for code in tool.CODES for p in tool.stale(code, strings)] == []


def test_every_language_has_a_catalogue():
    for code in i18n.LANGUAGES:
        if code != 'en': assert (i18n.LOCALE_DIR / f'lannotex_{code}.qm').is_file()


def test_placeholders_survive_translation():
    tool = load_tool()
    import re
    for code in tool.CODES:
        for source, text in tool.read(tool.LOCALE / f'lannotex_{code}.ts').items():
            if not text: continue
            assert sorted(re.findall(r'\{[^}]*\}', source)) == sorted(re.findall(r'\{[^}]*\}', text)), (code, source)


def test_installing_a_language_translates_and_english_restores(qt):
    assert i18n.install(qt, 'ja') == 'ja'
    assert i18n.tr('Save') == '保存' and i18n.tr('Imported {0:,} images').format(1200) == '1,200 枚の画像をインポートしました'
    assert i18n.install(qt, 'zh_CN') == 'zh_CN' and i18n.tr('Export') == '导出'
    assert i18n.install(qt, 'en') == 'en' and i18n.tr('Save') == 'Save'


def test_environment_variable_overrides_the_setting(qt, monkeypatch):
    monkeypatch.setenv('LANNOTEX_LANG', 'ja')
    try: assert i18n.install(qt) == 'ja'
    finally: i18n.install(qt, 'en')


def test_main_window_opens_in_japanese(qt):
    from lannotex.app import Main
    i18n.install(qt, 'ja')
    try:
        w = Main(); w.show(); qt.processEvents()
        menus = [a.text() for a in w.menuBar().actions()]
        assert menus[:3] == ['プロジェクト', '編集', '表示']
        assert w.home.continue_button.text() == '続ける  →'
        assert w.save_button.text() == '保存'
        w.close(); qt.processEvents()
    finally: i18n.install(qt, 'en')


def unmarked(path):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call): continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        for i in TEXT_ARGS.get(name, []):
            if i >= len(node.args): continue
            arg = node.args[i]
            candidates = [arg.body, arg.orelse] if isinstance(arg, ast.IfExp) else [arg]
            for c in candidates:
                literal = c.value if isinstance(c, ast.Constant) and isinstance(c.value, str) else None
                if isinstance(c, ast.JoinedStr):
                    literal = ''.join(v.value for v in c.values if isinstance(v, ast.Constant))
                if literal and any(ch.isalpha() for ch in literal) and literal.strip(' ·●') not in NOT_TEXT:
                    found.append(f'{path.name}:{c.lineno} {literal!r}')
    return found


def test_interface_text_is_marked_for_translation():
    """Wrap new interface text in tr(), or N_() where it is translated later; then run
    `python scripts/i18n.py extract` and add the translations."""
    found = [hit for name in GUI for hit in unmarked(ROOT / 'src' / 'lannotex' / name)]
    assert found == []
