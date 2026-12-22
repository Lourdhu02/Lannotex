# Command line

The `lannotex` command launches the desktop app and runs headless jobs for scripts and CI.
Headless commands don't load Qt, so they work on servers without a display.

```text
lannotex [--version] <command> [options]
```

| Command | Purpose |
| --- | --- |
| *(none)* / `gui` | Launch the desktop app |
| `new` | Create an empty project |
| `import` | Import LabelMe, COCO, YOLO, VOC or native JSONL into a project |
| `analyze` | Validate a project and print a JSON report |
| `validate` | Check project health and fail on blocking findings |
| `export` | Export a project to a folder |
| `invite` | Create a reviewer token for a team project |
| `host` | Serve a team project |

You can also run `python -m lannotex` with the same arguments.

## `lannotex new`

```bash
lannotex new ./my-dataset
```

Creates `my-dataset/project.sqlite3`. The folder is created if needed.

## `lannotex import`

```bash
lannotex import ./my-dataset ./coco/instances.json
lannotex import ./my-dataset ./yolo-dataset --format yolo
```

The format is detected from the file or folder; `--format` takes `auto` (default), `labelme`,
`coco`, `yolo`, `voc` or `native`. Images that already carry annotations are never overwritten.
Skipped shapes and per-file errors go to stderr.

## `lannotex analyze`

```bash
lannotex analyze ./my-dataset
```

Prints a JSON health report to stdout:

```json
{
  "total": 1200,
  "labeled": 1150,
  "unlabeled": 40,
  "negative": 10,
  "boxes": 4310,
  "polygons": 220,
  "classes": 0,
  "distribution": {"car": 3900, "person": 630},
  "problems": ["images/0412.jpg: Missing source image"],
  "problems_truncated": 0,
  "cancelled": false,
  "drafts": 2
}
```

`problems` lists up to 200 images that an export would skip, with the reason: validation
errors, a missing file, missing dimensions or an unsaved recovery draft. `problems_truncated`
counts any beyond the first 200. Progress goes to stderr, so stdout stays valid JSON.
Use `analyze` for a report without failing on dataset findings.

## `lannotex validate`

```bash
lannotex validate ./my-dataset --strict
```

Runs the same checks without loading Qt. JSON on stdout includes the usual health
report plus `validation`: the number of hard findings, the first hard finding if
there is one, and warning counts by reason. The exit decision counts all findings,
even if the display list is truncated. A short summary goes to stderr.

Exit code is `1` on hard errors, such as missing images or invalid dimensions,
or if the project could not be opened. `--strict` also exits `1` for warnings:
unannotated images, invalid box size or geometry, polygons with duplicate vertices
or zero area, self-intersections, and recovery drafts. Intentional no-target images
are not unannotated. Exit code `0` means no findings blocked validation.

## `lannotex export`

```bash
lannotex export ./my-dataset ./exports --format "YOLO boxes"
```

| Option | Values |
| --- | --- |
| `--format` | `Labelme JSON` (default), `YOLO boxes`, `YOLO segments`, `Pascal VOC`, `COCO JSON`, `Classification CSV`, `Native JSONL` |
| `--split` | Divide a YOLO export into train/val/test at 80/10/10. An error with any other format |
| `--seed` | Seed for `--split` (default `0`), so a split can be reproduced |
| `--link` | Hard-link images into the export instead of copying them. Saves space, but a tool that rewrites an exported image then rewrites your original |

The command prints the export folder and the number of images included. Counts of images
that were skipped or left out, warnings, and the reason for each skipped image go to stderr.
The exit code is `0` when the export was written, even if some images were skipped, and `1`
when it could not run at all, for example when the folder is not a project. See
[Import & export](guide/import-export.md) for the output layout.

## `lannotex invite`

```bash
lannotex invite ./my-dataset "Alice"
```

Prints a new private reviewer token **once**. The project stores only its hash. Give it
to the reviewer over a private channel.

## `lannotex host`

```bash
lannotex host ./my-dataset --bind 0.0.0.0 --port 8765
lannotex host ./my-dataset --bind 0.0.0.0 --cert server.pem --key server-key.pem
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--bind` | `127.0.0.1` | Interface to listen on. Use `0.0.0.0` for your LAN. |
| `--port` | `8765` | TCP port |
| `--cert`, `--key` | none | PEM files to serve over HTTPS |

Press ++ctrl+c++ to stop. See [Team projects](TEAM.md) for the full workflow and security
notes.
