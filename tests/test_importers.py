"""Reading datasets written by other tools, including round-trips through our own exports."""

import json
import threading
from collections import Counter
from pathlib import Path

import pytest
from PIL import Image

from lannotex.domain import Annotation
from lannotex.exporters import export_project, parse_labelme
from lannotex.importers import detect_format, import_annotations, parse_class_names, parse_names
from lannotex.storage import Project

BOX = [0.1, 0.2, 0.5, 0.6]
POLYGON = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.8]]


def seeded_project(tmp_path, name="project", count=4, polygons=True):
    root = tmp_path / name
    project = Project(root)
    project.add_label("cat")
    project.add_label("dog")
    for i in range(count):
        path = root / f"img{i}.png"
        Image.new("RGB", (200, 100), "#406080").save(path)
        ident = project.add_image(path, 200, 100)
        shapes = [Annotation("dog", "box", list(BOX))]
        if polygons:
            shapes.append(Annotation("cat", "polygon", [list(p) for p in POLYGON]))
        project.save_annotations(ident, shapes)
    project.close()
    return root


def empty_project(tmp_path, name):
    root = tmp_path / name
    Project(root).close()
    return root


def run_import(target, source, fmt="auto"):
    return import_annotations(target, source, threading.Event(), lambda *a: None, fmt=fmt)


def test_detect_format(tmp_path):
    folder = tmp_path / "ds"
    (folder / "Annotations").mkdir(parents=True)
    (folder / "Annotations" / "a.xml").write_text("<annotation/>")
    assert detect_format(folder) == "voc"

    yolo = tmp_path / "yolo"
    yolo.mkdir()
    (yolo / "data.yaml").write_text("names:\n  0: cat\n")
    assert detect_format(yolo) == "yolo"

    coco = tmp_path / "c.json"
    coco.write_text('{"images": [], "annotations": [], "categories": []}')
    assert detect_format(coco) == "coco"

    labelme = tmp_path / "l.json"
    labelme.write_text('{"shapes": [], "imagePath": "x.png"}')
    assert detect_format(labelme) == "labelme"

    assert detect_format(tmp_path / "x.jsonl") == "native"
    with pytest.raises(ValueError):
        detect_format(tmp_path / "x.txt")


def test_parse_names_handles_both_yaml_shapes():
    assert parse_names('names:\n  0: "cat"\n  1: dog\nnc: 2\n') == ["cat", "dog"]
    assert parse_names("names: ['cat', 'dog']\n") == ["cat", "dog"]
    assert parse_names("names:\n  - cat\n  - dog\n") == ["cat", "dog"]
    assert parse_names("path: x\n") == []


def test_coco_round_trip(tmp_path):
    source = seeded_project(tmp_path, "src")
    exported = export_project(source, tmp_path / "out", "COCO JSON", threading.Event(), lambda *a: None)
    target = empty_project(tmp_path, "dst")

    result = run_import(target, Path(exported["path"]) / "coco.json")
    assert result["format"] == "coco"
    assert result["added"] == 4 and not result["errors"]

    project = Project(target, create=False)
    try:
        assert {r["name"] for r in project.labels()} == {"cat", "dog"}
        for row in project.images():
            kinds = sorted(a.kind for a in project.load_annotations(row["id"]))
            assert kinds == ["box", "polygon"]
            box = next(a for a in project.load_annotations(row["id"]) if a.kind == "box")
            assert all(abs(got - want) < 0.01 for got, want in zip(box.geometry, BOX, strict=True))
    finally:
        project.close()


def test_yolo_round_trip_with_split(tmp_path):
    source = seeded_project(tmp_path, "src", count=6, polygons=False)
    exported = export_project(
        source, tmp_path / "out", "YOLO boxes", threading.Event(), lambda *a: None, split=True, seed=5
    )
    target = empty_project(tmp_path, "dst")

    result = run_import(target, Path(exported["path"]))
    assert result["format"] == "yolo"
    assert result["added"] == 6, "every split folder must be read"

    project = Project(target, create=False)
    try:
        # classes.json travels with the export, so a label no shape uses comes back too.
        assert {r["name"] for r in project.labels()} == {"cat", "dog"}
        for row in project.images():
            shapes = project.load_annotations(row["id"])
            assert len(shapes) == 1 and shapes[0].label == "dog"
            assert all(abs(got - want) < 0.01 for got, want in zip(shapes[0].geometry, BOX, strict=True))
    finally:
        project.close()


def test_yolo_segments_round_trip(tmp_path):
    source = seeded_project(tmp_path, "src", count=2)
    exported = export_project(source, tmp_path / "out", "YOLO segments", threading.Event(), lambda *a: None)
    target = empty_project(tmp_path, "dst")

    result = run_import(target, Path(exported["path"]))
    assert result["added"] == 2
    project = Project(target, create=False)
    try:
        shapes = project.load_annotations(project.images()[0]["id"])
        assert [a.kind for a in shapes] == ["polygon", "polygon"]
        assert sorted(len(a.geometry) for a in shapes) == [3, 4], "the box travels as its four corners"
    finally:
        project.close()


def test_voc_round_trip(tmp_path):
    source = seeded_project(tmp_path, "src", count=3)
    exported = export_project(source, tmp_path / "out", "Pascal VOC", threading.Event(), lambda *a: None)
    target = empty_project(tmp_path, "dst")

    result = run_import(target, Path(exported["path"]))
    assert result["format"] == "voc"
    assert result["added"] == 3

    project = Project(target, create=False)
    try:
        shapes = project.load_annotations(project.images()[0]["id"])
        assert sorted(a.label for a in shapes) == ["cat", "dog"], "the polygon arrives as its box"
        assert all(a.kind == "box" for a in shapes)
        box = next(a for a in shapes if a.label == "dog")
        assert all(abs(got - want) < 0.02 for got, want in zip(box.geometry, BOX, strict=True))
    finally:
        project.close()


def test_bad_shapes_are_counted_not_fatal(tmp_path):
    folder = tmp_path / "yolo"
    (folder / "images").mkdir(parents=True)
    (folder / "labels").mkdir(parents=True)
    Image.new("RGB", (100, 100)).save(folder / "images" / "a.png")
    (folder / "data.yaml").write_text("names:\n  0: cat\n")
    (folder / "labels" / "a.txt").write_text(
        "0 0.5 0.5 0.4 0.4\n"  # good box
        "0 0.5 0.5 0.0 0.0\n"  # zero area
        "cat 1 2 3 4\n"  # not numbers
        "0 0.1 0.1 0.2\n"  # wrong field count
    )
    target = empty_project(tmp_path, "dst")
    result = run_import(target, folder)
    assert result["added"] == 1
    reasons = result["skipped_shapes"]
    assert any("not numbers" in r for r in reasons)
    assert any("unexpected field count" in r for r in reasons)
    assert any("box" in r for r in reasons)


def test_import_does_not_overwrite_existing_work(tmp_path):
    source = seeded_project(tmp_path, "src", count=1)
    exported = export_project(source, tmp_path / "out", "COCO JSON", threading.Event(), lambda *a: None)
    first = run_import(empty_project(tmp_path, "dst"), Path(exported["path"]) / "coco.json")
    assert first["added"] == 1

    again = run_import(tmp_path / "dst", Path(exported["path"]) / "coco.json")
    assert again["added"] == 0
    assert any("already has annotations" in e for e in again["errors"])


# --- Datasets as other tools write them -------------------------------------------------


def picture(path, size=(200, 100), **options):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, "#406080").save(path, **options)
    return path


def state(root):
    """{image file name: (status, [(kind, label, geometry)])} and the label names."""
    project = Project(root, create=False)
    try:
        images = {
            Path(row["path"]).name: (
                row["status"],
                [(a.kind, a.label, a.geometry) for a in project.load_annotations(row["id"])],
            )
            for row in project.images()
        }
        return images, [r["name"] for r in project.labels()]
    finally:
        project.close()


def coco_dataset(folder, count, name="instances.json"):
    """Key order as pycocotools and the official files write it: categories come last."""
    images, annotations = [], []
    for i in range(count):
        picture(folder / f"im{i:03d}.jpg")
        images.append({"id": i + 1, "file_name": f"im{i:03d}.jpg", "width": 200, "height": 100,
                       "license": 1, "date_captured": "2026-01-01 00:00:00", "coco_url": "", "flickr_url": ""})
        annotations.append({"id": i + 1, "image_id": i + 1, "category_id": 3, "bbox": [20, 20, 60, 40],
                            "area": 2400, "iscrowd": 0, "segmentation": []})
    data = {"info": {"description": "hand-written", "year": 2026}, "licenses": [{"id": 1, "name": "x"}],
            "images": images, "annotations": annotations, "categories": [{"id": 3, "name": "car"}]}
    (folder / name).write_text(json.dumps(data))
    return folder / name


def test_coco_is_detected_however_long_the_file_is(tmp_path):
    file = coco_dataset(tmp_path / "ds", 120)
    assert file.stat().st_size > 4096 and '"categories"' not in file.read_text()[:4096]
    assert detect_format(file) == "coco"
    result = run_import(empty_project(tmp_path, "dst"), file)
    assert result["format"] == "coco" and result["added"] == 120 and not result["errors"]


def test_own_coco_export_is_detected_from_file_and_folder(tmp_path):
    source = seeded_project(tmp_path, "src", count=60)
    exported = Path(export_project(source, tmp_path / "out", "COCO JSON", threading.Event(), lambda *a: None)["path"])
    assert detect_format(exported / "coco.json") == "coco"
    assert detect_format(exported) == "coco"
    assert run_import(empty_project(tmp_path, "dst"), exported)["added"] == 60


def test_own_export_folders_are_detected(tmp_path):
    source = seeded_project(tmp_path, "src", count=2)
    for name, expected in (("Native JSONL", "native"), ("Labelme JSON", "labelme"), ("Pascal VOC", "voc")):
        exported = Path(export_project(source, tmp_path / expected, name, threading.Event(), lambda *a: None)["path"])
        assert detect_format(exported) == expected
        result = run_import(empty_project(tmp_path, "dst-" + expected), exported)
        assert result["added"] == 2 and not result["errors"], name
        assert not any("not LabelMe" in reason for reason in result["skipped_shapes"])


def test_roboflow_coco_folder(tmp_path):
    coco_dataset(tmp_path / "ds" / "train", 2, name="_annotations.coco.json")
    coco_dataset(tmp_path / "ds" / "valid", 1, name="_annotations.coco.json")
    assert detect_format(tmp_path / "ds") == "coco"
    assert run_import(empty_project(tmp_path, "dst"), tmp_path / "ds")["added"] == 3


def test_standard_coco_layout_finds_images_in_a_sibling_folder(tmp_path):
    file = coco_dataset(tmp_path / "coco" / "annotations", 2, name="instances_train2017.json")
    (tmp_path / "coco" / "train2017").mkdir()
    for image in (tmp_path / "coco" / "annotations").glob("*.jpg"):
        image.rename(tmp_path / "coco" / "train2017" / image.name)
    result = run_import(empty_project(tmp_path, "dst"), file)
    assert result["added"] == 2 and not result["skipped_shapes"]


def test_coco_missing_images_are_named(tmp_path):
    file = coco_dataset(tmp_path / "ds", 1)
    (tmp_path / "ds" / "im000.jpg").unlink()
    result = run_import(empty_project(tmp_path, "dst"), file)
    assert result["added"] == 0
    assert result["skipped_shapes"] == {"COCO images whose file is missing": 1}
    assert any("im000.jpg" in error for error in result["errors"])


def test_coco_content_edge_cases(tmp_path):
    folder = tmp_path / "ds"
    names = ["multi", "rle", "ring", "nan", "nosize", "empty", "oob"]
    for name in names:
        picture(folder / f"{name}.jpg")
    images = [{"id": i, "file_name": f"{n}.jpg", "width": 200, "height": 100} for i, n in enumerate(names, 1)]
    del images[4]["width"], images[4]["height"]
    square = [10, 10, 60, 10, 60, 40, 10, 40]
    annotations = [
        {"id": 1, "image_id": 1, "category_id": 1, "bbox": [10, 10, 150, 80],
         "segmentation": [square, [110, 50, 160, 50, 160, 90, 110, 90]]},
        {"id": 2, "image_id": 2, "category_id": 1, "bbox": [0, 0, 10, 10], "iscrowd": 1,
         "segmentation": {"size": [100, 200], "counts": "abc"}},
        {"id": 3, "image_id": 3, "category_id": 1, "bbox": [10, 10, 50, 30], "segmentation": [square + [10, 10]]},
        {"id": 4, "image_id": 4, "category_id": 1, "bbox": [float("nan"), 0, 10, 10]},
        {"id": 5, "image_id": 5, "category_id": 1, "bbox": [20, 20, 60, 40]},
        {"id": 6, "image_id": 7, "category_id": 1, "bbox": [150, 50, 100, 100]},
        {"id": 7, "category_id": 1, "bbox": [0, 0, 5, 5]},  # no image_id
        {"id": 8, "image_id": 1, "category_id": 1, "bbox": [1, 2, 3]},
    ]
    file = folder / "c.json"
    file.write_text("\ufeff" + json.dumps({"images": images, "annotations": annotations,
                                            "categories": [{"id": 1, "name": " car "}]}), encoding="utf-8")
    result = run_import(empty_project(tmp_path, "dst"), file)
    assert not result["errors"]
    images, labels = state(tmp_path / "dst")
    assert labels == ["car"], "labels are stripped the same way the project stores them"
    assert [kind for kind, _, _ in images["multi.jpg"][1]] == ["polygon", "polygon"], "one polygon per ring"
    assert images["rle.jpg"][0] == "new", "an unreadable mask is not a background image"
    assert images["nan.jpg"][0] == "new", "NaN must not become a full-image box"
    assert len(images["ring.jpg"][1][0][2]) == 4, "the repeated closing vertex is dropped"
    assert images["nosize.jpg"][0] == "done", "the size comes from the image when the JSON omits it"
    assert images["empty.jpg"][0] == "empty"
    assert images["oob.jpg"][1][0][2] == [0.75, 0.5, 1.0, 1.0]
    assert result["adjusted_shapes"] == {"shapes clamped to the image edge": 1}
    reasons = result["skipped_shapes"]
    assert reasons["COCO RLE masks (not supported yet)"] == 1
    assert reasons["COCO annotations that are malformed"] == 3
    assert reasons["images left unlabelled because every shape was skipped"] == 2


def test_parse_class_names_reads_what_tools_write():
    assert parse_class_names("names:\n  0: cat\n  2: bird\n") == {0: "cat", 2: "bird"}
    assert parse_names("names:\n- cat\n- dog\n") == ["cat", "dog"], "yaml.safe_dump puts items at column 0"
    assert parse_names("names: {0: cat, 1: dog}\n") == ["cat", "dog"]
    assert parse_names("names: [\n  'cat',\n  'dog'\n]\nnc: 2\n") == ["cat", "dog"]
    assert parse_names("names: ['traffic light, red', \"dog\"]\n") == ["traffic light, red", "dog"]
    assert parse_names("\ufeffnames:\n  0: cat\n") == ["cat"]
    assert parse_names("names:\n  0: cat   # the cat\n  1: 'it''s'\n") == ["cat", "it's"]
    assert parse_names('names:\n  0: "caf\\u00e9"\n  1: "a#b"\n  2: "say \\"hi\\""\n') == ["café", "a#b", 'say "hi"']
    assert parse_names('names:\n  0: "café"\n  1: "\\ud83d\\ude00 x"\n  2: "😀 y"\n') == ["café", "😀 x", "😀 y"]
    assert parse_names("names:\n  0: person: standing\n  1: rock 'n' roll\n") == ["person: standing", "rock 'n' roll"]


def yolo_dataset(folder, labels, yaml="names:\n  0: cat\n  1: dog\n", layout=("images", "labels")):
    for name, text in labels.items():
        picture(folder / layout[0] / f"{name}.jpg")
        (folder / layout[1]).mkdir(parents=True, exist_ok=True)
        (folder / layout[1] / f"{name}.txt").write_text(text)
    if yaml:
        (folder / "data.yaml").write_text(yaml, encoding="utf-8")
    return folder


def test_yolo_names_with_odd_characters_round_trip(tmp_path):
    root = tmp_path / "src"
    project = Project(root)
    names = ["café", "a#b", 'say "hi"', "😀 emoji", "it's"]
    for name in names:
        project.add_label(name)
    path = picture(root / "a.png")
    project.save_annotations(project.add_image(path, 200, 100), [Annotation(n, "box", list(BOX)) for n in names])
    project.close()
    exported = export_project(root, tmp_path / "out", "YOLO boxes", threading.Event(), lambda *a: None)
    (Path(exported["path"]) / "classes.json").unlink()  # the names must survive on data.yaml alone
    run_import(empty_project(tmp_path, "dst"), Path(exported["path"]))
    images, labels = state(tmp_path / "dst")
    assert sorted(labels) == sorted(names)
    assert sorted(label for _, label, _ in images[next(iter(images))][1]) == sorted(names)


def test_yolo_sparse_class_ids_keep_their_names(tmp_path):
    folder = yolo_dataset(tmp_path / "ds", {"a": "2 0.5 0.5 0.2 0.2\n1 0.5 0.5 0.2 0.2\n"},
                          yaml="names:\n  0: cat\n  2: bird\n")
    result = run_import(empty_project(tmp_path, "dst"), folder)
    images, labels = state(tmp_path / "dst")
    assert labels == ["bird"] and [label for _, label, _ in images["a.jpg"][1]] == ["bird"]
    assert result["skipped_shapes"] == {"YOLO lines whose class id is not in the names list": 1}


def test_yolo_matches_labels_to_dotted_and_upper_case_image_names(tmp_path):
    folder = tmp_path / "ds"
    boxes = {"frame_jpg.rf.0a1b2c": "0 0.2 0.2 0.1 0.1\n", "v1.0001": "0 0.3 0.3 0.1 0.1\n",
             "v1.0002": "0 0.4 0.4 0.1 0.1\n"}
    yolo_dataset(folder, boxes, layout=("train/images", "train/labels"))  # Roboflow puts the split first
    picture(folder / "train" / "images" / "v1.jpg")  # has no label file, and must not steal one
    picture(folder / "train" / "images" / "UP.JPG")
    (folder / "train" / "labels" / "UP.txt").write_text("1 0.5 0.5 0.1 0.1\n")
    result = run_import(empty_project(tmp_path, "dst"), folder)
    assert result["added"] == 4 and not result["errors"] and not result["skipped_shapes"]
    images, _ = state(tmp_path / "dst")
    assert "v1.jpg" not in images
    assert images["v1.0001.jpg"][1][0][2][0] == pytest.approx(0.25)
    assert images["v1.0002.jpg"][1][0][2][0] == pytest.approx(0.35)
    assert images["UP.JPG"][1][0][1] == "dog"


def test_yolo_unreadable_lines_do_not_make_a_background_image(tmp_path):
    folder = yolo_dataset(tmp_path / "ds", {
        "allbad": "0 0.5 0.5 0.2 0.2 0.91\n1 0.5 0.5 0.2 0.2 0.80\n",  # predictions, with confidence
        "nan": "0 nan nan nan nan\n",
        "fraction": "0.9 0.5 0.5 0.2 0.2\n",
        "neg": "",
        "ok": "\n0 0.5 0.5 0.2 0.2\r\n",
    })
    result = run_import(empty_project(tmp_path, "dst"), folder)
    images, _ = state(tmp_path / "dst")
    assert images["neg.jpg"][0] == "empty", "an empty label file is how YOLO says nothing is here"
    assert images["ok.jpg"][0] == "done"
    for name in ("allbad.jpg", "nan.jpg", "fraction.jpg"):
        assert images[name] == ("new", []), name
    reasons = result["skipped_shapes"]
    assert reasons["YOLO prediction lines (confidence column)"] == 2
    assert reasons["YOLO lines with values that are not finite numbers"] == 1
    assert reasons["YOLO lines whose class id is not a whole number"] == 1
    assert reasons["images left unlabelled because every shape was skipped"] == 3
    assert result["added"] == 2


def test_yolo_flat_labelimg_layout(tmp_path):
    folder = tmp_path / "flat"
    picture(folder / "a.jpg")
    (folder / "a.txt").write_text("1 0.5 0.5 0.2 0.2\n")
    (folder / "classes.txt").write_text("cat\ndog\n")
    (folder / "README.txt").write_text("not a label file\n")
    assert detect_format(folder) == "yolo"
    result = run_import(empty_project(tmp_path, "dst"), folder)
    assert result["added"] == 1 and not result["skipped_shapes"] and not result["errors"]
    assert state(tmp_path / "dst")[0]["a.jpg"][1][0][1] == "dog"


def test_yolo_label_studio_layout(tmp_path):
    folder = yolo_dataset(tmp_path / "ls", {"a": "0 0.5 0.5 0.2 0.2\n"}, yaml=None)
    (folder / "classes.txt").write_text("cat\n")
    (folder / "notes.json").write_text(json.dumps({"categories": [{"id": 0, "name": "cat"}], "info": {}}))
    assert detect_format(folder) == "yolo"
    assert run_import(empty_project(tmp_path, "dst"), folder)["added"] == 1


def test_yolo_data_yaml_can_point_at_the_dataset(tmp_path):
    yolo_dataset(tmp_path / "datasets" / "c8", {"a": "0 0.5 0.5 0.2 0.2\n"}, yaml=None,
                 layout=("images/train", "labels/train"))
    config = tmp_path / "cfg"
    config.mkdir()
    (config / "data.yaml").write_text("path: ../datasets/c8  # dataset root\ntrain: images/train\nnames:\n  0: cat\n")
    assert run_import(empty_project(tmp_path, "dst"), config)["added"] == 1
    # The data file itself can be picked, which is what the file dialog offers.
    assert run_import(empty_project(tmp_path, "dst2"), config / "data.yaml")["added"] == 1


def test_yolo_ignores_an_ancestor_folder_called_labels(tmp_path):
    folder = tmp_path / "labels" / "flat"
    picture(folder / "a.jpg")
    (folder / "a.txt").write_text("0 0.5 0.5 0.2 0.2\n")
    (folder / "README.txt").write_text("hello\n")
    (folder / "classes.txt").write_text("cat\n")
    result = run_import(empty_project(tmp_path, "dst"), folder, fmt="yolo")
    assert result["added"] == 1 and not result["skipped_shapes"]


def test_yolo_without_label_files_is_an_error_not_a_silent_zero(tmp_path):
    folder = tmp_path / "ds"
    picture(folder / "images" / "a.jpg")
    (folder / "data.yaml").write_text("names: [cat]\n")
    result = run_import(empty_project(tmp_path, "dst"), folder)
    assert result["added"] == 0 and "No YOLO label files" in result["errors"][0]


def test_yolo_accepts_exif_rotated_images(tmp_path):
    folder = yolo_dataset(tmp_path / "ds", {"a": "0 0.5 0.5 0.2 0.2\n"})
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (200, 100)).save(folder / "images" / "a.jpg", exif=exif)
    result = run_import(empty_project(tmp_path, "dst"), folder)
    assert result["added"] == 1 and not result["errors"]


def voc_file(path, filename, size, objects):
    body = "".join(
        f"<object><name>{name}</name><difficult>0</difficult><bndbox><xmin>{a}</xmin><ymin>{b}</ymin>"
        f"<xmax>{c}</xmax><ymax>{d}</ymax></bndbox></object>" for name, a, b, c, d in objects)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"<annotation><filename>{filename}</filename>{size}{body}</annotation>")


SIZE = "<size><width>200</width><height>100</height><depth>3</depth></size>"


def test_one_bad_file_does_not_stop_a_yolo_or_voc_import(tmp_path):
    folder = yolo_dataset(tmp_path / "y", {name: "0 0.5 0.5 0.2 0.2\n" for name in "abcd"})
    (folder / "images" / "b.jpg").write_bytes(b"not an image")
    (folder / "labels" / "c.txt").write_bytes(b"0 0.5 0.5 0.2 0.2 # caf\xe9\n")
    result = run_import(empty_project(tmp_path, "dst"), folder)
    assert result["added"] == 2 and len(result["errors"]) == 2
    assert sorted(state(tmp_path / "dst")[0]) == ["a.jpg", "d.jpg"]

    voc = tmp_path / "v"
    for name in "abc":
        picture(voc / "JPEGImages" / f"{name}.jpg")
    sizes = {"a": SIZE, "b": "<size><width></width><height/></size>", "c": ""}
    for name, size in sizes.items():
        voc_file(voc / "Annotations" / f"{name}.xml", f"{name}.jpg", size, [("car", 10, 10, 60, 40)])
    result = run_import(empty_project(tmp_path, "dst2"), voc)
    assert result["added"] == 3 and not result["errors"], "a missing or empty <size> is read from the image"


def test_voc_content_edge_cases(tmp_path):
    voc = tmp_path / "VOC"
    for name in ("swap", "mixed", "neg"):
        picture(voc / "JPEGImages" / f"{name}.jpg")
    voc_file(voc / "Annotations" / "swap.xml", "swap.jpg", SIZE, [("car", 60, 10, 10, 40)])
    voc_file(voc / "Annotations" / "mixed.xml", "C:\\data\\mixed.jpg", SIZE,
             [("", 10, 10, 60, 40), (" car ", 11, 11, 61, 41)])
    voc_file(voc / "Annotations" / "neg.xml", "neg", SIZE, [])
    result = run_import(empty_project(tmp_path, "dst"), voc)
    images, labels = state(tmp_path / "dst")
    assert labels == ["car"]
    assert images["swap.jpg"] == ("new", []), "an unreadable box is not a background image"
    assert images["neg.jpg"][0] == "empty"
    assert [label for _, label, _ in images["mixed.jpg"][1]] == ["car"], "a nameless object costs one box, not the image"
    assert result["skipped_shapes"]["VOC objects without a usable label"] == 1


def test_voc_detection_variants(tmp_path):
    devkit = tmp_path / "VOCdevkit"
    picture(devkit / "VOC2012" / "JPEGImages" / "a.jpg")
    voc_file(devkit / "VOC2012" / "Annotations" / "a.XML", "a.jpg", SIZE, [("car", 10, 10, 60, 40)])
    assert detect_format(devkit) == "voc"
    assert run_import(empty_project(tmp_path, "dst"), devkit)["added"] == 1
    assert detect_format(devkit / "VOC2012" / "Annotations" / "a.XML") == "voc"

    labelme = tmp_path / "lm"
    picture(labelme / "a.png")
    (labelme / "a.json").write_text(
        json.dumps({"imagePath": "a.png", "imageWidth": 200, "imageHeight": 100, "shapes": []}))
    (labelme / "notes.xml").write_text("<notes>not VOC</notes>")
    assert detect_format(labelme) == "labelme", "a stray XML file does not make a folder Pascal VOC"

    upper = tmp_path / "L.JSON"
    upper.write_text('{"shapes": [], "imagePath": "x.png"}')
    assert detect_format(upper) == "labelme"
    with pytest.raises(ValueError):
        detect_format(tmp_path / "missing.json")


def labelme_file(path, shapes, **extra):
    data = {"version": "5.5.0", "flags": {}, "shapes": shapes, "imagePath": path.with_suffix(".jpg").name,
            "imageData": None, "imageHeight": 100, "imageWidth": 200, **extra}
    path.write_text(json.dumps({k: v for k, v in data.items() if v != "omit"}), encoding="utf-8")


def test_labelme_files_from_other_machines(tmp_path):
    folder = tmp_path / "set" / "ann"
    rect = [{"label": "cat", "shape_type": "rectangle", "points": [[20, 20], [80, 60]]}]
    for name in ("win", "nodims", "nulldims", "bom", "nopath"):
        picture(folder / f"{name}.jpg")
    labelme_file(folder / "win.json", rect, imagePath="..\\ann\\win.jpg")
    labelme_file(folder / "nodims.json", rect, imageHeight="omit", imageWidth="omit")
    labelme_file(folder / "nulldims.json", rect, imageHeight=None, imageWidth=None)
    labelme_file(folder / "bom.json", rect)
    (folder / "bom.json").write_text("\ufeff" + (folder / "bom.json").read_text(), encoding="utf-8")
    labelme_file(folder / "nopath.json", rect, imagePath="C:\\Users\\me\\elsewhere\\nopath.jpg")
    result = run_import(empty_project(tmp_path, "dst"), tmp_path / "set")
    assert result["added"] == 5 and not result["errors"]


def test_labelme_shapes_past_the_edge_are_clamped_like_every_other_format():
    skipped, adjusted = Counter(), Counter()
    data = {"imageWidth": 100, "imageHeight": 100, "shapes": [
        {"label": "a", "shape_type": "rectangle", "points": [[-40, 10], [50, 60]]},
        {"label": "b", "shape_type": "polygon", "points": [[10, 10], [90, 10], [90, 101.5]]},
        {"label": "c", "shape_type": "polygon", "points": [[10, 10], [60, 10], [60, 40], [10, 10]]},
        {"label": "d", "shape_type": "rectangle", "points": [[10, 10], [60, 10], [60, 40], [10, 40]]},
        {"label": "  ", "shape_type": "rectangle", "points": [[10, 10], [60, 40]]},
        {"label": "e", "shape_type": "rectangle", "points": [[300, 300], [400, 400]]},
        {"label": "f", "shape_type": "polygon", "points": [[1, 1], ["x", 2], [3, 3]]},
    ]}
    annotations, _ = parse_labelme(data, skipped, adjusted)
    shapes = {a.label: a for a in annotations}
    assert sorted(shapes) == ["a", "b", "c", "d"]
    assert shapes["a"].geometry == [0.0, 0.1, 0.5, 0.6]
    assert shapes["b"].geometry[2] == [0.9, 1.0]
    assert len(shapes["c"].geometry) == 3, "a closed ring repeats its first vertex"
    assert shapes["d"].kind == "box" and shapes["d"].geometry == [0.1, 0.1, 0.6, 0.4]
    assert adjusted == {"shapes clamped to the image edge": 2}
    assert skipped["rectangle shapes without a usable label"] == 1
    assert skipped["polygon shapes with unreadable points"] == 1
    assert skipped["box: box must have positive size inside the image"] == 1


def test_labelme_file_copied_for_an_augmented_image_keeps_both(tmp_path):
    source = seeded_project(tmp_path, "src", count=1)
    exported = Path(export_project(source, tmp_path / "out", "Labelme JSON", threading.Event(), lambda *a: None)["path"])
    original = next(f for f in exported.glob("*.json") if f.name not in ("classes.json", "manifest.json"))
    data = json.loads(original.read_text())
    picture(exported / "flipped.png")
    data["imagePath"] = "flipped.png"
    data["shapes"].append({**data["shapes"][0], "label": "newlabel"})  # and a shape duplicated by hand
    (exported / "flipped.json").write_text(json.dumps(data))
    result = run_import(empty_project(tmp_path, "dst"), exported)
    assert result["added"] == 2 and not result["errors"]
    project = Project(tmp_path / "dst", create=False)
    try:
        ids = [a.id for row in project.images() for a in project.load_annotations(row["id"])]
        assert len(ids) == len(set(ids)) == 5
    finally:
        project.close()


def test_failed_image_leaves_no_orphan_rows(tmp_path, monkeypatch):
    file = coco_dataset(tmp_path / "ds", 2)
    target = empty_project(tmp_path, "dst")
    real = Project.save_annotations
    calls = []

    def flaky(self, image_id, annotations, *args, **kwargs):
        calls.append(image_id)
        if len(calls) == 1:
            raise RuntimeError("disk full")
        return real(self, image_id, annotations, *args, **kwargs)

    monkeypatch.setattr(Project, "save_annotations", flaky)
    result = run_import(target, file)
    monkeypatch.undo()
    assert result["added"] == 1 and len(result["errors"]) == 1 and "disk full" in result["errors"][0]
    images, labels = state(target)
    assert list(images) == ["im001.jpg"] and labels == ["car"]
    project = Project(target, create=False)
    try:
        assert project.conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 1
    finally:
        project.close()


def test_unused_labels_come_back_from_classes_json(tmp_path):
    root = seeded_project(tmp_path, "src", count=1)
    project = Project(root, create=False)
    project.add_label("unused")
    project.close()
    for name in ("COCO JSON", "Pascal VOC", "Native JSONL", "Labelme JSON"):
        exported = export_project(root, tmp_path / "out", name, threading.Event(), lambda *a: None)
        target = empty_project(tmp_path, "dst-" + name.split()[0])
        run_import(target, Path(exported["path"]))
        assert "unused" in state(target)[1], name


def test_label_colours_come_back_from_labels_json(tmp_path):
    source = seeded_project(tmp_path, "src", count=1)
    exported = Path(export_project(source, tmp_path / "out", "Native JSONL", threading.Event(), lambda *a: None)["path"])
    # Written by newer exports beside classes.json; hand-written here so the reader is pinned down.
    (exported / "labels.json").write_text(json.dumps(
        [{"name": "cat", "color": "#112233"}, {"name": "spare", "color": "#abcdef"}, {"name": "odd", "color": "red"}]))
    target = empty_project(tmp_path, "dst")
    assert run_import(target, exported)["added"] == 1
    project = Project(target, create=False)
    try:
        colours = {r["name"]: r["color"] for r in project.labels()}
    finally:
        project.close()
    assert colours["cat"] == "#112233" and colours["spare"] == "#abcdef"
    assert set(colours) == {"cat", "dog", "spare", "odd"} and colours["odd"] != "red"


def test_wrong_format_or_source_is_refused(tmp_path):
    target = empty_project(tmp_path, "dst")
    file = coco_dataset(tmp_path / "ds", 1)
    with pytest.raises(ValueError, match="Unknown import format"):
        run_import(target, file, fmt="bogus")
    with pytest.raises(ValueError, match="Pascal VOC import needs"):
        run_import(target, file, fmt="voc")
    with pytest.raises(FileNotFoundError):
        run_import(target, tmp_path / "nope.json")
    other = tmp_path / "other.json"
    other.write_text('{"hello": 1}')
    with pytest.raises(ValueError, match="neither a LabelMe nor a COCO"):
        run_import(target, other)
    assert run_import(target, other, fmt="labelme")["skipped_shapes"] == {"JSON files that are not LabelMe": 1}
    assert run_import(target, other, fmt="coco")["errors"]


def test_native_jsonl_tolerates_blank_lines_and_names_the_wrong_file(tmp_path):
    source = seeded_project(tmp_path, "src", count=1)
    exported = Path(export_project(source, tmp_path / "out", "Native JSONL", threading.Event(), lambda *a: None)["path"])
    with (exported / "annotations.jsonl").open("a") as stream:
        stream.write("\n\n")
    result = run_import(empty_project(tmp_path, "dst"), exported / "annotations.jsonl")
    assert result["added"] == 1 and not result["errors"]
    wrong = run_import(empty_project(tmp_path, "dst2"), exported / "images.jsonl")
    assert wrong["added"] == 0 and "annotations.jsonl" in wrong["errors"][0]


def test_cancel_after_the_last_image_is_not_a_cancelled_import(tmp_path):
    file = coco_dataset(tmp_path / "ds", 3)
    cancel = threading.Event()
    done = import_annotations(empty_project(tmp_path, "dst"), file, cancel,
                              lambda count, message: cancel.set() if count == 3 else None)
    assert done["added"] == 3 and done["cancelled"] is False

    cancel = threading.Event()
    stopped = import_annotations(empty_project(tmp_path, "dst2"), file, cancel,
                                 lambda count, message: cancel.set() if count == 1 else None)
    assert stopped["added"] == 1 and stopped["cancelled"] is True
