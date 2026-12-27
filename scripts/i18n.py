"""Keep the interface translations in step with the source.

    python scripts/i18n.py extract    # add new strings to every catalogue, mark removed ones obsolete
    python scripts/i18n.py compile    # build the .qm files the app loads
    python scripts/i18n.py check      # exit 1 if a catalogue is stale or has untranslated strings

Strings are collected from ``tr('...')`` and ``N_('...')`` calls in ``src/lannotex``. The
catalogues are Qt ``.ts`` files, so translators can edit them in Qt Linguist or any text editor.
"""
from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'src' / 'lannotex'
LOCALE = SOURCE / 'locale'
CONTEXT = 'Lannotex'
CODES = ('ja', 'zh_CN')


def collect() -> dict[str, list[str]]:
    """Every marked string, mapped to the places it appears, in first-seen order."""
    found: dict[str, list[str]] = {}
    for path in sorted(SOURCE.glob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ('tr', 'N_')
                    and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                found.setdefault(node.args[0].value, []).append(f'{path.name}:{node.lineno}')
    return found


def read(path: Path) -> dict[str, str]:
    if not path.exists(): return {}
    tree = ET.parse(path)
    return {m.findtext('source', ''): m.findtext('translation', '') or ''
            for m in tree.iter('message') if (m.find('translation') is None or m.find('translation').get('type') != 'obsolete')}


def write(path: Path, code: str, strings: dict[str, list[str]], known: dict[str, str]) -> None:
    ts = ET.Element('TS', version='2.1', language=code)
    context = ET.SubElement(ts, 'context'); ET.SubElement(context, 'name').text = CONTEXT
    for source, places in strings.items():
        message = ET.SubElement(context, 'message')
        for place in places[:3]:
            name, line = place.split(':'); ET.SubElement(message, 'location', filename=f'../{name}', line=line)
        ET.SubElement(message, 'source').text = source
        translation = ET.SubElement(message, 'translation')
        if known.get(source): translation.text = known[source]
        else: translation.set('type', 'unfinished')
    for source, text in known.items():
        if source not in strings and text:
            message = ET.SubElement(context, 'message'); ET.SubElement(message, 'source').text = source
            ET.SubElement(message, 'translation', type='obsolete').text = text
    ET.indent(ts)
    path.write_text('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE TS>\n'
                    + ET.tostring(ts, encoding='unicode') + '\n', encoding='utf-8')


def lrelease() -> str:
    import PySide6
    suffix = '.exe' if sys.platform == 'win32' else ''
    bundled = Path(PySide6.__file__).parent / f'lrelease{suffix}'
    tool = str(bundled) if bundled.is_file() else shutil.which('pyside6-lrelease') or shutil.which('lrelease')
    if not tool: sys.exit('lrelease not found; install the dev extras: pip install -e ".[dev]"')
    return tool


def stale(code: str, strings: dict[str, list[str]]) -> list[str]:
    """Problems with one catalogue: untranslated strings, or a .qm that disagrees with its .ts."""
    from PySide6.QtCore import QTranslator
    known = read(LOCALE / f'lannotex_{code}.ts')
    problems = []
    missing = [s for s in strings if not known.get(s)]
    if missing: problems.append(f'{code}: {len(missing)} untranslated, e.g. {missing[0]!r}')
    compiled = QTranslator()
    if not compiled.load(str(LOCALE / f'lannotex_{code}.qm')): return problems + [f'{code}: no compiled catalogue']
    wrong = [s for s in strings if known.get(s) and compiled.translate(CONTEXT, s) != known[s]]
    if wrong: problems.append(f'{code}: lannotex_{code}.qm is out of date ({wrong[0]!r}); run compile')
    return problems


def compile_to(folder: Path) -> None:
    for code in CODES:
        subprocess.run([lrelease(), '-silent', str(LOCALE / f'lannotex_{code}.ts'),
                        '-qm', str(folder / f'lannotex_{code}.qm')], check=True)


def main(command: str) -> int:
    strings = collect()
    if command == 'extract':
        LOCALE.mkdir(exist_ok=True)
        for code in CODES:
            path = LOCALE / f'lannotex_{code}.ts'; write(path, code, strings, read(path))
        print(f'{len(strings)} strings in {len(CODES)} catalogues'); return 0
    if command == 'compile':
        compile_to(LOCALE); return 0
    if command == 'check':
        problems = [problem for code in CODES for problem in stale(code, strings)]
        print('\n'.join(problems) or 'Catalogues are complete and compiled.'); return 1 if problems else 0
    print(__doc__); return 2


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else ''))
