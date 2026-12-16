"""Cancellable I/O jobs and serial, bounded background image decoding."""
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path

from PIL import Image, ImageOps
from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot
from PySide6.QtGui import QImage

from .storage import Project

FORMATS = {'.jpg', '.jpeg', '.png', '.webp', '.tif', '.tiff', '.bmp'}
HIGH_DEPTH = {'I', 'I;16', 'I;16B', 'I;16L', 'I;16N', 'F'}

# Pillow refuses anything above about 179 MP as a "decompression bomb". Opening very large
# local images is the point of the tile pyramid, so the ceiling is raised once, here; tiles.py
# and thumbnails.py import this module and inherit it. Pillow warns above this figure and
# raises above twice it.
MAX_PIXELS = 4_000_000_000
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


def describe(error):
    """A message a person can act on; Pillow's own text for an oversized image is alarming."""
    if isinstance(error, Image.DecompressionBombError):
        return f'Image is too large to open (more than {2*MAX_PIXELS//1_000_000:,} megapixels)'
    return str(error)


def display_size(image):
    """(width, height) as displayed, after EXIF orientation.

    Orientations 5–8 swap the axes. Pillow's TIFF reader already reports the rotated size
    for those, so swapping again would store every TIFF the wrong way round.
    """
    width, height = image.size
    if image.format != 'TIFF' and image.getexif().get(274, 1) in (5, 6, 7, 8): return height, width
    return width, height


def stored_size(path):
    """The (width, height) a project should record for this file."""
    with Image.open(path) as image: return display_size(image)


def repair_tiff_sizes(project):
    """0.4 and earlier stored rotated TIFFs with width and height swapped. Re-read them once."""
    if project.setting('tiff_sizes_checked'): return 0
    fixed = 0
    rows = project.conn.execute("SELECT path,width,height FROM images WHERE lower(path) LIKE '%.tif' OR lower(path) LIKE '%.tiff'").fetchall()
    for row in rows:
        try: size = stored_size(project.resolve(row['path']))
        except Exception: continue  # missing or unreadable now; relinking records the right size
        if size != (row['width'], row['height']):
            project.add_batch([(row['path'], *size)]); fixed += 1
    project.set_setting('tiff_sizes_checked', True)
    return fixed


def check_readable(path):
    """Raise if the file cannot be decoded. verify() does not notice a JPEG cut short, so
    look for its end-of-image marker; scan data never contains one."""
    with Image.open(path) as image:
        jpeg = image.format in ('JPEG', 'MPO')
        image.verify()
    if jpeg:
        with open(path, 'rb') as stream:
            stream.seek(0, os.SEEK_END); size = stream.tell()
            stream.seek(max(0, size-65536))
            if b'\xff\xd9' not in stream.read(): raise ValueError('Image file is truncated')


def to_rgb(image):
    """8-bit RGB for display. A 16-bit or float image is stretched from its own range,
    because converting it directly would clip almost everything to black or white."""
    if image.mode in HIGH_DEPTH:
        low, high = image.getextrema()
        span = (high - low) or 1
        # A float image must be stretched as float: converting to integers first truncates
        # a 0–1 range to all zeros.
        scaled = image if image.mode in ('I', 'F') else image.convert('I')
        # Keep this expression linear: Pillow probes it to build the scale/offset in C.
        image = scaled.point(lambda v: (v - low) * (255.0 / span)).convert('L')
    if image.mode != 'RGB':
        image = image.convert('RGB')
    return image


class Events(QObject):
    result = Signal(object)
    error = Signal(str)
    progress = Signal(int, str)
    finished = Signal()


class Job(QRunnable):
    def __init__(self, function):
        super().__init__()
        self.function = function
        self.events = Events()
        self.cancel = threading.Event()

    def run(self):
        try: self.events.result.emit(self.function(self.cancel, self.events.progress.emit))
        except Exception as error: self.events.error.emit(str(error))
        finally: self.events.finished.emit()


def import_images(root, sources, cancel, progress):
    project = Project(root, create=False)
    added, found, damaged, batch = 0, 0, [], []
    started = time.perf_counter()
    def paths():
        for source in sources:
            source = Path(source)
            if source.is_dir():
                for folder, _, files in os.walk(source):
                    if cancel.is_set(): return
                    for name in files:
                        if Path(name).suffix.lower() in FORMATS: yield Path(folder)/name
            else: yield source
    try:
        for path in paths():
            if cancel.is_set(): break
            found += 1
            try:
                if path.suffix.lower() not in FORMATS: raise ValueError('Unsupported image format')
                width, height = stored_size(path)
                # PNG EXIF lookup may consume the file; verify needs a fresh reader.
                check_readable(path)
                batch.append((project.reference(path),width,height))
            except Exception as error:
                if len(damaged)<100: damaged.append(f'{path.name}: {describe(error)}')
            if len(batch)>=128:
                added += project.add_batch(batch); batch.clear()
            if found%32==0: progress(found, f'Inspected {found:,} images · {added+len(batch):,} imported')
        if batch: added += project.add_batch(batch)
        return {'added':added,'scanned':found,'errors':damaged,'cancelled':cancel.is_set(),'seconds':time.perf_counter()-started}
    finally: project.close()


PREVIEW_EDGE = 2560


def to_qimage(image):
    # ARGB32_Premultiplied is QPainter's native format, so painting never converts per frame.
    image = image.convert('RGBA')
    return QImage(image.tobytes(), image.width, image.height, image.width*4,
                  QImage.Format_RGBA8888).convertToFormat(QImage.Format_ARGB32_Premultiplied)


def decode(path, edge=PREVIEW_EDGE):
    """Fast display preview; stored coordinates/dimensions remain full resolution."""
    try:
        with Image.open(path) as image:
            image.draft('RGB',(edge,edge))
            image = to_rgb(ImageOps.exif_transpose(image))
            image.thumbnail((edge,edge),Image.Resampling.LANCZOS)
            return to_qimage(image)
    except Image.DecompressionBombError as error:
        raise ValueError(describe(error)) from None


class ImageLoader(QObject):
    """One background decoder: the current image first, then prefetch of its neighbours.

    Full-resolution viewing is served by tiles.Pyramid, not by decoding the whole image.
    """
    ready = Signal(object, object)
    failed = Signal(object, str)

    def __init__(self, parent=None, budget=96*1024*1024):
        super().__init__(parent)
        self.pool = QThreadPool(self); self.pool.setMaxThreadCount(1)
        self.cache = OrderedDict(); self.bytes = 0; self.budget = budget
        self.active = None; self.pending = None; self.prefetching = []

    @staticmethod
    def key(path):
        return (str(path), Path(path).stat().st_mtime_ns)

    def request(self, token, path):
        try: key = self.key(path)
        except OSError as e: self.failed.emit(token,str(e)); return
        if key in self.cache:
            self.cache.move_to_end(key); self.ready.emit(token,self.cache[key]); return
        self.pending = (token,key); self._pump()

    def prefetch(self, paths):
        for path in paths:
            try: key = self.key(path)
            except OSError: continue
            if key not in self.cache and key not in self.prefetching: self.prefetching.append(key)
        self._pump()

    def stop(self):
        """Drop queued work and wait for the in-flight decode (decodes cannot be interrupted)."""
        self.pending = None; self.prefetching.clear()
        self.pool.waitForDone(5000)

    def _pump(self):
        if self.active: return
        if self.pending:
            (token,key), self.pending = self.pending, None
            if key in self.prefetching: self.prefetching.remove(key)
            self._start('preview', token, key, lambda: decode(key[0]))
        elif self.prefetching:
            key = self.prefetching.pop(0)
            if key in self.cache: self._pump(); return
            self._start('prefetch', None, key, lambda: decode(key[0]))

    def _start(self, kind, token, key, work):
        job = Job(lambda cancel,progress: (kind,token,key,work()))
        self.active = job; self.active_kind = kind; self.active_token = token
        job.events.result.connect(self._loaded)
        job.events.error.connect(self._error)
        job.events.finished.connect(self._finished)
        self.pool.start(job)

    def _store(self, key, image):
        size = image.sizeInBytes()
        while self.cache and self.bytes+size > self.budget:
            _, previous = self.cache.popitem(last=False); self.bytes -= previous.sizeInBytes()
        if size <= self.budget: self.cache[key] = image; self.bytes += size

    @Slot(object)
    def _loaded(self, payload):
        kind,token,key,image = payload
        self._store(key,image)
        if kind == 'preview': self.ready.emit(token,image)

    @Slot(str)
    def _error(self, error):
        if self.active_kind == 'preview': self.failed.emit(self.active_token,error)

    @Slot()
    def _finished(self):
        self.active = None
        self._pump()
