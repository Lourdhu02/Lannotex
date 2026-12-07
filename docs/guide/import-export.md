# Import & export

## Export formats

| Format | Contains | Use it for |
| --- | --- | --- |
| **Labelme JSON** | One JSON per image: boxes as `rectangle`, polygons, classes as `flags` | LabelMe and tools that read its format |
| **YOLO boxes** | Ready-to-train Ultralytics dataset: `images/`, `labels/`, `data.yaml` | YOLO detection training |
| **YOLO segments** | The same layout, with polygons as normalized point lists | YOLO segmentation training |
| **Pascal VOC** | `Annotations/*.xml`, `JPEGImages/`, `ImageSets/Main/` | Tools that read the VOC layout |
| **COCO JSON** | One `coco.json` with boxes, polygon segmentations, and areas | Detection and instance segmentation |
| **Classification CSV** | One row per image, one 0/1 column per class | Image classification |
| **Native JSONL** | Every annotation with its ID and status | Lossless backup and round-trips |

Shapes that a format can't represent are counted and reported, not silently dropped:
YOLO boxes skips polygons and classes, COCO skips classes, and the CSV skips shapes.

### Output layout

Each export creates a new folder, so earlier exports are never overwritten:

```text
Lannotex-export-1a2b3c4d/
├── manifest.json          # format, counts, skipped images and reasons
├── classes.json           # label list; YOLO class IDs follow this order
├── classification.csv
├── images.jsonl
├── annotations.jsonl
└── 00000001_street.json   # per-image files (Labelme JSON)
```

Images are **referenced, not copied**, except for YOLO, Pascal VOC and COCO, whose layouts
expect the images beside the annotations. Those are **copied**, so nothing a training tool does
to the export can touch your originals.

To save disk space, `lannotex export --link` hard-links the images instead of copying them
(falling back to a copy across drives). A hard link *is* the original file under a second name:
a tool that rewrites an exported image in place rewrites your original too. Only use it with
tools you know leave images alone.

### What gets skipped

An image is left out of the export, and listed in `manifest.json`, if:

- its source file is missing,
- its stored width or height is not positive,
- an annotation fails validation, or
- it has an unsaved recovery draft. Save it first.

Run **View → Analysis** or `lannotex analyze` beforehand to find these images: it lists exactly
the images an export will skip, with the same reasons. If one image cannot be written (a full
disk, a permission error), it is listed and the export carries on with the rest.

**Native JSONL** is the exception, because it is your backup: an image whose file has gone
missing, or that has a recovery draft, is still exported with its saved annotations and noted
under `warnings` in `manifest.json`. It also writes `labels.json`, the labels with their colours.

### What the detection formats leave out

YOLO, COCO and Pascal VOC read an image with no objects as "nothing to find here", so only
images you marked **No target objects** are exported that way. Two kinds of image are left out
instead, and counted in the summary and in `manifest.json`:

- `unlabeled`: images you have not annotated yet.
- `excluded`: images that only carry image classes, which these formats cannot hold.

Shapes are converted rather than dropped: **YOLO boxes** and **Pascal VOC** write a polygon as
its bounding box, and **YOLO segments** writes a box as its four corners.

### YOLO: ready to train

The YOLO export is a complete [Ultralytics](https://docs.ultralytics.com/datasets/detect/)
dataset:

```text
Lannotex-export-1a2b3c4d/
├── data.yaml              # path, train/val, class names
├── images/00000001_street.jpg
└── labels/00000001_street.txt   # class cx cy w h, normalized
```

```bash
yolo detect train data=Lannotex-export-1a2b3c4d/data.yaml model=yolo11n.pt
```

- Images are **copied** into `images/`. Pass `--link` to hard-link them instead; see above
  for what that risks.
- Images marked **No target objects** get an empty label file, so YOLO learns them as
  background.
- Images you haven't annotated yet are **left out**. If they were included, YOLO would
  treat them as "nothing here".
- Answer **yes** to the split prompt (or pass `--split` on the command line) to divide the
  export into `train`, `val` and `test` at 80/10/10. Each image's set is derived from its id
  and the seed, so the same project and seed always produce the same split, and re-exporting
  a growing dataset keeps each image in its set. `--seed` changes it. The seed is recorded in
  `manifest.json`.
- Without a split, every image goes in one set and `train` and `val` both point at it. That is
  fine for a smoke test and useless for measuring accuracy.
- On a dataset too small for the ratio to give every set an image, one image is moved into
  the empty set anyway, because YOLO will not train against an empty `train` or `val`. With
  two images you get one in each and an empty `test`. The moved images are listed under
  `rebalanced` in `manifest.json`. Once the dataset has grown enough to fill every set
  unaided, they go back to the set their id gives them. This is the one case where an image
  changes set between exports.
- If you move the export folder, update `path:` in `data.yaml`.

## Importing annotations

**Project → Import annotations…** and **Import LabelMe folder…** accept any of these, and
work out which one you gave them:

| Give it | Recognised by |
| --- | --- |
| **LabelMe** `.json` file or folder | `shapes` in the file |
| **COCO** `.json` | `images`, `annotations` and `categories` |
| **YOLO** dataset folder | a `data.yaml`, or `images/` beside `labels/` |
| **Pascal VOC** folder or `.xml` | an `Annotations/` folder, or XML files |
| **Native JSONL** export | the `.jsonl` suffix |

On the command line, `lannotex import <project> <source>` does the same, and `--format`
overrides the detection.

What carries over:

- **COCO**: boxes, and polygon segmentation. RLE masks are counted and skipped.
- **YOLO**: boxes, and segmentation lines with three or more points. Class names come from
  `data.yaml`, or `classes.txt`/`classes.json`. Every split folder is read.
- **VOC**: boxes. VOC stores no polygons, so a polygon exported to VOC returns as its box.

A line or shape that cannot be represented is counted and reported in the import summary; it
never stops the rest of the file.

Each referenced image is checked: it must exist, and its dimensions must match the
annotation file. Labels you don't have yet are created. An image that already has
annotations or a draft in the project is **skipped, never overwritten**. Errors are
listed per file.

See [Coming from LabelMe](../migrate-from-labelme.md) for which LabelMe shape types are
supported.

## Headless export

```bash
lannotex export ./my-dataset ./exports --format "COCO JSON"
```

See [Command line](../cli.md).
