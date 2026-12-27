# Contributing to Lannotex

Thanks for helping make Lannotex better! This project is local-first and
privacy-first — keep those values in mind in every change you make.

## Development setup

```bash
git clone https://github.com/Lourdhu02/Lannotex.git
cd Lannotex
python -m venv .venv
source .venv/bin/activate        # Windows: .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .[dev]
```

## Commands

```bash
python -m pytest                 # run the test suite
python -m ruff check src tests   # lint (pyflakes + syntax errors)
lannotex gui --smoke-test        # bounded Qt event-loop smoke test
python -m build                  # build sdist + wheel
```

## Before you open a pull request

1. **Tests pass** — `python -m pytest` is green, including any new tests you add.
2. **Lint is clean** — `python -m ruff check src tests` reports nothing.
3. **Focused** — one logical change per PR, with a clear title and description.
4. **Documented** — user-visible changes are noted in `CHANGELOG.md`.

## Project layout

```
src/lannotex/
├── domain.py       # normalized annotation model, geometry validation, undo/redo document
├── storage.py      # SQLite schema + migrations, drafts, transactional writes, backup/restore
├── exporters.py    # Labelme / YOLO / COCO / CSV / JSONL export + import + analysis
├── canvas.py       # native Qt canvas: draw, select, edit, pan, zoom
├── app.py          # main window, menus, dialogs, background job orchestration
├── home.py         # home / recents and pipeline project creation
├── team.py         # authenticated host, client outbox and conflict resolution
├── models.py       # virtualized image list model (8-page cache)
├── workers.py      # cancellable jobs + bounded serial image decoder (96 MB cache)
├── theme.py        # dark / light theme
└── cli.py          # headless command-line interface
```

Documentation lives in `docs/` and builds with `pip install -r docs/requirements.txt && mkdocs serve`.

## Code conventions

- Python 3.11+, `from __future__ import annotations` at the top of modules.
- Keep geometry **normalized (0–1)** in the domain layer; convert only at export.
- Pure logic (domain, storage, exporters) must not import Qt so it stays testable
  and reusable headlessly.
- Follow the existing compact style; the ruff config intentionally tracks
  syntax errors (`E9`) and pyflakes (`F`) rather than fighting over formatting.

## Testing

New behavior should come with tests under `tests/`. Pure functions (geometry
validation, export primitives, storage) are the easiest and most valuable to cover;
UI interactions in `app.py`/`canvas.py` are covered via the smoke test.

## Translations

The interface is available in English, Japanese (`ja`) and Simplified Chinese (`zh_CN`). Command-line
output and exported files stay in English, so scripts and datasets work the same everywhere.

- **Marking text.** Wrap any text the user sees in `tr('…')` from `lannotex.i18n`. For text defined in
  one place and shown in another (a table of names, say), mark it with `N_('…')` and call `tr()` where
  it is displayed. Use `{0}`-style placeholders and `.format()`, never f-strings or `+`, so translators
  can reorder words. A test fails if interface text is left unmarked.
- **Updating catalogues.** After changing interface text, run `python scripts/i18n.py extract`, fill in
  the new entries in `src/lannotex/locale/lannotex_*.ts`, then `python scripts/i18n.py compile`.
  `python scripts/i18n.py check` reports anything untranslated or not compiled; the test suite runs it.
- **Improving a translation.** Edit the `<translation>` text in the `.ts` file, in a text editor or Qt
  Linguist (`pyside6-linguist`), then compile. Keep placeholders such as `{0}` and `{0:,}` exactly as they
  are, and keep `&&` where it appears (it shows as a single `&`).
- **Adding a language.** Add its Qt locale code to `CODES` in `scripts/i18n.py` and to `LANGUAGES` in
  `src/lannotex/i18n.py` (named in its own language), then extract, translate and compile.

To see the app in another language without changing your settings, start it with
`LANNOTEX_LANG=ja lannotex`.

## Reporting issues

- Include your OS, Python version, and Lannotex version (`lannotex --version`).
- For crashes, include the traceback and what you were doing.
- Remember: projects are just folders with a `project.sqlite3` — reproductions are easy.

## Code of conduct

All contributors must follow our [Code of Conduct](CODE_OF_CONDUCT.md).
