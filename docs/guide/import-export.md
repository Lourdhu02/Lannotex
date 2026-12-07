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
expect the images beside the annotations. Those are hard-linked when the export is on the same
drive, so they take no extra space, and copied otherwise. Your originals are never modified.

### What gets skipped

An image is left out of the export, and listed in `manifest.json`, if:

- its source file is missing,
- an annotation fails validation, or
- it has an unsaved recovery draft. Save it first.

Run **View → Analysis** or `lannotex analyze` beforehand to find these images.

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

- Images are **hard-linked** into `images/` when the export is on the same drive, so they
  take no extra space. Otherwise they're copied. Your originals are never modified.
- Images marked **No target objects** get an empty label file, so YOLO learns them as
  background.
- Images you haven't annotated yet are **left out**. If they were included, YOLO would
  treat them as "nothing here".
- Answer **yes** to the split prompt (or pass `--split` on the command line) to divide the
  export into `train`, `val` and `test` at 80/10/10. Each image's set is derived from its id
  and the seed, so the same project and seed always produce the same split, and re-exporting
  never moves an image between sets. `--seed` changes it.
- Without a split, every image goes in one set and `train` and `val` both point at it. That is
  fine for a smoke test and useless for measuring accuracy.
- On a dataset too small for the ratio to give every set an image, one image is moved into
  `val` (and `test`) anyway, because YOLO will not train against an empty validation set.
- If you move the export folder, update `path:` in `data.yaml`.

## Importing annotations

**Project → Import annotations…** (a file) and **Import LabelMe folder…** (any dataset folder,
despite the name) accept any of these, and work out which one you gave them:

| Give it | Recognised by |
| --- | --- |
| **LabelMe** `.json` file or folder | `shapes` in the file |
| **COCO** `.json`, or a folder that holds one | `images` and `annotations` in the file, however large it is |
| **YOLO** dataset folder, or its `data.yaml` | a `data.yaml`, `images/` beside `labels/`, or `.txt` files beside the images with a `classes.txt` |
| **Pascal VOC** folder or `.xml` | an `Annotations/` folder (also inside `VOCdevkit/VOC2012/`), or XML files whose root is `<annotation>` |
| **Native JSONL** export | the `.jsonl` suffix, or the export folder |
| Any **Lannotex export folder** | its `manifest.json`, which names the format |

On the command line, `lannotex import <project> <source>` does the same, and `--format`
overrides the detection. It exits with status 1, and one line saying why, when the project
or source is missing, the format cannot describe the source, or nothing could be imported.

What carries over:

- **COCO**: boxes, and polygon segmentation. An object made of several regions becomes one
  polygon per region. RLE masks are counted and skipped. Images are looked for beside the
  JSON, in `images/`, and in sibling folders, so `annotations/instances_train2017.json` with
  `train2017/` next to it works as it is. A folder with one JSON per split (Roboflow) is read
  whole.
- **YOLO**: boxes, and segmentation lines with three or more points. Class names come from
  `data.yaml` (list or mapping, class ids kept as written), or `classes.txt`/`classes.json`.
  Every split folder is read, in either `images/train` or `train/images` order. A label
  belongs to the image with the same name, so `frame.rf.0a1b.txt` goes with
  `frame.rf.0a1b.jpg`. A `data.yaml` kept apart from the data is followed through its
  `path:`. Prediction files (a confidence column) and pose labels are counted and skipped.
- **VOC**: boxes. VOC stores no polygons, so a polygon exported to VOC returns as its box.
- **Native JSONL**: everything, including annotation ids. Label colours and labels no shape
  uses return when the export's `labels.json` and `classes.json` are still beside it.

A line or shape that cannot be represented is counted and reported in the import summary; it
never stops the rest of the file, and a file that cannot be read never stops the files after
it. A shape that reaches past the image edge is clamped to it in every format, and one that
lies wholly outside is skipped.

An image is imported as **No targets** only when its annotation file really says it is
empty: an empty YOLO label file, a COCO image with no annotations, a VOC file with no
objects. If it had shapes and every one of them was skipped, it arrives **unlabelled**
instead, and the summary says how many did, so a dataset Lannotex could not fully read never
turns into background images.

Each referenced image is checked: it must exist, and its dimensions must match the
annotation file (when the file gives none, they are read from the image). Labels you don't
have yet are created. An image that already has annotations or a draft in the project is
**skipped, never overwritten**. Errors are listed per file. If an image fails, nothing of it
is left behind.

!!! note "Importing an export back into the project it came from"
    YOLO, COCO and VOC exports carry their own copy of each image, and an image is identified
    by its path. Importing such an export into the project that produced it therefore adds
    the copies as new images beside the originals. Import into a new project instead.

See [Coming from LabelMe](../migrate-from-labelme.md) for which LabelMe shape types are
supported.

## Headless export

```bash
lannotex export ./my-dataset ./exports --format "COCO JSON"
```

See [Command line](../cli.md).
