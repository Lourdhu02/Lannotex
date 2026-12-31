"""Smart polygon: click an object, get a polygon from a local Segment Anything model.

Optional. Needs the ``ai`` extra (``pip install "lannotex[ai]"``) and a Segment Anything model
exported to ONNX as an encoder and a decoder, the format samexporter and the official export
scripts produce (SAM, MobileSAM, EfficientSAM-style pairs with the same inputs). Nothing is
downloaded and nothing leaves the machine: the user points Lannotex at model files they have.

This module does not import Qt. Images arrive as ``uint8`` RGB arrays, prompts as pixel
coordinates in that image, and the result is a polygon in normalized coordinates that passes
the same validation as a hand-drawn one.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from .domain import MAX_POLYGON_VERTICES, Annotation, polygon_area, validate

TARGET = 1024                       # SAM's input resolution, longest side
MEAN = (123.675, 116.28, 103.53)
STD = (58.395, 57.12, 57.375)
TRACE_SIDE = 1024                   # masks are traced at most this large, then scaled back
MAX_VERTICES = 300                  # enough to follow an outline; easy to edit afterwards
ACCELERATORS = ('CUDAExecutionProvider', 'DmlExecutionProvider', 'CoreMLExecutionProvider')
# Moore neighbourhood, clockwise in image coordinates (y grows downwards), starting west.
RING = ((-1, 0), (-1, -1), (0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1))


class AssistError(RuntimeError):
    """A model folder or model file that cannot be used, with a message for the user."""


def available() -> bool:
    """True when the optional runtime is installed."""
    return all(importlib.util.find_spec(name) is not None for name in ('onnxruntime', 'numpy'))


def find_model(folder: str | Path) -> tuple[Path, Path]:
    """The (encoder, decoder) pair in ``folder``. Full-precision files win over quantized ones."""
    root = Path(folder)
    if not root.is_dir(): raise AssistError(f'Model folder not found: {root}')
    def pick(part: str) -> Path:
        found = sorted(p for p in root.glob('*.onnx') if part in p.name.lower())
        if not found: raise AssistError(f'No {part} .onnx file in {root}')
        plain = [p for p in found if 'quant' not in p.name.lower()]
        return (plain or found)[0]
    return pick('encoder'), pick('decoder')


def preprocess_shape(height: int, width: int, side: int = TARGET) -> tuple[int, int]:
    scale = side / max(height, width)
    return int(height * scale + .5), int(width * scale + .5)


class Predictor:
    """An encoder/decoder pair. ``embed`` once per image, then ``predict`` per click."""

    def __init__(self, encoder: str | Path, decoder: str | Path):
        import onnxruntime as ort
        options = ort.SessionOptions(); options.log_severity_level = 3
        installed = ort.get_available_providers()
        providers = [p for p in ACCELERATORS if p in installed] + ['CPUExecutionProvider']
        try:
            self.encoder = ort.InferenceSession(str(encoder), options, providers=providers)
            self.decoder = ort.InferenceSession(str(decoder), options, providers=providers)
        except Exception as error:  # onnxruntime raises its own exception types
            raise AssistError(f'Cannot load the model: {error}') from error
        first = self.encoder.get_inputs()[0]
        self.encoder_input, self.encoder_rank = first.name, len(first.shape)
        self.decoder_inputs = {i.name for i in self.decoder.get_inputs()}
        self.decoder_outputs = [o.name for o in self.decoder.get_outputs()]
        missing = {'image_embeddings', 'point_coords', 'point_labels'} - self.decoder_inputs
        if missing or self.encoder_rank not in (3, 4):
            raise AssistError('This does not look like a Segment Anything encoder and decoder pair')

    def embed(self, rgb: Any) -> dict:
        """Run the encoder on an ``(H, W, 3)`` uint8 RGB array. The slow step: seconds on a CPU."""
        import numpy as np
        from PIL import Image
        height, width = rgb.shape[:2]
        resized = preprocess_shape(height, width)
        image = np.asarray(Image.fromarray(rgb).resize((resized[1], resized[0]), Image.Resampling.BILINEAR),
                           dtype=np.float32)
        if self.encoder_rank == 4:
            image = ((image - np.asarray(MEAN, np.float32)) / np.asarray(STD, np.float32)).transpose(2, 0, 1)
            image = np.pad(image, ((0, 0), (0, TARGET - resized[0]), (0, TARGET - resized[1])))[None]
        features = self.encoder.run(None, {self.encoder_input: image.astype(np.float32)})[0]
        return {'features': features, 'size': (height, width), 'resized': resized}

    def predict(self, embedding: dict, points: list[tuple[float, float, int]], size: tuple[int, int] | None = None) -> Any:
        """A boolean mask for pixel-coordinate prompts; label 1 adds, 0 excludes.

        The mask covers the whole image at ``size`` (height, width), by default the image's own.
        """
        import numpy as np
        if not points: raise ValueError('At least one point is needed')
        height, width = embedding['size']
        out = size or (height, width)
        rh, rw = embedding['resized']
        coords = np.asarray([[x, y] for x, y, _ in points] + [[0., 0.]], np.float32)
        coords[:, 0] *= rw / width; coords[:, 1] *= rh / height
        labels = np.asarray([float(label) for _, _, label in points] + [-1.], np.float32)
        feed = {
            'image_embeddings': embedding['features'], 'point_coords': coords[None], 'point_labels': labels[None],
            'mask_input': np.zeros((1, 1, 256, 256), np.float32), 'has_mask_input': np.zeros(1, np.float32),
            'orig_im_size': np.asarray([height, width], np.float32),
        }
        outputs = dict(zip(self.decoder_outputs,
                           self.decoder.run(None, {k: v for k, v in feed.items() if k in self.decoder_inputs}),
                           strict=True))
        scores = outputs.get('iou_predictions')
        best = int(np.argmax(scores[0])) if scores is not None and scores.size > 1 else 0
        if 'low_res_masks' in outputs:
            # Resize, crop the padding, resize again: correct for every aspect ratio.
            logits = resize(outputs['low_res_masks'][0, best], (TARGET, TARGET))[:rh, :rw]
            logits = resize(logits, out)
        else:
            logits = outputs[self.decoder_outputs[0]][0, best]
            if logits.shape != out: logits = resize(logits, out)
        return logits > 0

    def polygon(self, embedding: dict, points: list[tuple[float, float, int]]) -> list[list[float]] | None:
        """The normalized polygon for a set of prompts, or None when the model finds nothing."""
        height, width = embedding['size']
        scale = min(1., TRACE_SIDE / max(height, width))
        size = (max(1, round(height * scale)), max(1, round(width * scale)))
        mask = self.predict(embedding, points, size)
        seed = next(((int(x * scale), int(y * scale)) for x, y, label in points if label == 1), None)
        return mask_to_polygon(mask, seed)


def resize(array: Any, size: tuple[int, int]) -> Any:
    """Bilinear resize of a float array to ``(height, width)``, through Pillow."""
    import numpy as np
    from PIL import Image
    image = Image.fromarray(np.ascontiguousarray(array, dtype=np.float32))
    return np.asarray(image.resize((size[1], size[0]), Image.Resampling.BILINEAR), dtype=np.float32)


def _runs(mask: Any) -> tuple[Any, Any, Any]:
    """Every horizontal run of True pixels as (rows, starts, ends), ends exclusive, row-major."""
    import numpy as np
    edges = np.diff(np.pad(mask.astype(np.int8), ((0, 0), (1, 1))), axis=1)
    rows, starts = np.nonzero(edges == 1)
    _, ends = np.nonzero(edges == -1)
    return rows, starts, ends


def _components(rows: Any, starts: Any, ends: Any, eight: bool) -> list[int]:
    """A component root for each run. Joins runs that touch in adjacent rows (union-find over
    runs, so the cost follows the number of runs, not the number of pixels)."""
    import numpy as np
    parent = list(range(len(rows)))
    def find(i: int) -> int:
        while parent[i] != i: parent[i] = parent[parent[i]]; i = parent[i]
        return i
    if len(rows):
        # Plain ints: indexes into the run arrays, one row's runs at a time.
        bounds: list[int] = np.searchsorted(rows, np.arange(rows[-1] + 2)).tolist()
        reach = 1 if eight else 0
        for row in range(int(rows[-1])):
            a, a_end, b, b_end = bounds[row], bounds[row + 1], bounds[row + 1], bounds[row + 2]
            while a < a_end and b < b_end:
                if starts[a] < ends[b] + reach and starts[b] < ends[a] + reach:
                    ra, rb = find(a), find(b)
                    if ra != rb: parent[rb] = ra
                if ends[a] < ends[b]: a += 1
                else: b += 1
    return [find(i) for i in range(len(rows))]


def _paint(shape: tuple[int, int], rows: Any, starts: Any, ends: Any, keep: Any) -> Any:
    import numpy as np
    out = np.zeros(shape, bool)
    for i in keep: out[rows[i], starts[i]:ends[i]] = True
    return out


def region(mask: Any, seed: tuple[int, int] | None = None) -> Any:
    """The connected part of ``mask`` under ``seed`` (or nearest it), with its holes filled."""
    import numpy as np
    from PIL import Image, ImageFilter
    if not mask.any(): return mask
    height, width = mask.shape
    # Opening trims one-pixel strands and spurs, which would make the outline touch itself.
    opened = Image.fromarray(np.where(mask, 255, 0).astype(np.uint8)).filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3))
    trimmed = np.asarray(opened) > 0
    if trimmed.any(): mask = trimmed
    if seed is None: seed = (width // 2, height // 2)
    sx, sy = min(width - 1, max(0, seed[0])), min(height - 1, max(0, seed[1]))
    if not mask[sy, sx]:
        ys, xs = np.nonzero(mask); nearest = int(np.argmin((xs - sx) ** 2 + (ys - sy) ** 2))
        sx, sy = int(xs[nearest]), int(ys[nearest])
    rows, starts, ends = _runs(mask)
    roots = _components(rows, starts, ends, eight=True)
    hit = next(i for i in range(len(rows)) if rows[i] == sy and starts[i] <= sx < ends[i])
    part = _paint(mask.shape, rows, starts, ends, [i for i, r in enumerate(roots) if r == roots[hit]])
    # Fill holes: background the outside cannot reach (4-connected) belongs to the object.
    background = np.pad(~part, 1, constant_values=True)
    rows, starts, ends = _runs(background)
    roots = _components(rows, starts, ends, eight=False)
    outside = _paint(background.shape, rows, starts, ends, [i for i, r in enumerate(roots) if r == roots[0]])
    return ~outside[1:-1, 1:-1]


def trace(mask: Any) -> list[tuple[int, int]]:
    """Outer boundary of a single connected region, as pixel centres, clockwise."""
    import numpy as np
    flat = int(np.argmax(mask))
    height, width = mask.shape
    if not mask.flat[flat]: return []
    start = (flat % width, flat // width)
    contour, point, back, first = [start], start, 0, None
    for _ in range(4 * mask.size + 8):
        for k in range(8):
            j = (back + k) % 8
            nx, ny = point[0] + RING[j][0], point[1] + RING[j][1]
            if 0 <= nx < width and 0 <= ny < height and mask[ny, nx]:
                bx, by = point[0] + RING[(j - 1) % 8][0] - nx, point[1] + RING[(j - 1) % 8][1] - ny
                back = RING.index((bx, by))
                if (nx, ny, back) == first: return contour[:-1]
                if first is None: first = (nx, ny, back)
                contour.append((nx, ny)); point = (nx, ny)
                break
        else: return contour  # a single pixel
    return contour


def simplify(points: list[tuple[float, float]], tolerance: float) -> list[tuple[float, float]]:
    """Douglas–Peucker on a closed outline."""
    if len(points) < 4: return points
    # Split the ring at the point farthest from the first, then simplify both open halves.
    far = max(range(len(points)), key=lambda i: (points[i][0] - points[0][0]) ** 2 + (points[i][1] - points[0][1]) ** 2)
    def open_path(path):
        keep = [False] * len(path); keep[0] = keep[-1] = True
        stack = [(0, len(path) - 1)]
        while stack:
            a, b = stack.pop()
            (x1, y1), (x2, y2) = path[a], path[b]
            dx, dy = x2 - x1, y2 - y1; norm = (dx * dx + dy * dy) ** .5 or 1.
            best, index = -1., -1
            for i in range(a + 1, b):
                d = abs(dy * (path[i][0] - x1) - dx * (path[i][1] - y1)) / norm
                if d > best: best, index = d, i
            if index > 0 and best > tolerance:
                keep[index] = True; stack += [(a, index), (index, b)]
        return [p for p, k in zip(path, keep, strict=True) if k]
    first = open_path(points[:far + 1]); second = open_path(points[far:] + points[:1])
    return first[:-1] + second[:-1]


def hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Convex hull, a last resort that is always a simple polygon."""
    pts = sorted(set(points))
    if len(pts) < 3: return pts
    def cross(o, a, b): return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower: list[tuple[float, float]] = []; upper: list[tuple[float, float]] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0: lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0: upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def mask_to_polygon(mask: Any, seed: tuple[int, int] | None = None, max_vertices: int = MAX_VERTICES) -> list[list[float]] | None:
    """A valid normalized polygon around the object at ``seed``, or None when there is none."""
    import numpy as np
    height, width = mask.shape
    scale = min(1., TRACE_SIDE / max(height, width))
    small = mask if scale == 1 else resize(mask.astype(np.float32), (max(1, round(height * scale)), max(1, round(width * scale)))) > .5
    small_seed = None if seed is None else (int(seed[0] * scale), int(seed[1] * scale))
    part = region(small, small_seed)
    if part.sum() < 9: return None
    outline = [(x + .5, y + .5) for x, y in trace(part)]
    sh, sw = part.shape
    limit = min(max_vertices, MAX_POLYGON_VERTICES)
    # A slightly coarser outline often removes a self-touch; past a few pixels, the hull is truer.
    for tolerance in (.75, 1.2, 2., 3.):
        points = simplify(outline, tolerance)
        if len(points) > limit: continue
        polygon = [[min(1., max(0., x / sw)), min(1., max(0., y / sh))] for x, y in points]
        if len(polygon) >= 3 and not validate(Annotation('object', 'polygon', polygon), {'object'}): return polygon
    for tolerance in (5., 8., 13., 21.):
        points = simplify(outline, tolerance)
        if len(points) <= limit: break
    else: points = outline
    polygon = [[min(1., max(0., x / sw)), min(1., max(0., y / sh))] for x, y in points]
    if len(polygon) >= 3 and not validate(Annotation('object', 'polygon', polygon), {'object'}): return polygon
    polygon = [[min(1., max(0., x / sw)), min(1., max(0., y / sh))] for x, y in hull(outline)]
    if len(polygon) > limit: polygon = polygon[::-(-len(polygon) // limit)]
    if len(polygon) >= 3 and polygon_area(polygon) > 0 and not validate(Annotation('object', 'polygon', polygon), {'object'}):
        return polygon
    return None
