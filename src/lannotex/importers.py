"""Read datasets written by other tools: LabelMe, COCO, YOLO, Pascal VOC and Lannotex's own JSONL.

Every reader yields the same record so one ingest loop can serve them all:
``(image_path, width, height, annotations, negative)``. ``negative`` is true only when the
source really says the image holds nothing; an image whose shapes were all unreadable is
yielded with no annotations and ``negative`` false, so it arrives unlabelled instead of as a
background image. A shape that Lannotex cannot represent is counted and skipped rather than
failing the file it came from, and a file that cannot be read never stops the ones after it.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

from .domain import Annotation, validate, validate_all

IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp")
FORMATS = ("labelme", "coco", "yolo", "voc", "native")
# Files Lannotex and other exporters leave beside the data; never annotation files themselves.
SIDECAR_JSON = ("classes.json", "manifest.json", "labels.json", "notes.json")
UNANNOTATED = "images left unlabelled because every shape was skipped"
CLAMPED = "shapes clamped to the image edge"
_SNIFF_WHOLE = 8 * 1024 * 1024
_MANIFEST_FORMATS = {
    "Labelme JSON": "labelme",
    "YOLO boxes": "yolo",
    "YOLO segments": "yolo",
    "Pascal VOC": "voc",
    "COCO JSON": "coco",
    "Native JSONL": "native",
}


def image_size(path) -> tuple[int, int]:
    """Displayed size: EXIF orientations 5–8 turn the image on its side."""
    from PIL import Image

    with Image.open(path) as image:
        size = image.size
        if image.getexif().get(274, 1) in (5, 6, 7, 8):
            size = size[::-1]
    return size


def _suffix_files(folder: Path, suffix: str, recursive: bool = False):
    """Files with this suffix in any letter case; `glob('*.json')` misses `A.JSON`."""
    walker = folder.rglob("*") if recursive else folder.iterdir()
    return sorted(p for p in walker if p.suffix.lower() == suffix and p.is_file())


def _json_kind(path: Path):
    """'coco', 'labelme', None for other JSON, or 'invalid' when it cannot be parsed."""
    try:
        if path.stat().st_size > _SNIFF_WHOLE:
            # Too large to parse twice. The keys that tell the formats apart open the file,
            # except COCO's `categories`, which usually closes it and so is not required here.
            with path.open(encoding="utf-8-sig", errors="replace") as stream:
                head = stream.read(262144)
            if '"shapes"' in head:
                return "labelme"
            if any(key in head for key in ('"images"', '"annotations"', '"categories"', '"licenses"')):
                return "coco"
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "invalid"
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("images"), list) and isinstance(data.get("annotations"), list):
        return "coco"
    if "shapes" in data:
        return "labelme"
    return None


def _json_candidates(folder: Path):
    """Annotation JSON under a folder, with the names COCO tools use ahead of the rest."""

    def hinted(path: Path) -> bool:
        name = path.name.lower()
        return "coco" in name or name.startswith("instances") or name == "annotations.json"

    files = [p for p in _suffix_files(folder, ".json", recursive=True) if p.name.lower() not in SIDECAR_JSON]
    return sorted(files, key=lambda p: (not hinted(p), p))


def find_coco(folder: Path, limit: int = 200) -> list[Path]:
    return [p for p in _json_candidates(folder)[:limit] if _json_kind(p) == "coco"]


def _is_native(path: Path) -> bool:
    """Every export spools an annotations.jsonl; only the native one holds whole records."""
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if line.strip():
                    record = json.loads(line)
                    return isinstance(record, dict) and "image" in record and "annotations" in record
    except (OSError, ValueError):
        pass
    return False


def _voc_root(path: Path) -> bool:
    try:
        return ElementTree.parse(path).getroot().tag == "annotation"
    except (ElementTree.ParseError, OSError):
        return False


def _voc_files(source: Path) -> list[Path]:
    if source.is_file():
        return [source]
    for pattern in ("Annotations", "*/Annotations", "*/*/Annotations"):  # the last two: VOCdevkit/VOC2012
        files = [f for folder in sorted(source.glob(pattern)) if folder.is_dir() for f in _suffix_files(folder, ".xml")]
        if files:
            return files
    return _suffix_files(source, ".xml")


def _manifest_format(folder: Path):
    """A Lannotex export says what it is."""
    try:
        data = json.loads((folder / "manifest.json").read_text(encoding="utf-8-sig"))
        if not data.get("editable_local_export"):
            return None
        name = data["summary"]["format"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if name == "Classification CSV":
        raise ValueError("A Classification CSV export holds no shapes to import; export Native JSONL instead")
    return _MANIFEST_FORMATS.get(name)


def detect_format(source: Path) -> str:
    source = Path(source)
    if source.is_dir():
        if (source / "data.yaml").is_file() or (source / "data.yml").is_file():
            return "yolo"
        declared = _manifest_format(source)
        if declared:
            return declared
        if (source / "labels").is_dir() and (source / "images").is_dir():
            return "yolo"
        voc = _voc_files(source)
        if any(f.parent.name == "Annotations" for f in voc[:1]):
            return "voc"
        kinds = set()
        for candidate in _json_candidates(source)[:50]:
            kinds.add(_json_kind(candidate))
            if "coco" in kinds:
                return "coco"
        if (source / "annotations.jsonl").is_file() and _is_native(source / "annotations.jsonl"):
            return "native"
        if "labelme" in kinds:
            return "labelme"
        if any(_voc_root(f) for f in voc[:20]):
            return "voc"
        if (source / "classes.txt").is_file() or _yolo_pairs(source, Counter()):
            return "yolo"
        if "invalid" in kinds:
            return "labelme"  # so the unreadable files are listed one by one
        raise ValueError("No LabelMe, COCO, YOLO or VOC data found in this folder")
    suffix = source.suffix.lower()
    if suffix == ".jsonl":
        return "native"
    if suffix == ".xml":
        return "voc"
    if suffix in (".yaml", ".yml"):
        return "yolo"
    if suffix == ".json":
        kind = _json_kind(source)
        if kind == "invalid":
            raise ValueError(f"{source.name} is not valid JSON")
        if kind is None:
            raise ValueError(f"{source.name} is neither a LabelMe nor a COCO file")
        return kind
    raise ValueError(f"Unsupported annotation file: {source.name}")


def _keep(annotation, skipped: Counter, context: str) -> bool:
    problems = validate(annotation, {annotation.label})
    if problems:
        skipped[f"{context}: {problems[0].lower()}"] += 1
        return False
    return True


def _label(value, skipped: Counter, context: str):
    """Labels are stored stripped, so compare and save them stripped too."""
    text = "" if value is None else str(value).strip()
    if not text or len(text) > 120:
        skipped[f"{context} without a usable label"] += 1
        return None
    return text


def _unit(value, size, outside: list) -> float:
    """A pixel coordinate as a fraction of the image, clamped to it."""
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("coordinate is not a finite number")
    if value < -1 or value > size + 1:  # more than a pixel out; less is rounding
        outside.append(True)
    return min(1.0, max(0.0, value / size))


def _fraction(value: float, outside: list) -> float:
    """An already-normalized coordinate, clamped."""
    if value < -1e-3 or value > 1 + 1e-3:
        outside.append(True)
    return min(1.0, max(0.0, value))


def _ring(points: list) -> list:
    """A closed ring repeats its first vertex; Lannotex closes polygons itself."""
    if len(points) > 3 and points[0] == points[-1]:
        points = points[:-1]
    return points


def _positive(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 1


def _coco_shapes(entry: dict, names: dict, width, height, skipped: Counter, adjusted: Counter) -> list:
    category = entry.get("category_id")
    label = _label(names.get(category, category), skipped, "COCO annotations")
    if label is None:
        return []
    segmentation = entry.get("segmentation")
    if isinstance(segmentation, dict):
        skipped["COCO RLE masks (not supported yet)"] += 1
        return []
    rings = [r for r in segmentation if isinstance(r, list) and r] if isinstance(segmentation, list) else []
    shapes = []
    if rings:
        # One object can be several separate regions; each becomes its own polygon.
        for flat in rings:
            outside: list = []
            points = [
                [_unit(flat[i], width, outside), _unit(flat[i + 1], height, outside)]
                for i in range(0, len(flat) - 1, 2)
            ]
            shapes.append((Annotation(label, "polygon", _ring(points)), outside))
    elif entry.get("bbox"):
        outside = []
        x, y, w, h = (float(n) for n in entry["bbox"])
        box = [_unit(x, width, outside), _unit(y, height, outside),
               _unit(x + w, width, outside), _unit(y + h, height, outside)]
        shapes.append((Annotation(label, "box", box), outside))
    else:
        skipped["COCO annotations without geometry"] += 1
    kept = []
    for shape, outside in shapes:
        if _keep(shape, skipped, "COCO " + shape.kind):
            adjusted[CLAMPED] += bool(outside)
            kept.append(shape)
    return kept


def read_coco(source: Path, skipped: Counter, adjusted: Counter | None = None, note=None):
    """COCO file_name is relative to the dataset's images folder, wherever the tool put that."""
    source = Path(source)
    adjusted = Counter() if adjusted is None else adjusted
    note = note or (lambda where, error: None)
    files = find_coco(source) if source.is_dir() else [source]
    if not files:
        raise ValueError("No COCO annotation file found in this folder")
    for file in files:
        try:
            data = json.loads(file.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict) or not isinstance(data.get("images"), list):
                raise ValueError("not a COCO file: it has no list of images")
        except Exception as error:
            note(file, error)
            continue
        names = {}
        for category in data.get("categories") or ():
            if isinstance(category, dict) and isinstance(category.get("id"), (int, str)):
                names[category["id"]] = category.get("name")
        by_image: dict = {}
        for entry in data.get("annotations") or ():
            if not isinstance(entry, dict) or not isinstance(entry.get("image_id"), (int, str)):
                skipped["COCO annotations that are malformed"] += 1
                continue
            by_image.setdefault(entry["image_id"], []).append(entry)
        search = _search_folders(file.parent)
        reported = False
        for image in data["images"]:
            try:
                if not isinstance(image, dict) or not isinstance(image.get("file_name"), str):
                    skipped["COCO images that are malformed"] += 1
                    continue
                path = _locate(search, image["file_name"])
                if path is None:
                    skipped["COCO images whose file is missing"] += 1
                    if not reported:
                        note(file, f"image not found, for example {image['file_name']}")
                        reported = True
                    continue
                width, height = image.get("width"), image.get("height")
                if not _positive(width) or not _positive(height):
                    width, height = image_size(path)  # the file is the authority when the JSON is silent
                entries = by_image.get(image.get("id"), ())
                annotations = []
                for entry in entries:
                    try:
                        annotations.extend(_coco_shapes(entry, names, width, height, skipped, adjusted))
                    except (TypeError, ValueError, KeyError, IndexError):
                        skipped["COCO annotations that are malformed"] += 1
                if entries and not annotations:
                    skipped[UNANNOTATED] += 1
                yield str(path), int(width), int(height), annotations, not entries  # type: ignore[arg-type]  # guarded above: either _positive or replaced by image_size
            except Exception as error:
                note(f"{file.name}: {image.get('file_name') if isinstance(image, dict) else image}", error)


def _search_folders(base: Path) -> list[Path]:
    """Where a dataset's images may sit relative to its annotation file: beside it, in
    `images/`, or in a sibling folder (`annotations/instances.json` + `train2017/`)."""
    folders = [base, base / "images", base.parent, base.parent / "images"]
    for parent in (base, base.parent):
        try:
            folders.extend(sorted(d for d in parent.iterdir() if d.is_dir()))
        except OSError:
            pass
    unique = []
    for folder in folders:
        if folder not in unique:
            unique.append(folder)
    return unique


def _locate(folders, file_name: str):
    file_name = file_name.replace("\\", "/")
    for name in dict.fromkeys((file_name, Path(file_name).name)):
        if not name:
            continue
        for folder in folders:
            candidate = folder / name
            if candidate.is_file():
                return candidate
    return None


def _outside_quotes(text: str) -> list[bool]:
    """For each character, whether it is YAML structure rather than part of a quoted scalar."""
    mask = []
    quote = None
    previous = None  # last structural, non-space character on this line
    i = 0
    while i < len(text):
        c = text[i]
        if quote == '"':
            mask.append(False)
            if c == "\\" and i + 1 < len(text):
                mask.append(False)
                i += 1
            elif c == '"':
                quote, previous = None, c
        elif quote == "'":
            mask.append(False)
            if c == "'":
                if text[i + 1 : i + 2] == "'":  # '' is an escaped quote
                    mask.append(False)
                    i += 1
                else:
                    quote, previous = None, c
        elif c in "\"'" and (previous is None or previous in ":,[{-"):
            quote = c
            mask.append(False)
        else:
            mask.append(True)
            if c == "\n":
                previous = None
            elif not c.isspace():
                previous = c
        i += 1
    return mask


def _strip_comment(line: str) -> str:
    mask = _outside_quotes(line)
    for i, c in enumerate(line):
        if c == "#" and mask[i] and (i == 0 or line[i - 1].isspace()):
            return line[:i]
    return line


def _split(text: str, separator: str, limit: int = -1) -> list[str]:
    """Split on a separator that is outside quotes and outside nested brackets."""
    mask = _outside_quotes(text)
    parts, depth, start = [], 0, 0
    for i, c in enumerate(text):
        if not mask[i]:
            continue
        if c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
        elif c == separator and depth == 0 and limit != 0:
            parts.append(text[start:i])
            start = i + 1
            limit -= 1
    parts.append(text[start:])
    return parts


def _depth(text: str) -> int:
    mask = _outside_quotes(text)
    return sum((c in "[{") - (c in "]}") for i, c in enumerate(text) if mask[i])


def _scalar(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        try:
            return str(json.loads(text))  # also joins the surrogate pairs older exports wrote
        except ValueError:
            return text[1:-1]
    if len(text) >= 2 and text[0] == text[-1] == "'":
        return text[1:-1].replace("''", "'")
    return text


def _yaml_value(text: str, key: str):
    match = re.search(rf"^{re.escape(key)}[ \t]*:(.*)$", text.lstrip("﻿"), re.MULTILINE)
    return _scalar(_strip_comment(match.group(1))) if match else None


def parse_class_names(text: str) -> dict[int, str]:
    """Class id -> name from the slice of YAML a YOLO data file uses for `names`.

    Ids are kept as written, so a sparse mapping (`0: cat`, `2: bird`) stays sparse. Handles
    block and flow mappings, block lists at any indent, flow lists over several lines, quoted
    names, comments and a byte-order mark.
    """
    lines = text.lstrip("﻿").splitlines()
    start = next((n for n, line in enumerate(lines) if re.match(r"names[ \t]*:", line)), None)
    if start is None:
        return {}
    rest = _strip_comment(lines[start].split(":", 1)[1]).strip()
    if rest[:1] in ("[", "{"):
        following = start + 1
        while _depth(rest) > 0 and following < len(lines):
            rest += " " + _strip_comment(lines[following]).strip()
            following += 1
        closing = "]" if rest[0] == "[" else "}"
        inner = rest[1 : rest.rindex(closing)] if closing in rest else rest[1:]
        items = [item for item in _split(inner, ",") if item.strip()]
        if rest[0] == "[":
            return {i: _scalar(item) for i, item in enumerate(items)}
        names: dict[int, str] = {}
        for item in items:
            pair = _split(item, ":", 1)
            try:
                names[int(_scalar(pair[0]))] = _scalar(pair[1])
            except (ValueError, IndexError):
                continue
        return names
    if rest:
        return {}
    names = {}
    listed: list[str] = []
    for raw in lines[start + 1 :]:
        line = _strip_comment(raw).rstrip()
        body = line.strip()
        if not body:
            continue
        if body == "-" or body.startswith("- "):  # `yaml.safe_dump` writes list items at column 0
            listed.append(_scalar(body[1:]))
            continue
        if not line.startswith((" ", "\t")):
            break
        parts = _split(body, ":", 1)
        if len(parts) == 2:
            try:
                names[int(_scalar(parts[0]))] = _scalar(parts[1])
            except ValueError:
                continue
    return names or dict(enumerate(listed))


def parse_names(text: str) -> list[str]:
    """Class names in id order. Use `parse_class_names` when the ids themselves matter."""
    names = parse_class_names(text)
    return [names[k] for k in sorted(names)]


def _images_in(folder: Path, cache: dict) -> dict:
    """Image files of one folder, keyed by name without the image suffix."""
    if folder not in cache:
        found: dict[str, Path] = {}
        try:
            for path in sorted(folder.iterdir()):
                if path.suffix.lower() in IMAGE_SUFFIXES and path.is_file():
                    found.setdefault(path.name[: -len(path.suffix)], path)
        except OSError:
            pass
        cache[folder] = found
    return cache[folder]


def _yolo_pairs(root: Path, skipped: Counter) -> list:
    """(label file, image) pairs under a YOLO dataset root.

    The label's name minus `.txt` is the image's name minus its suffix. That is compared as
    text: `frame_jpg.rf.0a1b.txt` belongs to `frame_jpg.rf.0a1b.jpg`, not to `frame_jpg.jpg`.
    """
    pairs = []
    cache: dict = {}
    for label_file in _suffix_files(root, ".txt", recursive=True):
        if label_file.name.lower() == "classes.txt":
            continue
        stem = label_file.name[: -len(label_file.suffix)]
        parts = list(label_file.relative_to(root).parts[:-1])
        image = None
        if "labels" in parts:
            index = len(parts) - 1 - parts[::-1].index("labels")
            parts[index] = "images"
            image = _images_in(root.joinpath(*parts), cache).get(stem)
        image = image or _images_in(label_file.parent, cache).get(stem)
        if image is not None:
            pairs.append((label_file, image))
        elif "labels" in label_file.relative_to(root).parts[:-1]:
            skipped["YOLO labels with no matching image"] += 1
        # Any other .txt with no image beside it is a README or a file list, not a label.
    return pairs


def _yolo_line(fields, names: dict, pose: bool, skipped: Counter, adjusted: Counter):
    try:
        number = float(fields[0])
        values = [float(v) for v in fields[1:]]
    except ValueError:
        skipped["YOLO lines that are not numbers"] += 1
        return None
    if not all(math.isfinite(v) for v in [number, *values]):
        skipped["YOLO lines with values that are not finite numbers"] += 1
        return None
    if not number.is_integer():
        skipped["YOLO lines whose class id is not a whole number"] += 1
        return None
    if int(number) not in names:
        skipped["YOLO lines whose class id is not in the names list"] += 1
        return None
    label = _label(names[int(number)], skipped, "YOLO classes")
    if label is None:
        return None
    if pose:
        skipped["YOLO pose lines (keypoints are not supported yet)"] += 1
        return None
    outside: list = []
    if len(values) == 4:
        cx, cy, w, h = values
        shape = Annotation(label, "box", [_fraction(cx - w / 2, outside), _fraction(cy - h / 2, outside),
                                           _fraction(cx + w / 2, outside), _fraction(cy + h / 2, outside)])
    elif len(values) == 5:
        skipped["YOLO prediction lines (confidence column)"] += 1
        return None
    elif len(values) >= 6 and len(values) % 2 == 0:
        points = [[_fraction(values[i], outside), _fraction(values[i + 1], outside)] for i in range(0, len(values), 2)]
        shape = Annotation(label, "polygon", _ring(points))
    else:
        skipped["YOLO lines with an unexpected field count"] += 1
        return None
    if not _keep(shape, skipped, "YOLO " + shape.kind):
        return None
    adjusted[CLAMPED] += bool(outside)
    return shape


def read_yolo(folder: Path, skipped: Counter, adjusted: Counter | None = None, note=None, config: Path | None = None):
    folder = Path(folder)
    adjusted = Counter() if adjusted is None else adjusted
    note = note or (lambda where, error: None)
    if config is None:
        config = next((folder / n for n in ("data.yaml", "data.yml") if (folder / n).is_file()), None)
    text = config.read_text(encoding="utf-8-sig") if config else ""
    names = parse_class_names(text)
    pairs = _yolo_pairs(folder, skipped)
    if not pairs and config:
        # An Ultralytics data file may sit apart from the data and point at it with `path:`.
        declared = _yaml_value(text, "path")
        root = (config.parent / declared) if declared else None
        if root is not None and root.is_dir() and root.resolve() != folder.resolve():
            folder = root
            pairs = _yolo_pairs(folder, skipped)
    if not names:
        for candidate in (folder / "classes.txt", folder / "labels" / "classes.txt", folder / "classes.json"):
            if not candidate.is_file():
                continue
            content = candidate.read_text(encoding="utf-8-sig")
            listed = json.loads(content) if candidate.suffix == ".json" else content.splitlines()
            names = dict(enumerate(str(n).strip() for n in listed if str(n).strip()))
            break
    if not names:
        raise ValueError("No class names found: expected names in data.yaml, or classes.txt")
    if not pairs:
        raise ValueError("No YOLO label files found: expected .txt files in labels/, or beside the images")
    pose = _yaml_value(text, "kpt_shape") is not None

    for label_file, image in pairs:
        try:
            width, height = image_size(image)
            annotations, seen = [], 0
            for line in label_file.read_text(encoding="utf-8-sig").splitlines():
                fields = line.split()
                if not fields:
                    continue
                seen += 1
                shape = _yolo_line(fields, names, pose, skipped, adjusted)
                if shape is not None:
                    annotations.append(shape)
            if seen and not annotations:
                skipped[UNANNOTATED] += 1
            # An empty label file is how YOLO says "nothing here"; unreadable lines are not.
            yield str(image), width, height, annotations, seen == 0
        except Exception as error:
            note(label_file, error)


def read_voc(source: Path, skipped: Counter, adjusted: Counter | None = None, note=None):
    source = Path(source)
    adjusted = Counter() if adjusted is None else adjusted
    note = note or (lambda where, error: None)
    for xml_file in _voc_files(source):
        try:
            try:
                root = ElementTree.parse(xml_file).getroot()
            except ElementTree.ParseError:
                skipped["VOC files that are not valid XML"] += 1
                continue
            if root.tag != "annotation":
                skipped["XML files that are not Pascal VOC"] += 1
                continue
            image = _voc_image(xml_file, root)
            if image is None:
                skipped["VOC files whose image is missing"] += 1
                continue
            try:
                size = root.find("size")
                width, height = int(float(size.findtext("width", "0"))), int(float(size.findtext("height", "0")))  # type: ignore[union-attr]  # a missing <size> raises AttributeError, caught below
            except (AttributeError, ValueError, OverflowError):
                width = height = 0
            if width <= 0 or height <= 0:
                width, height = image_size(image)  # labelImg can leave <size> out or empty
            annotations = []
            objects = root.findall("object")
            for obj in objects:
                label = _label(obj.findtext("name"), skipped, "VOC objects")
                if label is None:
                    continue
                box = obj.find("bndbox")
                if box is None:
                    skipped["VOC objects without a bndbox"] += 1
                    continue
                outside: list = []
                try:
                    left, top = float(box.findtext("xmin", "")), float(box.findtext("ymin", ""))
                    right, bottom = float(box.findtext("xmax", "")), float(box.findtext("ymax", ""))
                    # VOC pixel indices start at 1.
                    geometry = [_unit(left - 1, width, outside), _unit(top - 1, height, outside),
                                _unit(right, width, outside), _unit(bottom, height, outside)]
                except ValueError:
                    skipped["VOC objects with unreadable coordinates"] += 1
                    continue
                shape = Annotation(label, "box", geometry)
                if _keep(shape, skipped, "VOC box"):
                    adjusted[CLAMPED] += bool(outside)
                    annotations.append(shape)
            if objects and not annotations:
                skipped[UNANNOTATED] += 1
            yield str(image), width, height, annotations, not objects
        except Exception as error:
            note(xml_file, error)


def read_native(source: Path, note):
    source = Path(source)
    with source.open(encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if not isinstance(record, dict) or "image" not in record or "annotations" not in record:
                    raise ValueError("not a Lannotex annotation record; import the export's annotations.jsonl")
                image = record["image"]
                path = Path(image["file_name"])
                if not path.is_file() and (source.parent / path.name).is_file():
                    path = source.parent / path.name  # the export travelled with its images
                yield (
                    str(path),
                    image["width"],
                    image["height"],
                    [Annotation.from_dict(a) for a in record["annotations"]],
                    record.get("status") == "empty",
                )
            except Exception as error:
                note(f"{source.name} line {number}", error)


def _labelme_image(file: Path, data: dict):
    """The image a LabelMe file describes: its imagePath, else the image sharing its name."""
    name = data.get("imagePath")
    if isinstance(name, str) and name.strip():
        name = name.replace("\\", "/")  # LabelMe on Windows writes ..\images\a.jpg
        for candidate in (file.parent / name, file.parent / Path(name).name):
            if candidate.is_file():
                return candidate.resolve()
    beside = _images_in(file.parent, {}).get(file.name[: -len(file.suffix)])
    if beside is not None:
        return beside.resolve()
    if isinstance(name, str) and name.strip():
        return (file.parent / name).resolve()  # reported as missing by the ingest loop, with its path
    raise ValueError("no imagePath, and no image beside the file with the same name")


def read_labelme(source: Path, skipped: Counter, note, cancel=None, adjusted: Counter | None = None):
    from .exporters import parse_labelme

    source = Path(source)
    adjusted = Counter() if adjusted is None else adjusted
    # One malformed file must not abort the rest of the folder.
    if source.is_dir():
        files = [f for f in _suffix_files(source, ".json", recursive=True) if f.name.lower() not in SIDECAR_JSON]
    else:
        files = [source]
    for file in files:
        try:
            data = json.loads(file.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict) or "shapes" not in data:
                skipped["JSON files that are not LabelMe"] += 1
                continue
            image = _labelme_image(file, data)
            if not _positive(data.get("imageWidth")) or not _positive(data.get("imageHeight")):
                data["imageWidth"], data["imageHeight"] = image_size(image)
            annotations, negative = parse_labelme(data, skipped, adjusted)
            if data.get("shapes") and not annotations:
                skipped[UNANNOTATED] += 1
            yield str(image), data["imageWidth"], data["imageHeight"], annotations, negative
        except Exception as error:
            note(file, error)


def _check_source(detected: str, source: Path) -> None:
    """Refuse a format that cannot describe this source, instead of importing nothing quietly."""
    suffix = source.suffix.lower()
    is_dir = source.is_dir()
    if detected == "native" and not (suffix == ".jsonl" or (is_dir and (source / "annotations.jsonl").is_file())):
        raise ValueError("Native import needs an annotations.jsonl file, or the export folder that holds it")
    if detected == "coco" and not (is_dir or suffix == ".json"):
        raise ValueError("COCO import needs a .json file, or a folder that contains one")
    if detected == "yolo" and not (is_dir or suffix in (".yaml", ".yml")):
        raise ValueError("YOLO import needs the dataset folder, or its data.yaml")
    if detected == "voc" and not (is_dir or suffix == ".xml"):
        raise ValueError("Pascal VOC import needs an .xml file, or a folder of them")
    if detected == "labelme" and not (is_dir or suffix == ".json"):
        raise ValueError("LabelMe import needs a .json file, or a folder of them")


def _fresh_ids(project, image_id, annotations: list) -> list:
    """Annotation ids are unique across a project. A copied label file (an augmented image, a
    duplicated dataset) carries ids that are already taken; those shapes get new ids."""
    taken: set[str] = set()
    ids = [a.id for a in annotations if isinstance(a.id, str)]
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        marks = ",".join("?" * len(chunk))
        rows = project.conn.execute(
            f"SELECT id FROM annotations WHERE id IN ({marks}) AND image_id IS NOT ?", (*chunk, image_id)
        )
        taken.update(r[0] for r in rows)
    result = []
    for a in annotations:
        if a.id in taken or not isinstance(a.id, str) or not a.id.strip():
            a = Annotation(a.label, a.kind, a.geometry, str(uuid.uuid4()))
        taken.add(a.id)
        result.append(a)
    return result


def _restore_labels(project, folder: Path) -> None:
    """A Lannotex export lists every label, including ones no shape uses: names in classes.json,
    and names with their colours in the labels.json a native export adds."""
    known = {r["name"] for r in project.labels()}

    def listed(name):
        try:
            data = json.loads((folder / name).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    wanted = []
    for entry in listed("labels.json"):
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            colour = entry.get("color")
            valid = isinstance(colour, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", colour)
            wanted.append((entry["name"], colour if valid else None))
    wanted.extend((name, None) for name in listed("classes.json") if isinstance(name, str))
    for name, colour in wanted:
        name = name.strip()
        if name and len(name) <= 120 and name not in known:
            if colour:
                project.add_label(name, colour)
            else:
                project.add_label(name)
            known.add(name)


def _ingest(project, path, width, height, annotations, negative) -> None:
    """Store one image's annotations, or leave no trace of it: a failure removes the image row
    and the labels this call created."""
    if image_size(path) != (width, height):
        raise ValueError("Source dimensions differ from annotation metadata")
    reference = project.reference(path)
    existing = project.conn.execute("SELECT * FROM images WHERE path=?", (reference,)).fetchone()
    if existing and (
        existing["status"] != "new"
        or project.conn.execute("SELECT 1 FROM drafts WHERE image_id=?", (existing["id"],)).fetchone()
    ):
        raise ValueError("Image already has annotations or a draft; skipped")
    annotations = [
        a if a.label == str(a.label).strip() else Annotation(str(a.label).strip(), a.kind, a.geometry, a.id)
        for a in annotations
    ]
    annotations = _fresh_ids(project, existing["id"] if existing else None, annotations)
    problems = validate_all(annotations, {a.label for a in annotations}, negative)
    if not problems and any(len(a.label) > 120 for a in annotations):
        problems = ["Labels are limited to 120 characters"]
    if problems:
        raise ValueError("; ".join(problems))
    known = {r["name"] for r in project.labels()}
    created, ident = [], None
    try:
        for label in sorted({a.label for a in annotations} - known):
            project.add_label(label)
            created.append(label)
        ident = project.add_image(path, width, height)
        if annotations or negative:
            project.save_annotations(ident, annotations, negative)
    except Exception:
        with project.conn:
            if ident is not None and not existing:
                for table in ("annotations", "drafts", "revisions", "team_links", "team_changes"):
                    project.conn.execute(f"DELETE FROM {table} WHERE image_id=?", (ident,))
                project.conn.execute("DELETE FROM images WHERE id=?", (ident,))
            for label in created:
                project.conn.execute(
                    "DELETE FROM labels WHERE name=? AND NOT EXISTS(SELECT 1 FROM annotations WHERE label=?)",
                    (label, label),
                )
        raise


def import_annotations(root, source, cancel, progress, fmt="auto"):
    """Import LabelMe, COCO, YOLO, Pascal VOC or native JSONL. Existing labelled images are
    never overwritten, and a shape this tool cannot represent is counted, not fatal."""
    from .storage import Project

    source = Path(source)
    if fmt != "auto" and fmt not in FORMATS:
        raise ValueError(f"Unknown import format: {fmt}. Choose one of: auto, {', '.join(FORMATS)}")
    if not source.exists():
        raise FileNotFoundError(f"No such file or folder: {source}")
    project = Project(root, create=False)
    count, errors, skipped, adjusted = 0, [], Counter(), Counter()
    cancelled = False

    def note(where, error):
        if len(errors) < 100:
            errors.append(f"{where}: {error}")

    try:
        detected = detect_format(source) if fmt == "auto" else fmt
        _check_source(detected, source)
        config = None
        if detected == "yolo" and source.is_file():
            config, source = source, source.parent
        if detected == "native" and source.is_dir():
            source = source / "annotations.jsonl"
        if detected == "native":
            records = read_native(source, note)
        elif detected == "coco":
            records = read_coco(source, skipped, adjusted, note)
        elif detected == "yolo":
            records = read_yolo(source, skipped, adjusted, note, config)
        elif detected == "voc":
            records = read_voc(source, skipped, adjusted, note)
        else:
            records = read_labelme(source, skipped, note, cancel, adjusted)
        _restore_labels(project, source if source.is_dir() else source.parent)

        records = iter(records)
        while True:
            try:
                path, width, height, annotations, negative = next(records)
            except StopIteration:
                break
            except Exception as error:  # a reader that cannot start still reports what was imported
                note(source, error)
                break
            if cancel.is_set():
                cancelled = True
                break
            try:
                _ingest(project, path, width, height, annotations, negative)
                if annotations or negative or detected in ("labelme", "native"):
                    count += 1
                    progress(count, f"Imported annotations for {count} images")
            except Exception as error:
                note(path, error)
        return {
            "added": count,
            "errors": errors,
            "cancelled": cancelled,
            "skipped_shapes": dict(skipped),
            "adjusted_shapes": dict(adjusted),
            "format": detected,
        }
    finally:
        project.close()


def _voc_image(xml_file: Path, root):
    name = (root.findtext("filename") or "").strip().replace("\\", "/")
    base = xml_file.parent
    roots = [base, base.parent / "JPEGImages", base.parent / "images", base.parent]
    cache: dict = {}
    for folder in roots:
        if name:
            for candidate in (folder / name, folder / Path(name).name):
                if candidate.is_file():
                    return candidate
        found = _images_in(folder, cache).get(xml_file.name[: -len(xml_file.suffix)])
        if found is not None:
            return found
    return None
