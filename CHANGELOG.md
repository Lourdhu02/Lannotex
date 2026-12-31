# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.2.0] — 2026-12-31

Smart polygon: click an object and a model running on your own computer outlines it.

### Added

- **Smart polygon.** Click an object and a Segment Anything model running on your computer proposes
  its outline; click again to add to it, right-click to leave an area out, `Enter` to add it as a
  polygon. Optional: install `lannotex[ai]` and point Lannotex at a model's encoder and decoder
  `.onnx` files. Nothing is uploaded or downloaded. See the new Smart polygon guide.

## [1.1.0] — 2026-12-27

A headless dataset check for CI, the interface in Japanese and Simplified Chinese, and the first
release with outside contributions.

### Added

- The interface in Japanese and Simplified Chinese. Lannotex follows the system language; choose another
  under Help → Keyboard & preferences. Standard Qt buttons and dialogs follow the same language.
  Command-line output and exported files stay in English, and so, for now, do validation messages and
  progress from background jobs.
- A migration guide for LabelImg datasets and keyboard shortcuts.
- Headless `lannotex validate --strict` for CI, with JSON output and a failure exit code.

### Fixed

- `python -m lannotex` now returns the command's exit code. It exited with 0 even when the
  command failed, so a failed `export` or `import` looked like success to a script.

## [1.0.0] — 2026-12-08

The stability release. Every part of Lannotex was audited by reproducing failures first, and
about eighty confirmed bugs were fixed, each with a regression test. No new feature areas: what
was there now does what it says. The test suite grew from 96 tests to more than 300.

### Changed

- **Exports copy images instead of hard-linking them.** A hard link is the original file under a
  second name, so any tool that rewrote an exported image also rewrote your original. Pass
  `--link` to `lannotex export` to keep the old space-saving behaviour.
- **Detection exports no longer turn annotated images into background.** YOLO boxes writes a
  polygon as its bounding box, and YOLO segments writes a box as a four-corner polygon; both were
  dropped before, leaving an empty label file. Never-annotated images and images with only
  classes are left out of YOLO, COCO and Pascal VOC, and counted in the summary.
- **A save conflict in a solo project opens a choice** — keep my version, use the saved version,
  or cancel — instead of a status message with no way forward.
- Changing the filter or search no longer saves or leaves the open image.
- Redrawing a shape returns to Select and keeps the shape's place in the list. Clicking the
  first point closes a polygon, and Backspace removes the last point.
- `lannotex export`, `import`, `analyze`, `new`, `host` and `invite` report a failure in one line
  with exit code 1 instead of a traceback. `import` exits 1 when nothing was imported and
  something went wrong; `--split` with a format that cannot be split is an error.
- `lannotex host` requires `--cert` and `--key` together, and warns when it serves plain HTTP to
  other computers. Limits: 15 s idle timeout, 8 connections per computer, 64 in total.
- Label names can no longer contain line breaks or control characters, which broke XML and YAML
  exports. Reviewer names must be unique.

### Fixed

**Your data**

- Renaming a label could make a crash-recovered draft impossible to save, and undo could bring
  the old name back. Undo could likewise resurrect a removed label.
- A backup written over an older one could silently contain the old data. Backups are now a
  single self-contained file, restore works from read-only media, and a failed restore leaves the
  folder clean so it can be retried.
- A project from a newer Lannotex is refused before anything in it is changed.
- A failed save no longer cancels the pending recovery draft.
- A project with one unreadable annotation row from 0.3 or earlier could not be opened at all.
- After choosing "keep my version" in a conflict, a crash before the save finished raised the same
  conflict again on reopening.
- The start-up cache clean-up could delete the tiles of an image opened while it was running.
- Rotated TIFFs were stored with width and height swapped, so pixel-based exports of them were
  wrong. They import correctly now, and existing projects are corrected once when opened.

**Export**

- A YOLO split could leave an image in `train` and its label in `val` when the file name
  contained `[`, `]`, `*` or `?`, and could leave `train` or `val` empty on small datasets.
- Pascal VOC wrote `xmin > xmax` for boxes under a pixel wide, and invalid XML for unusual label
  text. YOLO `data.yaml` mangled emoji in class names.
- One over-long file name aborted the whole export and left a partial folder behind.
- `analyze` now lists every image an export would skip. Native JSONL no longer drops images
  whose file is missing, and carries label colours.

**Import**

- COCO files with more than a few dozen images were mistaken for LabelMe and imported nothing,
  without a message. The standard `annotations/` plus sibling image folder layout now imports,
  and every part of a multi-part segmentation is kept.
- YOLO labels now match images whose names contain dots (Roboflow exports) or upper-case
  extensions; flat, Label Studio and `path:`-based layouts are read; class names survive every
  common `data.yaml` form.
- One malformed record no longer aborts the import and leaves it half done.
- An image whose shapes could all not be read arrives unlabelled, not as "No targets".
- LabelMe files from another machine (Windows paths, missing sizes, a byte-order mark) import.

**Workspace**

- Importing annotations for the open image left the window stale and then locked the project on
  that image, even after a restart.
- Save & next under the Unlabeled filter skipped every other image.
- Classification projects could not add, rename or remove a class; detection and segmentation
  projects could not mark an image "No target objects".
- The list selection was lost after an import or filter change, so Next jumped to the first image.
- Arrow keys were swallowed everywhere, so lists and sliders could not be used from the keyboard.
- The tool, image title and position of the previous project lingered after switching projects.
- Remapped shortcuts now show on the tool buttons; the file dialogs list TIFF and BMP.

**Images of any size**

- Images above about 179 megapixels could not be imported or opened at all outside the
  benchmark script. They open now.
- One unreadable cached tile left an image on "Loading image…" permanently. The cache repairs
  itself.
- Tiles were never built for an image opened while the previous image's build was still stopping.
- Float images rendered black and 16-bit thumbnails rendered white. Truncated JPEGs are rejected
  at import instead of failing when opened.
- A second mouse button during a drag could commit a stray shape; horizontal scrolling zoomed out.

**Teams**

- Two saves landing close together could leave a reviewer believing they held the newest
  version, so their next save silently replaced work they had never seen.
- One save the host refused blocked a reviewer's whole sync in both directions. It is now
  reported, listed under Team, and the rest continues.
- A TIFF or BMP on the host made every reviewer's sync fail. A download cut short was kept as if
  complete. Restoring a backup on the host could let stale reviewer copies overwrite newer work.
- In TLS mode, one idle connection could stall the host for everyone, and `--key` without
  `--cert` silently served plain HTTP.
- Lannotex 1.0 and 0.4 can still sync with each other in either direction.

## [0.4.0] — 2026-10-24

A workspace you can actually work in on a laptop, and a window that closes when you ask it to.

### Changed

- **The workspace was rebuilt around what you actually use.** The right-hand panel crammed
  eight sections into one column, so on a laptop the class list and the object list each got
  their own scrollbar inside the panel's scrollbar, and controls were cut off mid-sentence.
  - It is now a single column of **collapsible sections** — Labels, Image classes, Objects,
    Display — anchored to the top, so folding one never shifts the others.
  - Lists size themselves to their contents, so **a panel never scrolls inside a panel**.
  - Display settings moved in beside the rest instead of a tab that repeated its own title.
  - Rename and remove moved into a **⋯** menu, out of the path you use on every shape.
- The selected object now reads **"Polygon · 12 vertices · 237 × 240 px"** instead of an
  internal id, because size in real pixels is what you check.
- The zoom readout is a **menu**: jump to 25–800% or fit.
- The hint strip under the canvas is gone; it repeated the toolbar, which already shows every
  shortcut. Contextual hints appear in the status bar instead.
- Home no longer shows an empty bordered box when you have no recent projects, and **Continue**
  now looks disabled when there is nothing to continue.
- The Settings icon was a sun; it is now sliders.

### Fixed

- **Closing the window took two attempts.** A background job, a team sync, or even an
  unfinished polygon would each refuse the first close and ask you to try again. Closing now
  cancels background work, waits for it, discards the unfinished drawing and saves, so it
  closes the first time. The window still stays open in the two cases where leaving would lose
  annotations: a task that will not stop, and a save that actually failed.

## [0.3.0] — 2026-10-24

Editing a dense image no longer freezes, images of any size open, and datasets move in and
out of other tools correctly.

### Fixed

- **COCO exports were not loadable.** `file_name` held the absolute path of the original image
  instead of a name relative to the dataset, so other tools could not find the images. COCO
  exports now carry an `images/` folder and reference it.
- **YOLO exports used the same images for training and validation**, which makes any measured
  accuracy meaningless. Export now offers an 80/10/10 train/val/test split, in the app and as
  `--split` on the command line. The split comes from each image's id and a seed, so it is
  reproducible and re-exporting never moves an image between sets.

### Added

- **Import COCO, YOLO and Pascal VOC datasets**, alongside LabelMe and native JSONL. The format
  is detected from what you point at, in the app and from `lannotex import`. Round-trip tests
  export each format and read it back. Shapes that cannot be represented, such as COCO RLE
  masks, are counted and reported rather than failing the file.
- **Pascal VOC and YOLO segments export.** VOC writes `Annotations/`, `JPEGImages/` and
  `ImageSets/Main/`; polygons are written as their bounding box, since VOC has no polygon.
- **Images of any size.** Zooming past the preview now builds a tile pyramid once, caches it on
  disk, and draws only the tiles on screen. A 900 MP TIFF reopens in 0.1 s, pans at roughly
  100 fps and uses under 200 MB — the whole image would need 2.7 GB to decode. The old 64 MP
  limit on full-resolution viewing is gone. Numbers and the remaining cold-open cost are in
  [docs/PERFORMANCE.md](docs/PERFORMANCE.md).
- **TIFF, BigTIFF and BMP** can be imported, alongside JPEG, PNG and WebP.
- **16-bit and floating-point images** are displayed by stretching their actual range, instead
  of clipping almost everything to black or white.

### Changed

- **Dense images are no longer slow to edit.** A 200-shape image used to freeze for about six
  seconds on every mouse release; the same edit now takes 0.2 ms. Moving a shape is 563×
  faster, undo 923×, saving 361×, and validating the document 42,000×. Measurements, method
  and the remaining costs are in [docs/PERFORMANCE.md](docs/PERFORMANCE.md).
  - Polygon self-intersection sweeps the x axis instead of testing every pair of edges.
  - Validation results and annotation JSON are reused for shapes that did not change.
  - Undo records what changed rather than copying the whole document.
  - The canvas reuses screen polygons and skips shapes outside the view or the click.
- **Undo history survives a crash.** It is written alongside the recovery draft, so reopening a
  project with unsaved work restores the undo stack too.
- **Recovery drafts are written at most once every 250 ms** instead of on every edit, and on
  navigation, save and close. They remain crash-safe: a test kills the process mid-edit and
  reopens the draft.
- Team hosting no longer re-runs schema migrations, under an exclusive lock, on every request.

### Added

- `scripts/bench/interaction.py` measures interaction latency and fails CI when the p95 for an
  edit exceeds 16 ms or a draft write exceeds 50 ms.
- Property-based tests (hypothesis) assert the fast self-intersection sweep always agrees with
  the original pairwise implementation, which is kept as `polygon_self_intersects_pairwise`.

### Migrations

- **6** adds indexed `label` and `kind` columns to `annotations`, backfilled from existing JSON,
  and a `history` column to `drafts`. Renaming or removing a label is now a single SQL
  statement. Projects from 0.2.0 upgrade on open; a test covers that path.

## [0.2.0] — 2026-10-14

Viewing, speed and layout: sharp zoom on large images, instant navigation, and a
workspace you can arrange yourself.

### Added

- **Full-resolution viewing.** Zooming in past the preview loads the original pixels in the
  background, so large images stay sharp at any zoom. Only the visible region is drawn.
  Detail decoding is capped at 64 MP to protect memory.
- **Instant next/previous.** Neighbouring images are decoded ahead of time.
- **Minimap** (`M`) for orientation and click-to-jump, and a **pixel grid** (`G`) from
  1200% zoom upwards.
- **Zoom controls:** actual pixels (`Ctrl+1`), zoom in/out (`Ctrl+=` / `Ctrl+-`) up to
  6400%. The zoom readout now shows true pixel scale, so 100% means actual pixels.
- **Image adjustments:** brightness, contrast and gamma in a new **Image view** panel. They
  change the display only, never your files, and are applied just to the visible region, so
  they stay fast on large images.
- **Dockable panels:** Dataset, Inspector and Image view can be moved, tabbed, floated onto
  another monitor, or closed. Your layout is remembered between sessions. Use
  **View → Panels** to bring a panel back or apply a preset (default, or all panels on the
  right). Focus mode hides every panel and restores your exact layout afterwards.
- **Thumbnails in the image list**, generated in the background with the rows you can see
  first. They're cached on disk in your user cache folder, not the project, so reopening a
  project is instant. The cache is capped at 512 MB. Toggle them under **View → Show
  thumbnails in image list**.
- **Icons:** a consistent line-icon set for the toolbar, navigation and Home screen,
  redrawn for light and dark themes, plus the Lannotex logo as the window icon. Icon-only
  buttons have tooltips and screen-reader names.
- **Command palette** (`Ctrl+K`): type part of any menu command, for example "zoom",
  "export" or "layout", and press Enter to run it.
- **Number keys 1–9** choose the drawing label, which relabels the selected shape, or
  toggle classes in classification projects.
- **Project → Import LabelMe folder…** imports a whole folder, including subfolders.

### Changed

- **LabelMe import keeps going.**
  - Circles and rotated rectangles are converted to polygons.
  - Points, lines and masks, which Lannotex can't draw yet, are skipped and counted in the
    import summary instead of rejecting the whole file.
  - Invalid shapes are dropped one at a time.
  - A malformed JSON file no longer stops the rest of the folder.

### Fixed

- PySide6 6.12.0 is excluded. On Linux with Python 3.11 it over-releases references on every
  background job, which made Lannotex abort on exit. Versions 6.8.3–6.11 are unaffected.

## [0.1.1] — 2026-10-14

### Changed

- **YOLO export is ready to train with Ultralytics:** `images/` (hard-linked when
  possible, otherwise copied), matching `labels/`, and a `data.yaml` with class names.
  Images that haven't been annotated yet are left out, so they don't become false
  negatives.

## [0.1.0] — 2026-10-14

First public release on PyPI: `pip install lannotex` or `uv tool install lannotex`.
Standalone builds for Windows, macOS, and Linux are attached to the GitHub release.

### Added

- Documentation site (MkDocs Material) with install, quick start, user guide, CLI
  reference, and a LabelMe migration guide; deployed to GitHub Pages.
- Issue forms, pull request template, Dependabot, and `CITATION.cff`.

### Fixed

- `pip install` / `uv tool install` failed on Python 3.14: runtime dependencies are now
  ranges (`PySide6-Essentials>=6.8.3,<7`, `Pillow>=11.1`) instead of exact pins. The
  smaller `PySide6-Essentials` replaces the full `PySide6` bundle.
- Buttons and menus showed "Save  next" and "Keyboard  preferences": `&` is now escaped.
- Test runs added temporary folders to the real recent-projects list. Settings are now
  stored in an INI file, so tests can isolate them. Earlier preferences are not migrated.
- Fonts follow the operating system instead of a hard-coded Segoe UI.
- The class list no longer clips rows on newer Qt versions.
- Version strings in exports, the team server, and window titles come from one place.

### Changed

- CI tests Python 3.11–3.14 and checks a `uv tool install` on every OS.

## [0.0.2] — 2026-10-14

### Desktop workflow refresh (local working tree)

- Home screen with Create, Continue, recent projects, and explicit pipeline presets.
- Monochrome white/black themes; classification, detection and segmentation expose only relevant controls.
- Optional simultaneous team collaboration: host service, reviewer access tokens, revocation, local outbox, incremental sync, conflict resolution, and saved annotation history.
- Forward migrations for revision and reviewer data; stale saves cannot silently replace newer work.
- Native Qt interaction and two-client integration tests, including failed writes, PNG imports, all export formats, and native round trips.
- Fixed PNG validation after EXIF inspection, trigger-inflated import counts, and backup relocation of relative image references.
- Added reproducible image-import, decode, metadata-cache and memory benchmark.

### Added

- Project renamed **LabelReview → Lannotex** across the codebase, packaging,
  exports, and documentation (`lannotex` PyPI package, `lannotex` console
  script, `Lannotex.spec`, `src/lannotex/`).
- Real command-line interface (`lannotex` / `python -m lannotex`):
  - `lannotex` — launch the desktop app (default)
  - `lannotex gui --smoke-test` — bounded Qt event-loop smoke test
  - `lannotex export <project> <dest> [--format ...]` — headless export
  - `lannotex analyze <project>` — headless validation report as JSON
  - `lannotex new <folder>` — create an empty project
- Cross-platform distribution story:
  - `scripts/build_macos.sh` and `scripts/build_linux.sh` alongside the Windows
    PowerShell build.
  - GitHub Actions CI (`ci.yml`) running tests on Windows/macOS/Linux ×
    Python 3.11/3.12.
  - GitHub Actions release workflow building and attaching PyInstaller
    artifacts for all three operating systems on tags.
- PyPI publishing metadata: classifiers, keywords, license file, project URLs,
  and a `MANIFEST.in` for complete sdists.
- Ruff linting (pyflakes + syntax errors) wired into `pyproject.toml` and CI.
- Community files: `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, and
  `docs/ROADMAP.md`.

### Changed

- Export metadata renamed from `labelreview`/`labelreview_id` to
  `lannotex`/`lannotex_id`; import still accepts the legacy `labelreview`
  keys so old Labelme files keep working.
- Window/brand strings, QSettings organization, and the smoke-test
  environment variable now use `Lannotex`/`LANNOTEX_SMOKE_RESULT`.
- Expanded test coverage (see `tests/`) for domain, storage, exporters, and CLI.

### Fixed

- `LICENSE` now contains the MIT text that `pyproject.toml` and the README
  declare (the file previously held the Boost Software License 1.0).
- Repository URLs, badges, and clone instructions now point at the real
  `Lourdhu02/Lannotex` remote instead of a non-existent `Lannotex/Lannotex`.
- Removed the broken `docs/screenshot.png` reference from the README.
- Security and conduct reports now use GitHub channels instead of the
  placeholder `@lannotex.dev` addresses.
- The release workflow only publishes to PyPI on a manual dispatch with
  `publish` enabled; tag pushes build and attach binaries only.

## [0.0.1] — 2026-10-14

- Initial offline PySide6 desktop application.
- SQLite project persistence with an explicit migration table and transactional annotation saves.
- Folder import for JPEG, PNG, and WebP; normalized box and polygon annotations.
- Labelme, YOLO and COCO conversion primitives plus geometry/persistence tests.
