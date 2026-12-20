"""Headless CLI: new / analyze / validate / export / --version (no Qt import)."""
import json
import sqlite3
from contextlib import closing

import pytest
from PIL import Image

from lannotex.cli import build_parser, main
from lannotex.domain import Annotation
from lannotex.storage import Project


def test_parser_exposes_expected_commands():
    parser = build_parser()
    commands = sorted(parser._subparsers._group_actions[0].choices)
    assert commands == ["analyze", "export", "gui", "host", "import", "invite", "new", "validate"]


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


def test_validate_strict_passes_clean_project_with_intentional_negative(tmp_path, capsys):
    project = Project(tmp_path)
    try:
        image = tmp_path / "negative.png"
        Image.new("RGB", (5, 5)).save(image)
        ident = project.add_image(image, 5, 5)
        project.save_annotations(ident, [], negative=True)
    finally:
        project.close()

    assert main(["analyze", str(tmp_path)]) == 0
    original = json.loads(capsys.readouterr().out)
    assert main(["validate", str(tmp_path), "--strict"]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report.pop("validation") == {"errors": 0, "first_error": None, "warnings": {}}
    assert report == original
    assert report["negative"] == 1 and "Validation passed" in captured.err


def test_validate_strict_promotes_unannotated_geometry_and_draft_warnings(tmp_path, capsys):
    project = Project(tmp_path)
    try:
        project.add_label("cat")
        for name in ("unannotated", "shapes", "recovery"):
            path = tmp_path / f"{name}.png"
            Image.new("RGB", (5, 5)).save(path)
            ident = project.add_image(path, 5, 5)
            if name == "shapes":
                shapes = [
                    Annotation("cat", "box", [0.1, 0.1, 0.1, 0.4]),
                    Annotation("cat", "polygon", [[0.1, 0.1], [0.2, 0.2], [0.3, 0.3]]),
                    Annotation("cat", "polygon", [[0.1, 0.1], [0.9, 0.8], [0.1, 0.9], [0.6, 0.1]]),
                ]
                # Simulate older stored geometry the normal save API now rejects.
                with project.conn:
                    project.conn.executemany(
                        "INSERT INTO annotations(id,image_id,data,label,kind) VALUES(?,?,?,?,?)",
                        [(a.id, ident, json.dumps(a.to_dict()), a.label, a.kind) for a in shapes],
                    )
                    project.conn.execute("UPDATE images SET status='done' WHERE id=?", (ident,))
            if name == "recovery":
                project.save_annotations(ident, [], negative=True)
                project.save_draft(ident, [], negative=True)
    finally:
        project.close()

    # A legacy database may contain a draft without a corresponding image.
    with closing(sqlite3.connect(tmp_path / "project.sqlite3")) as db, db:
        db.execute("INSERT INTO drafts(image_id,data) VALUES(9999,'[]')")

    assert main(["validate", str(tmp_path)]) == 0
    normal = capsys.readouterr()
    assert main(["validate", str(tmp_path), "--strict"]) == 1
    strict = capsys.readouterr()
    expected = {
        "Unannotated images": 1,
        "Box must have positive size inside the image": 1,
        "Polygon has duplicate vertices or zero area": 1,
        "Polygon edges intersect": 1,
        "Uncommitted recovery draft": 1,
        "Orphaned recovery drafts": 1,
    }
    assert json.loads(normal.out) == json.loads(strict.out)
    assert json.loads(strict.out)["validation"]["warnings"] == expected
    assert "Validation failed" in strict.err
    for warning in expected:
        assert warning in strict.err


def test_validate_fails_on_missing_image_even_without_strict(tmp_path, capsys):
    project = Project(tmp_path)
    try:
        project.add_image(tmp_path / "absent.png", 5, 5)
    finally:
        project.close()

    assert main(["validate", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    details = json.loads(captured.out)["validation"]
    assert details["errors"] == 1
    assert "Missing source image" in details["first_error"]
    assert "Missing source image" in captured.err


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


def test_invite_prints_a_token_or_one_clear_error(tmp_path, capsys):
    root = tmp_path / "proj"
    Project(root).close()
    assert main(["invite", str(root), "Alice"]) == 0
    assert len(capsys.readouterr().out.strip()) > 30
    for arguments in (["invite", str(root), "alice"], ["invite", str(root), "  "], ["invite", str(tmp_path / "none"), "Bob"]):
        assert main(arguments) == 1
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err.startswith("lannotex: error: ") and captured.err.count("\n") == 1


def test_host_refuses_bad_arguments_before_binding(tmp_path, capsys):
    import socket

    root = tmp_path / "proj"
    Project(root).close()
    for arguments in (["--key", "k.pem"], ["--cert", "c.pem"], ["--port", "99999"]):
        with pytest.raises(SystemExit) as exc:
            main(["host", str(root), *arguments])
        assert exc.value.code == 2
    capsys.readouterr()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        assert main(["host", str(root), "--port", str(taken.getsockname()[1])]) == 1
    assert capsys.readouterr().err.startswith("lannotex: error: ")
    assert main(["host", str(tmp_path / "none")]) == 1
    assert main(["host", str(root), "--cert", str(tmp_path / "no.pem"), "--key", str(tmp_path / "no.key")]) == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err and "listening" not in captured.out


def test_host_banner_names_the_scheme_and_warns_about_plain_http_on_the_network(tmp_path, capsys, monkeypatch):
    from lannotex import team

    class Quiet:
        server_address = ("", 4321)
        def __init__(self, *arguments): pass
        def serve_forever(self): raise KeyboardInterrupt
        def server_close(self): pass

    monkeypatch.setattr(team, "TeamServer", Quiet)
    assert main(["host", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert "http://127.0.0.1:4321" in captured.out and captured.err == ""
    assert main(["host", str(tmp_path), "--bind", "0.0.0.0"]) == 0
    assert "plain HTTP" in capsys.readouterr().err
    assert main(["host", str(tmp_path), "--bind", "0.0.0.0", "--cert", "c.pem", "--key", "k.pem"]) == 0
    captured = capsys.readouterr()
    assert "https://0.0.0.0:4321" in captured.out and captured.err == ""


def test_new_refuses_an_existing_project_and_a_bad_folder(tmp_path, capsys):
    root = tmp_path / "proj"
    assert main(["new", str(root)]) == 0
    capsys.readouterr()
    assert main(["new", str(root)]) == 1
    assert "A project already exists" in capsys.readouterr().err
    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    assert main(["new", str(blocker)]) == 1
    captured = capsys.readouterr()
    assert "lannotex: error:" in captured.err and "Traceback" not in captured.err
