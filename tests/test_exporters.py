"""Exporter primitives and headless project export."""
import json
from pathlib import Path
import threading
from xml.etree import ElementTree

from PIL import Image

from lannotex import __version__
from lannotex.domain import Annotation
from lannotex.exporters import (EXPORT_FORMATS, coco_record, export_project, labelme_data, parse_labelme,
                                yolo_line)
from lannotex.storage import Project


def test_labelme_round_trip_preserves_ids_and_geometry():
    anns = [Annotation("cat", "box", [.1, .2, .5, .6]),
            Annotation("dog", "polygon", [[0, 0], [1, 0], [1, 1]])]
    data = labelme_data("img.png", 100, 50, anns, negative=False)
    assert data["lannotex"]["version"] == __version__
    parsed, negative = parse_labelme(data)
    assert not negative
    assert [a.label for a in parsed] == ["cat", "dog"]
    assert parsed[0].geometry == [.1, .2, .5, .6]
    assert parsed[0].id == anns[0].id
    assert parsed[1].id == anns[1].id


def test_parse_labelme_accepts_legacy_labelreview_keys():
    data = {
        "imageWidth": 100, "imageHeight": 50,
        "shapes": [{"label": "cat", "shape_type": "rectangle",
                    "points": [[10, 10], [50, 40]], "labelreview_id": "legacy-1"}],
    }
    anns, negative = parse_labelme(data)
    assert not negative
    assert anns[0].id == "legacy-1"
    assert anns[0].geometry == [.1, .2, .5, .8]


def test_parse_labelme_converts_circles_and_rotations_and_skips_the_rest():
    from collections import Counter
    data = {"imageWidth": 200, "imageHeight": 100, "shapes": [
        {"label": "ball", "shape_type": "circle", "points": [[100, 50], [120, 50]]},
        {"label": "car", "shape_type": "rotation", "points": [[10, 10], [60, 20], [55, 45], [5, 35]]},
        {"label": "nose", "shape_type": "point", "points": [[30, 30]]},
        {"label": "lane", "shape_type": "linestrip", "points": [[0, 0], [50, 50], [90, 20]]},
        {"label": "bad", "shape_type": "polygon", "points": [[0, 0], [10, 0]]},
    ]}
    skipped = Counter()
    anns, negative = parse_labelme(data, skipped)
    assert [(a.label, a.kind) for a in anns] == [("ball", "polygon"), ("car", "polygon")]
    xs = [p[0]*200 for p in anns[0].geometry]; assert len(anns[0].geometry) == 32 and abs(max(xs)-120) < 1e-6
    assert skipped == Counter({"point shapes (not supported yet)": 1, "linestrip shapes (not supported yet)": 1,
                               "polygon: polygon needs 3–1000 vertices": 1})


def test_parse_labelme_reads_legacy_no_targets_flag():
    data = {"imageWidth": 100, "imageHeight": 50, "shapes": [],
            "labelreview": {"no_targets": True}}
    anns, negative = parse_labelme(data)
    assert negative is True and anns == []


def test_yolo_line_normalized_center():
    assert yolo_line(Annotation("cat", "box", [.1, .2, .5, .6]), 2) == \
        "2 0.300000 0.400000 0.400000 0.400000"


def test_coco_record_pixel_bbox_and_categories():
    image = {"id": 1, "file_name": "a.png", "width": 100, "height": 100}
    record = coco_record(image, [Annotation("cat", "box", [0, 0, .5, .5])], ["cat", "dog"])
    assert record["categories"] == [{"id": 1, "name": "cat"}, {"id": 2, "name": "dog"}]
    assert record["annotations"][0]["bbox"] == [0, 0, 50, 50]


def detection_project(tmp_path, count=12):
    from PIL import Image as PILImage
    root = tmp_path / "project"
    p = Project(root)
    p.add_label("cat")
    p.add_label("dog")
    ids = []
    for i in range(count):
        path = root / f"img{i}.png"
        PILImage.new("RGB", (200, 100)).save(path)
        ident = p.add_image(path, 200, 100)
        p.save_annotations(ident, [Annotation("dog", "box", [.1, .2, .5, .6]),
                                   Annotation("cat", "polygon", [[.1, .1], [.9, .1], [.9, .8]])])
        ids.append(ident)
    p.close()
    return root, ids


def test_coco_file_name_is_relative_and_images_are_exported(tmp_path):
    root, _ = detection_project(tmp_path, count=2)
    result = export_project(root, tmp_path / "out", "COCO JSON", threading.Event(), lambda *a: None)
    out = Path(result["path"])
    coco = json.loads((out / "coco.json").read_text())
    assert result["included"] == 2
    for entry in coco["images"]:
        assert not Path(entry["file_name"]).is_absolute()
        assert (out / "images" / entry["file_name"]).is_file(), "file_name must resolve inside the export"
    assert {c["name"] for c in coco["categories"]} == {"cat", "dog"}
    assert coco["annotations"] and all(a["image_id"] for a in coco["annotations"])


def test_yolo_split_is_deterministic_and_covers_every_set(tmp_path):
    root, _ = detection_project(tmp_path, count=12)
    first = export_project(root, tmp_path / "a", "YOLO boxes", threading.Event(), lambda *a: None, split=True, seed=7)
    second = export_project(root, tmp_path / "b", "YOLO boxes", threading.Event(), lambda *a: None, split=True, seed=7)
    assert first["split"] == second["split"]
    assert sum(first["split"].values()) == first["included"] == 12
    assert all(count > 0 for count in first["split"].values())

    out = Path(first["path"])
    data = (out / "data.yaml").read_text()
    for name in ("train", "val", "test"):
        assert f"{name}: images/{name}" in data
        images = sorted(p.stem for p in (out / "images" / name).iterdir())
        labels = sorted(p.stem for p in (out / "labels" / name).iterdir())
        assert images == labels and images

    from lannotex.exporters import split_for
    assert any(split_for(i, 7) != split_for(i, 99) for i in range(20)), "the seed must change the assignment"
    assert all(split_for(i, 7) == split_for(i, 7) for i in range(20))


def test_yolo_without_split_keeps_one_set(tmp_path):
    root, _ = detection_project(tmp_path, count=3)
    result = export_project(root, tmp_path / "out", "YOLO boxes", threading.Event(), lambda *a: None)
    out = Path(result["path"])
    assert "split" not in result
    assert (out / "images").is_dir() and not (out / "images" / "train").exists()
    assert "train: images\nval: images" in (out / "data.yaml").read_text()


def test_tiny_dataset_still_gets_a_val_set(tmp_path):
    root, _ = detection_project(tmp_path, count=3)
    result = export_project(root, tmp_path / "out", "YOLO boxes", threading.Event(), lambda *a: None, split=True, seed=1)
    out = Path(result["path"])
    assert result["split"]["train"] >= 1 and result["split"]["val"] >= 1
    for name in ("train", "val"):
        images = {p.stem for p in (out / "images" / name).iterdir()}
        labels = {p.stem for p in (out / "labels" / name).iterdir()}
        assert images == labels and images


def test_yolo_segments_export_writes_polygons(tmp_path):
    root, _ = detection_project(tmp_path, count=2)
    result = export_project(root, tmp_path / "out", "YOLO segments", threading.Event(), lambda *a: None)
    out = Path(result["path"])
    assert result["included"] == 2
    assert result["unsupported_annotations"] == 0
    lines = next((out / "labels").glob("*.txt")).read_text().splitlines()
    assert lines[0] == "1 0.100000 0.200000 0.500000 0.200000 0.500000 0.600000 0.100000 0.600000", \
        "a box is written as its four corners"
    fields = lines[1].split()
    assert fields[0] == "0" and len(fields) == 7  # class + three xy pairs
    assert all(0 <= float(v) <= 1 for v in fields[1:])


def test_pascal_voc_export(tmp_path):
    root, _ = detection_project(tmp_path, count=2)
    result = export_project(root, tmp_path / "out", "Pascal VOC", threading.Event(), lambda *a: None)
    out = Path(result["path"])
    assert result["included"] == 2
    xml_path = next((out / "Annotations").glob("*.xml"))
    tree = ElementTree.parse(xml_path).getroot()
    assert tree.find("size/width").text == "200" and tree.find("size/height").text == "100"
    names = sorted(o.find("name").text for o in tree.findall("object"))
    assert names == ["cat", "dog"], "a polygon is written as its bounding box"
    box = tree.find("object/bndbox")
    assert 1 <= int(box.find("xmin").text) <= int(box.find("xmax").text) <= 200
    assert (out / "JPEGImages" / tree.find("filename").text).is_file()
    listed = (out / "ImageSets" / "Main" / "default.txt").read_text().split()
    assert len(listed) == 2 and all((out / "Annotations" / f"{n}.xml").is_file() for n in listed)


def test_voc_xml_escapes_label_text():
    from lannotex.exporters import voc_xml
    xml = voc_xml("a.png", 10, 10, [Annotation("a & <b>", "box", [0, 0, 1, 1])])
    assert "a &amp; &lt;b&gt;" in xml
    assert ElementTree.fromstring(xml).find("object/name").text == "a & <b>"


def test_export_project_empty_creates_manifest(tmp_path):
    root = tmp_path / "project"; dest = tmp_path / "out"
    project = Project(root); project.add_label("cat"); project.close()
    result = export_project(str(root), str(dest), "Native JSONL", threading.Event(), lambda v, m: None)
    assert result["included"] == 0 and result["errors"] == []
    out = Path(result["path"])
    assert (out / "classes.json").exists()
    assert (out / "manifest.json").exists()
    assert (out / "images.jsonl").exists()


def test_yolo_export_is_ultralytics_ready(tmp_path):
    src = tmp_path / "imgs"; src.mkdir()
    Image.new("RGB", (200, 100)).save(src / "a.png")
    Image.new("RGB", (50, 50)).save(src / "b.jpg")
    Image.new("RGB", (50, 50)).save(src / "c.png")
    root = tmp_path / "project"; p = Project(root); p.add_label("cat"); p.add_label("dog")
    a = p.add_image(src / "a.png", 200, 100); b = p.add_image(src / "b.jpg", 50, 50); p.add_image(src / "c.png", 50, 50)
    p.save_annotations(a, [Annotation("dog", "box", [.1, .2, .5, .6]), Annotation("cat", "polygon", [[0, 0], [1, 0], [1, 1]])])
    p.save_annotations(b, [], negative=True)
    p.close()

    result = export_project(root, tmp_path / "out", "YOLO boxes", threading.Event(), lambda *args: None)
    out = Path(result["path"])
    assert result["included"] == 2 and result["unlabeled"] == 1 and result["unsupported_annotations"] == 0
    images = sorted(f.name for f in (out / "images").iterdir())
    labels = sorted(f.name for f in (out / "labels").iterdir())
    assert [Path(n).stem for n in images] == [Path(n).stem for n in labels] and len(images) == 2
    assert (out / "labels" / labels[0]).read_text() == \
        "1 0.300000 0.400000 0.400000 0.400000\n0 0.500000 0.500000 1.000000 1.000000\n", \
        "a polygon is written as its bounding box"
    assert (out / "labels" / labels[1]).read_text() == ""
    data = (out / "data.yaml").read_text()
    assert "train: images" in data and '0: "cat"' in data and '1: "dog"' in data
    assert json.loads(data.split("path: ")[1].splitlines()[0]) == str(out.resolve())


def run_export(root, dest, format_name, **options):
    return export_project(root, dest, format_name, threading.Event(), lambda *a: None, **options)


def mixed_project(tmp_path):
    """One image of each state: boxed, polygon-only, class-only, negative, never annotated."""
    root = tmp_path / "project"
    p = Project(root)
    for label in ("cat", "dog"): p.add_label(label)
    ids = {}
    for name in ("box", "poly", "cls", "neg", "new"):
        path = root / f"{name}.png"
        Image.new("RGB", (200, 100)).save(path)
        ids[name] = p.add_image(path, 200, 100)
    p.save_annotations(ids["box"], [Annotation("dog", "box", [.1, .2, .5, .6])])
    p.save_annotations(ids["poly"], [Annotation("cat", "polygon", [[.1, .1], [.9, .1], [.9, .8]])])
    p.save_annotations(ids["cls"], [Annotation("cat", "classification")])
    p.save_annotations(ids["neg"], [], negative=True)
    p.close()
    return root, ids


def test_split_pairs_images_and_labels_for_names_with_glob_characters(tmp_path):
    root = tmp_path / "project"
    p = Project(root); p.add_label("cat")
    for i in range(3):
        path = root / f"scan[{i}].png"
        Image.new("RGB", (20, 10)).save(path)
        p.save_annotations(p.add_image(path, 20, 10), [Annotation("cat", "box", [.1, .1, .9, .9])])
    p.close()
    for seed in range(6):
        result = run_export(root, tmp_path / f"out{seed}", "YOLO boxes", split=True, seed=seed)
        out = Path(result["path"])
        for name in ("train", "val", "test"):
            images = sorted(f.stem for f in (out / "images" / name).iterdir())
            labels = sorted(f.stem for f in (out / "labels" / name).iterdir())
            assert images == labels, f"seed {seed}: {name} images and labels must travel together"
            assert len(images) == result["split"][name]


def test_assign_splits_never_leaves_train_or_val_empty():
    from lannotex.exporters import assign_splits
    for seed in range(60):
        for count in range(1, 8):
            ids = list(range(1, count + 1))
            assignment, moved = assign_splits(ids, seed)
            assert sorted(assignment) == ids, "every image lands in exactly one set"
            sets = set(assignment.values())
            if count == 1: assert sets == {"train"}
            if count >= 2: assert {"train", "val"} <= sets, (seed, count, assignment)
            if count >= 3: assert sets == {"train", "val", "test"}, (seed, count, assignment)
            assert assign_splits(ids, seed) == (assignment, moved), "the assignment is reproducible"


def test_split_records_seed_and_rebalanced_images_in_the_manifest(tmp_path):
    root, _ = detection_project(tmp_path, count=2)
    result = run_export(root, tmp_path / "out", "YOLO boxes", split=True, seed=3)
    summary = json.loads((Path(result["path"]) / "manifest.json").read_text())["summary"]
    assert summary["seed"] == 3
    assert summary["split"]["train"] == 1 and summary["split"]["val"] == 1
    assert isinstance(summary["rebalanced"], list)

    single, _ = detection_project(tmp_path / "one", count=1)
    result = run_export(single, tmp_path / "out1", "YOLO boxes", split=True)
    assert result["split"] == {"train": 1, "val": 0, "test": 0}
    assert any("Only one image" in line for line in result["warnings"])


def test_exported_images_are_copies_unless_linking_is_requested(tmp_path):
    import os
    root, _ = detection_project(tmp_path, count=1)
    original = root / "img0.png"
    before = original.read_bytes()
    for format_name, folder in (("YOLO boxes", "images"), ("COCO JSON", "images"), ("Pascal VOC", "JPEGImages")):
        result = run_export(root, tmp_path / "copy", format_name)
        exported = next((Path(result["path"]) / folder).iterdir())
        assert not os.path.samefile(exported, original)
        exported.write_bytes(b"overwritten by a training tool")
        assert original.read_bytes() == before, "rewriting an exported image must not touch the original"
        manifest = json.loads((Path(result["path"]) / "manifest.json").read_text())
        assert manifest["image_policy"] == "Copied into the export"

    linked = run_export(root, tmp_path / "link", "YOLO boxes", link=True)
    assert os.path.samefile(next((Path(linked["path"]) / "images").iterdir()), original)


def test_detection_formats_leave_out_images_they_cannot_describe(tmp_path):
    root, ids = mixed_project(tmp_path)
    for format_name, folder in (("YOLO boxes", "images"), ("YOLO segments", "images"),
                                ("COCO JSON", "images"), ("Pascal VOC", "JPEGImages")):
        result = run_export(root, tmp_path / format_name, format_name)
        stems = sorted(f.stem.split("_", 1)[1] for f in (Path(result["path"]) / folder).iterdir())
        assert stems == ["box", "neg", "poly"], format_name
        assert (result["included"], result["unlabeled"], result["excluded"]) == (3, 1, 1), format_name
        assert result["unlabeled_included"] == 0

    for format_name in ("YOLO boxes", "YOLO segments"):
        out = Path(run_export(root, tmp_path / "again" / format_name, format_name)["path"])
        texts = {f.stem.split("_", 1)[1]: f.read_text() for f in (out / "labels").iterdir()}
        assert texts["neg"] == "" and texts["box"] and texts["poly"], "only a real negative is a background image"

    for format_name in ("Labelme JSON", "Classification CSV", "Native JSONL"):
        result = run_export(root, tmp_path / format_name, format_name)
        assert (result["included"], result["unlabeled"], result["unlabeled_included"]) == (5, 0, 1), format_name


def test_voc_bounds_never_invert_on_sub_pixel_boxes():
    from lannotex.exporters import voc_bounds, voc_xml
    assert voc_bounds(Annotation("a", "box", [.1, .2, .5, .6]), 200, 100) == (21, 21, 100, 60)
    assert voc_bounds(Annotation("a", "box", [0, 0, 1, 1]), 200, 100) == (1, 1, 200, 100)
    for geometry, size in (([.5, .5, .5004, .9], 1000), ([0, 0, .004, .5], 100), ([.9996, .9996, 1, 1], 1000)):
        xmin, ymin, xmax, ymax = voc_bounds(Annotation("a", "box", geometry), size, size)
        assert 1 <= xmin <= xmax <= size and 1 <= ymin <= ymax <= size, geometry
    box = ElementTree.fromstring(voc_xml("a.png", 1000, 1000, [Annotation("a", "box", [.5, .5, .5004, .9])]))
    assert int(box.find("object/bndbox/xmin").text) <= int(box.find("object/bndbox/xmax").text)


def test_voc_xml_stays_well_formed_with_control_characters_and_reports_depth(tmp_path):
    from lannotex.exporters import voc_xml
    xml = voc_xml("a.png", 10, 10, [Annotation("ctl\x01\x0b", "box", [0, 0, 1, 1]),
                                    Annotation('q"uo\'te', "box", [0, 0, 1, 1])], depth=1)
    tree = ElementTree.fromstring(xml)
    assert [o.find("name").text for o in tree.findall("object")] == ["ctl", 'q"uo\'te']
    assert tree.find("size/depth").text == "1"

    root = tmp_path / "project"; p = Project(root); p.add_label("cat")
    Image.new("L", (20, 10)).save(root / "gray.png")
    p.save_annotations(p.add_image(root / "gray.png", 20, 10), [Annotation("cat", "box", [.1, .1, .9, .9])])
    p.close()
    out = Path(run_export(root, tmp_path / "out", "Pascal VOC")["path"])
    assert ElementTree.parse(next((out / "Annotations").iterdir())).getroot().find("size/depth").text == "1"


def test_data_yaml_keeps_non_ascii_names_readable():
    from lannotex.exporters import yolo_data_yaml
    text = yolo_data_yaml(Path("/data/猫 😀"), ["😀 emoji", "café", 'say "hi"'], False)
    assert '0: "😀 emoji"' in text and '1: "café"' in text and r'2: "say \"hi\""' in text
    assert "\\ud83d" not in text and "猫 😀" in text
    assert yolo_data_yaml(Path("/data"), [], True).endswith("names: {}\n")


def test_long_file_names_export_instead_of_aborting(tmp_path):
    root = tmp_path / "project"; p = Project(root); p.add_label("cat")
    long_name = "é" * 120 + ".png"  # 240 bytes of stem: legal on disk, too long once prefixed
    Image.new("RGB", (20, 10)).save(root / long_name)
    p.save_annotations(p.add_image(root / long_name, 20, 10), [Annotation("cat", "box", [.1, .1, .9, .9])])
    p.close()
    for format_name in EXPORT_FORMATS:
        result = run_export(root, tmp_path / format_name, format_name)
        assert result["included"] == 1 and result["errors"] == [], format_name
        for path in Path(result["path"]).rglob("*"):
            assert len(path.name.encode()) <= 200


def test_one_unwritable_image_does_not_cost_the_rest(tmp_path, monkeypatch):
    from lannotex import exporters
    root, _ = detection_project(tmp_path, count=3)
    real = exporters.place_image

    def flaky(source, target, link=False):
        if "img1" in Path(target).name: raise OSError(28, "No space left on device")
        real(source, target, link)

    monkeypatch.setattr(exporters, "place_image", flaky)
    result = run_export(root, tmp_path / "out", "YOLO boxes")
    out = Path(result["path"])
    assert result["included"] == 2 and result["skipped"] == 1
    assert any("img1.png" in line and "No space left" in line for line in result["errors"])
    assert sorted(f.stem for f in (out / "images").iterdir()) == sorted(f.stem for f in (out / "labels").iterdir())
    assert len(list((out / "images").iterdir())) == 2


def test_a_failed_export_leaves_no_partial_folder(tmp_path, monkeypatch):
    import pytest
    from lannotex import exporters
    root, _ = detection_project(tmp_path, count=2)

    def broken(*args, **kwargs): raise RuntimeError("boom")

    monkeypatch.setattr(exporters, "place_image", broken)
    with pytest.raises(RuntimeError):
        run_export(root, tmp_path / "out", "COCO JSON")
    assert list((tmp_path / "out").iterdir()) == []


def test_analyze_lists_every_image_an_export_would_skip(tmp_path):
    from lannotex.exporters import analyze
    root = tmp_path / "project"; p = Project(root); p.add_label("cat")
    for name in ("ok", "nodims", "draft"): Image.new("RGB", (20, 10)).save(root / f"{name}.png")
    def box(): return [Annotation("cat", "box", [.1, .1, .9, .9])]
    p.save_annotations(p.add_image(root / "ok.png", 20, 10), box())
    p.save_annotations(p.add_image(root / "nodims.png"), box())
    ident = p.add_image(root / "draft.png", 20, 10)
    p.save_annotations(ident, box()); p.save_draft(ident, box())
    p.close()

    report = analyze(root, threading.Event(), lambda *a: None)
    exported = run_export(root, tmp_path / "out", "Labelme JSON")
    assert sorted(report["problems"]) == sorted(exported["errors"])
    assert len(report["problems"]) == exported["skipped"] == 2
    assert report["cancelled"] is False and report["problems_truncated"] == 0

    cancelled = threading.Event(); cancelled.set()
    assert analyze(root, cancelled, lambda *a: None)["cancelled"] is True


def test_analyze_counts_the_problems_it_does_not_list(tmp_path):
    from lannotex.exporters import analyze
    root = tmp_path / "project"; p = Project(root)
    p.add_batch([(f"missing{i}.png", 10, 10) for i in range(205)])
    p.close()
    report = analyze(root, threading.Event(), lambda *a: None)
    assert len(report["problems"]) == 200 and report["problems_truncated"] == 5


def test_native_export_is_a_backup_even_when_images_are_missing(tmp_path):
    root = tmp_path / "project"; p = Project(root); p.add_label("cat", "#123456")
    def box(): return [Annotation("cat", "box", [.1, .1, .9, .9])]
    p.save_annotations(p.add_image(root / "gone.png", 20, 10), box())
    Image.new("RGB", (20, 10)).save(root / "draft.png")
    ident = p.add_image(root / "draft.png", 20, 10)
    p.save_annotations(ident, box()); p.save_draft(ident, [])
    p.close()

    result = run_export(root, tmp_path / "out", "Native JSONL")
    out = Path(result["path"])
    records = [json.loads(line) for line in (out / "annotations.jsonl").read_text().splitlines()]
    assert result["included"] == 2 and result["skipped"] == 0
    assert all(len(r["annotations"]) == 1 for r in records), "the committed annotations are what a backup holds"
    assert len(result["warnings"]) == 2
    assert json.loads((out / "labels.json").read_text()) == [{"name": "cat", "color": "#123456"}]
    assert json.loads((out / "classes.json").read_text()) == ["cat"]

    assert run_export(root, tmp_path / "labelme", "Labelme JSON")["skipped"] == 2, "other formats still skip them"


def test_csv_header_stays_unique_when_a_class_is_named_like_a_column(tmp_path):
    import csv
    root = tmp_path / "project"; p = Project(root)
    for label in ("cat", "status"): p.add_label(label)
    Image.new("RGB", (20, 10)).save(root / "a.png")
    p.save_annotations(p.add_image(root / "a.png", 20, 10), [Annotation("status", "classification")])
    p.close()
    out = Path(run_export(root, tmp_path / "out", "Classification CSV")["path"])
    with (out / "classification.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert list(rows[0]) == ["image_id", "image_path", "status", "cat", "class:status"]
    assert rows[0]["status"] == "done" and rows[0]["class:status"] == "1" and rows[0]["cat"] == "0"
