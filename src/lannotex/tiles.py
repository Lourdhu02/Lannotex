"""Disk-cached tile pyramids so an image of any size can be viewed at full resolution.

A pyramid holds the source at 1:1 as level 0 and each coarser level at half the previous
size, cut into 512 px tiles. The canvas only ever holds the tiles it is showing, so memory
follows the size of the window rather than the size of the image.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections import OrderedDict
from pathlib import Path

from PIL import Image, ImageOps
from PySide6.QtGui import QImage, QPainter

from .workers import describe, display_size, to_qimage, to_rgb

TILE = 512
QUALITY = 92
MEMORY_BUDGET = 128 * 1024 * 1024
DISK_BUDGET = 4 * 1024 * 1024 * 1024


def cache_dir() -> Path:
    from PySide6.QtCore import QStandardPaths

    override = os.environ.get("LANNOTEX_CACHE_DIR")
    base = (
        Path(override)
        if override
        else Path(QStandardPaths.writableLocation(QStandardPaths.GenericCacheLocation)) / "Lannotex"  # type: ignore[attr-defined]  # PySide6 stubs omit the top-level enum alias
    )
    return base / "pyramids"


def pyramid_key(path: str | os.PathLike) -> str:
    stat = Path(path).stat()
    seed = f"{Path(path).resolve()}|{stat.st_mtime_ns}|{stat.st_size}|{TILE}|{QUALITY}"
    return hashlib.sha1(seed.encode()).hexdigest()


def levels_for(width: int, height: int) -> int:
    """Enough levels that the coarsest fits in a single tile."""
    count = 1
    size = max(width, height)
    while size > TILE:
        size = _half(size)
        count += 1
    return count


def _half(size: int) -> int:
    """One pyramid step. Image.reduce(2) rounds up, so the level sizes must too."""
    return (size + 1) // 2


def _touch(folder: Path) -> None:
    """Mark a pyramid as just used, so prune() evicts by last use rather than build time."""
    try:
        os.utime(folder)
    except OSError:
        pass


class Pyramid:
    def __init__(self, path, width: int, height: int, root: Path) -> None:
        self.path = str(path)
        self.width = int(width)
        self.height = int(height)
        self.levels = levels_for(self.width, self.height)
        self.folder = Path(root) / pyramid_key(path)
        self._done: set[int] = set()
        self._load_manifest()

    # ---- geometry -------------------------------------------------------
    def level_size(self, level: int) -> tuple[int, int]:
        width, height = self.width, self.height
        for _ in range(level):
            width, height = _half(width), _half(height)
        return max(1, width), max(1, height)

    def grid(self, level: int) -> tuple[int, int]:
        w, h = self.level_size(level)
        return (w + TILE - 1) // TILE, (h + TILE - 1) // TILE

    def level_for_scale(self, scale: float) -> int:
        """Pick the level whose pixels are closest to screen pixels without going under."""
        level = 0
        while level + 1 < self.levels and scale <= 1 / (2 ** (level + 1)):
            level += 1
        return level

    def preview_level(self, max_edge: int = 2560) -> int:
        """The finest level that still fits a quick whole-image preview."""
        for level in range(self.levels):
            w, h = self.level_size(level)
            if max(w, h) <= max_edge:
                return level
        return self.levels - 1

    def compose(self, level: int) -> QImage | None:
        """Stitch one whole level into a single image, for use as an instant preview."""
        if not self.has_level(level):
            return None
        # Before reading, so a prune() running in the background sees this pyramid is in use.
        _touch(self.folder)
        width, height = self.level_size(level)
        cols, rows = self.grid(level)
        canvas = QImage(width, height, QImage.Format_ARGB32_Premultiplied)  # type: ignore[attr-defined]  # PySide6 stubs omit the top-level enum alias
        canvas.fill(0)
        painter = QPainter(canvas)
        try:
            for row in range(rows):
                for col in range(cols):
                    path = self.tile_path(level, col, row)
                    try:
                        with Image.open(path) as tile:
                            painter.drawImage(col * TILE, row * TILE, to_qimage(tile))
                    except (OSError, ValueError):
                        self.invalidate(level, path)
                        return None
        finally:
            painter.end()
        return canvas

    def invalidate(self, level: int, tile: Path | None = None) -> None:
        """A tile of a finished level turned out to be missing or unreadable: forget the level
        so the next build() repairs it, instead of trusting the manifest forever."""
        if tile is not None:
            try:
                tile.unlink()
            except OSError:
                pass
        if level in self._done:
            self._done.discard(level)
            try:
                self._save_manifest()
            except OSError:
                pass

    # ---- disk -----------------------------------------------------------
    @property
    def manifest(self) -> Path:
        return self.folder / "levels.json"

    def _load_manifest(self) -> None:
        try:
            data = json.loads(self.manifest.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("width") == self.width and data.get("height") == self.height:
                self._done = {v for v in data.get("levels", ()) if type(v) is int and 0 <= v < self.levels}
        except (OSError, ValueError, TypeError, AttributeError):
            self._done = set()

    def _save_manifest(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        payload = {"width": self.width, "height": self.height, "levels": sorted(self._done)}
        fd, temp = tempfile.mkstemp(dir=self.folder, suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
        os.replace(temp, self.manifest)

    def complete(self) -> bool:
        return self._done >= set(range(self.levels))

    def has_level(self, level: int) -> bool:
        return level in self._done

    def tile_path(self, level: int, col: int, row: int) -> Path:
        return self.folder / f"L{level}" / f"{col}_{row}.jpg"

    # ---- building -------------------------------------------------------
    def build(self, cancel, progress) -> dict:
        """Cut every level to disk, finest first. Safe to re-run; finished levels are skipped."""
        if self.complete():
            return {"levels": self.levels, "skipped": True}
        self.folder.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            source = Image.open(self.path)
        except Image.DecompressionBombError as error:
            raise ValueError(describe(error)) from None
        with source:
            if display_size(source) != (self.width, self.height):
                # The file was replaced, or the project recorded the wrong size. Tiles cut to
                # the wrong grid would be reported complete and then fail to display.
                shown = display_size(source)
                raise ValueError(
                    f"The image is {shown[0]} × {shown[1]} px but the project recorded "
                    f"{self.width} × {self.height}. Import the image again to refresh it."
                )
            if cancel.is_set():
                return {"levels": self.levels, "tiles": 0, "cancelled": True}
            # Rotate and convert only when the file actually needs it: at this size every
            # needless copy of the decoded image costs gigabytes.
            image: Image.Image = source
            if source.getexif().get(274, 1) in (2, 3, 4, 5, 6, 7, 8):
                image = ImageOps.exif_transpose(source)
            if image.mode != "RGB":
                image = to_rgb(image)
            else:
                image.load()
            for level in range(self.levels):
                if cancel.is_set():
                    break
                if level:
                    smaller = image.reduce(2)
                    if image is not source:
                        image.close()
                    image = smaller
                if level in self._done:
                    continue
                written += self._cut(image, level, cancel)
                if cancel.is_set():
                    break
                self._done.add(level)
                self._save_manifest()
                progress(round((level + 1) / self.levels * 100), f"Prepared zoom level {level + 1} of {self.levels}")
            if image is not source:
                image.close()
        return {"levels": self.levels, "tiles": written, "cancelled": cancel.is_set()}

    def _cut(self, image: Image.Image, level: int, cancel) -> int:
        folder = self.folder / f"L{level}"
        folder.mkdir(parents=True, exist_ok=True)
        cols, rows = self.grid(level)
        written = 0
        for row in range(rows):
            if cancel.is_set():
                return written
            for col in range(cols):
                target = folder / f"{col}_{row}.jpg"
                if target.exists():
                    continue
                box = (col * TILE, row * TILE, min((col + 1) * TILE, image.width), min((row + 1) * TILE, image.height))
                if box[2] <= box[0] or box[3] <= box[1]:
                    # Never let a level with holes be marked done.
                    raise ValueError("Image is smaller than its tile grid")
                fd, temp = tempfile.mkstemp(dir=folder, suffix=".jpg")
                os.close(fd)
                image.crop(box).save(temp, "JPEG", quality=QUALITY, subsampling=0)
                os.replace(temp, target)
                written += 1
        return written


def prune(root: Path, budget: int = DISK_BUDGET) -> int:
    """Drop the least recently used pyramids until the cache fits its budget."""
    folders = []
    total = 0
    for folder in Path(root).glob("*"):
        try:
            if not folder.is_dir():
                continue
            size = 0
            for f in folder.rglob("*.jpg"):
                try:
                    size += f.stat().st_size
                except OSError:
                    pass  # removed while we were looking
            folders.append((folder.stat().st_mtime, size, folder))
        except OSError:
            continue
        total += size
    for seen, size, folder in sorted(folders):
        if total <= budget:
            break
        try:
            if folder.stat().st_mtime != seen:
                continue  # opened or built while we were measuring: it is in use, leave it
        except OSError:
            continue
        shutil.rmtree(folder, ignore_errors=True)
        total -= size
    return total


class TileCache:
    """Decoded tiles, bounded by bytes and keyed by (pyramid folder, level, col, row)."""

    def __init__(self, budget: int = MEMORY_BUDGET) -> None:
        self._entries: OrderedDict[tuple, QImage] = OrderedDict()
        self._bytes = 0
        self.budget = budget
        self._touched: str | None = None

    def clear(self) -> None:
        self._entries.clear()
        self._bytes = 0
        self._touched = None

    def get(self, pyramid: Pyramid, level: int, col: int, row: int) -> QImage | None:
        key = (str(pyramid.folder), level, col, row)
        hit = self._entries.get(key)
        if hit is not None:
            self._entries.move_to_end(key)
            return hit
        path = pyramid.tile_path(level, col, row)
        try:
            with Image.open(path) as tile:
                image = to_qimage(tile)
        except (OSError, ValueError):
            if pyramid.has_level(level):
                pyramid.invalidate(level, path)
            return None
        if self._touched != key[0]:
            self._touched = key[0]
            _touch(pyramid.folder)
        self._entries[key] = image
        self._bytes += image.sizeInBytes()
        while self._entries and self._bytes > self.budget:
            _, dropped = self._entries.popitem(last=False)
            self._bytes -= dropped.sizeInBytes()
        return image
