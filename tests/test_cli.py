"""Headless CLI: new / analyze / export / --version (no Qt import)."""
import json

import pytest

from lannotex.cli import build_parser, main
from lannotex.storage import Project


def test_parser_exposes_expected_commands():
    parser = build_parser()
    commands = sorted(parser._subparsers._group_actions[0].choices)
    assert commands == ["analyze", "export", "gui", "host", "import", "invite", "new"]


def test_version_flag_exits_zero():
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0


def test_new_creates_project(tmp_path):
    folder = tmp_path / "proj"
    main(["new", str(folder)])
    assert (folder / "project.sqlite3").is_file()


def test_analyze_reports_totals(tmp_path, capsys):
    folder = tmp_path / "proj"
    main(["new", str(folder)])
    capsys.readouterr()  # discard the 'new' command output
    project = Project(folder, create=False)
    project.add_label("cat")
    project.add_image("images/a.png", 100, 100)
    project.close()
    main(["analyze", str(folder)])
    report = json.loads(capsys.readouterr().out)
    assert report["total"] == 1
    assert report["unlabeled"] == 1


def test_export_via_cli(tmp_path, capsys):
    root = tmp_path / "proj"; dest = tmp_path / "out"
    Project(root).close()
    main(["export", str(root), str(dest), "--format", "Labelme JSON"])
    assert "Exported 0 images" in capsys.readouterr().out


def test_export_rejects_split_for_formats_that_cannot_be_split(tmp_path, capsys):
    root = tmp_path / "proj"
    Project(root).close()
    with pytest.raises(SystemExit) as exc:
        main(["export", str(root), str(tmp_path / "out"), "--format", "COCO JSON", "--split"])
    assert exc.value.code == 2
    assert "--split only applies to the YOLO formats" in capsys.readouterr().err


def test_export_and_analyze_fail_cleanly_without_a_project(tmp_path, capsys):
    missing = tmp_path / "nothing-here"
    assert main(["export", str(missing), str(tmp_path / "out")]) == 1
    assert main(["analyze", str(missing)]) == 1
    captured = capsys.readouterr()
    assert captured.err.count("lannotex: error: No project.sqlite3 in this folder") == 2
    assert "Traceback" not in captured.err and not missing.exists()


def test_export_reports_what_it_left_out(tmp_path, capsys):
    root = tmp_path / "proj"
    project = Project(root)
    project.add_image(root / "never-annotated.png", 10, 10)
    project.add_image(root / "missing.png")
    project.close()
    (root / "never-annotated.png").write_bytes(b"not read by the exporter")
    assert main(["export", str(root), str(tmp_path / "out"), "--format", "YOLO boxes", "--link"]) == 0
    captured = capsys.readouterr()
    assert "Exported 0 images" in captured.out
    assert "1 skipped because of problems" in captured.err
    assert "1 left out because they were never annotated" in captured.err


def test_import_reports_failures_with_an_exit_code_and_no_traceback(tmp_path, capsys):
    root = tmp_path / "proj"
    Project(root).close()
    assert main(["import", str(root), str(tmp_path / "nope.json")]) == 1
    assert capsys.readouterr().err.startswith("lannotex import: No such file or folder")
    assert main(["import", str(tmp_path / "no-project"), str(root)]) == 1
    assert "lannotex import:" in capsys.readouterr().err

    source = tmp_path / "c.json"
    source.write_text('{"images": [], "annotations": [], "categories": []}')
    assert main(["import", str(root), str(source), "--format", "voc"]) == 1
    assert "Pascal VOC import needs" in capsys.readouterr().err
    assert main(["import", str(root), str(source)]) == 0
    assert "Imported 0 images as coco" in capsys.readouterr().out

    source.write_text('{"images": [{"id": 1, "file_name": "gone.jpg", "width": 1, "height": 1}], "annotations": []}')
    assert main(["import", str(root), str(source)]) == 1, "nothing imported and something wrong"
    captured = capsys.readouterr()
    assert "Imported 0 images" in captured.out and "gone.jpg" in captured.err
