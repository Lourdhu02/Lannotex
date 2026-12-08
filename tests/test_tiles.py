"""Tile pyramids: levels, building, reuse and bounded caches."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import threading

import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from lannotex.tiles import TILE, Pyramid, TileCache, levels_for, prune, pyramid_key


@pytest.fixture(scope="module")
def qt():
    return QApplication.instance() or QApplication([])


def source_image(tmp_path, width, height, name="big.png"):
    path = tmp_path / name
    Image.new("RGB", (width, height), "#4080c0").save(path)
    return path


def test_levels_cover_down_to_a_single_tile():
    assert levels_for(TILE, TILE) == 1
    assert levels_for(TILE * 2, TILE) == 2
    assert levels_for(2200, 1100) == 4
    assert levels_for(30000, 30000) == 7


def test_build_writes_every_level_and_is_resumable(tmp_path, qt):
    path = source_image(tmp_path, 2200, 1100)
    pyramid = Pyramid(path, 2200, 1100, tmp_path / "cache")
    assert pyramid.levels == 4
    assert pyramid.level_size(0) == (2200, 1100)
    assert pyramid.level_size(1) == (1100, 550)
    assert pyramid.grid(0) == (5, 3)
    assert not pyramid.complete()

    built = pyramid.build(threading.Event(), lambda value, message: None)
    assert pyramid.complete() and built["tiles"] > 0
    assert pyramid.tile_path(0, 0, 0).is_file()
    assert pyramid.tile_path(0, 4, 2).is_file()

    again = Pyramid(path, 2200, 1100, tmp_path / "cache")
    assert again.complete()
    assert again.build(threading.Event(), lambda value, message: None)["skipped"]


def test_build_can_be_cancelled_and_resumed(tmp_path, qt):
    path = source_image(tmp_path, 1600, 1600)
    pyramid = Pyramid(path, 1600, 1600, tmp_path / "cache")
    cancel = threading.Event()
    cancel.set()
    pyramid.build(cancel, lambda value, message: None)
    assert not pyramid.complete()
    pyramid.build(threading.Event(), lambda value, message: None)
    assert pyramid.complete()


def test_edge_tiles_are_cropped_not_padded(tmp_path, qt):
    path = source_image(tmp_path, 700, 600)
    pyramid = Pyramid(path, 700, 600, tmp_path / "cache")
    pyramid.build(threading.Event(), lambda value, message: None)
    with Image.open(pyramid.tile_path(0, 1, 1)) as corner:
        assert corner.size == (700 - TILE, 600 - TILE)


def test_level_for_scale_picks_matching_resolution(tmp_path, qt):
    path = source_image(tmp_path, 4096, 4096)
    pyramid = Pyramid(path, 4096, 4096, tmp_path / "cache")
    assert pyramid.level_for_scale(1.0) == 0
    assert pyramid.level_for_scale(0.5) == 1
    assert pyramid.level_for_scale(0.25) == 2
    assert pyramid.level_for_scale(0.001) == pyramid.levels - 1


def test_compose_rebuilds_a_whole_level(tmp_path, qt):
    path = source_image(tmp_path, 1700, 900)
    pyramid = Pyramid(path, 1700, 900, tmp_path / "cache")
    pyramid.build(threading.Event(), lambda value, message: None)
    level = pyramid.preview_level(max_edge=1024)
    assert max(pyramid.level_size(level)) <= 1024
    image = pyramid.compose(level)
    assert (image.width(), image.height()) == pyramid.level_size(level)
    assert image.pixelColor(5, 5).blue() > 150


def test_cache_key_follows_the_file(tmp_path):
    path = source_image(tmp_path, 600, 600)
    first = pyramid_key(path)
    assert first == pyramid_key(path)
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    assert pyramid_key(path) != first


def test_tile_cache_respects_its_budget(tmp_path, qt):
    path = source_image(tmp_path, 2000, 2000)
    pyramid = Pyramid(path, 2000, 2000, tmp_path / "cache")
    pyramid.build(threading.Event(), lambda value, message: None)
    cache = TileCache(budget=TILE * TILE * 4 * 2)
    for col in range(4):
        assert cache.get(pyramid, 0, col, 0) is not None
    assert len(cache._entries) <= 2
    assert cache.get(pyramid, 0, 99, 99) is None


def test_sixteen_bit_and_tiff_sources_are_viewable(tmp_path, qt):
    from lannotex.workers import FORMATS, decode, to_rgb

    assert {".tif", ".tiff", ".bmp"} <= FORMATS

    deep = Image.new("I;16", (800, 600))
    deep.putdata([900 + (i % 400) for i in range(800 * 600)])
    shown = to_rgb(deep)
    assert shown.mode == "RGB"
    assert shown.getextrema()[0] == (0, 255), "a narrow 16-bit range must be stretched, not clipped"

    path = tmp_path / "deep.tif"
    deep.save(path)
    preview = decode(path)
    assert preview.width() == 800 and not preview.isNull()

    pyramid = Pyramid(path, 800, 600, tmp_path / "cache")
    pyramid.build(threading.Event(), lambda value, message: None)
    assert pyramid.complete()
    assert pyramid.compose(pyramid.preview_level()) is not None


def test_prune_drops_whole_pyramids(tmp_path, qt):
    root = tmp_path / "cache"
    for i in range(3):
        path = source_image(tmp_path, 1200, 1200, f"img{i}.png")
        Pyramid(path, 1200, 1200, root).build(threading.Event(), lambda value, message: None)
    before = sum(f.stat().st_size for f in root.rglob("*.jpg"))
    assert before > 0
    assert prune(root, budget=0) == 0
    assert not list(root.rglob("*.jpg"))


def build(pyramid):
    return pyramid.build(threading.Event(), lambda value, message: None)


@pytest.mark.parametrize("size", [(2049, 2047), (1025, 3), (513, 1), (3, 3000), (1601, 999)])
def test_level_sizes_match_the_tiles_on_disk(tmp_path, qt, size):
    path = source_image(tmp_path, *size)
    pyramid = Pyramid(path, *size, tmp_path / "cache")
    build(pyramid)
    assert pyramid.complete()
    assert max(pyramid.level_size(pyramid.levels - 1)) <= TILE
    for level in range(pyramid.levels):
        width, height = pyramid.level_size(level)
        cols, rows = pyramid.grid(level)
        with Image.open(pyramid.tile_path(level, cols - 1, rows - 1)) as last:
            assert ((cols - 1) * TILE + last.width, (rows - 1) * TILE + last.height) == (width, height)
        composed = pyramid.compose(level)
        assert (composed.width(), composed.height()) == (width, height)


def test_unreadable_tile_invalidates_its_level_and_is_rebuilt(tmp_path, qt):
    path = source_image(tmp_path, 1700, 900)
    root = tmp_path / "cache"
    pyramid = Pyramid(path, 1700, 900, root)
    build(pyramid)
    level = pyramid.preview_level(max_edge=1024)
    pyramid.tile_path(level, 0, 0).write_bytes(b"")

    assert pyramid.compose(level) is None
    assert not pyramid.complete() and not pyramid.has_level(level)
    assert not pyramid.tile_path(level, 0, 0).exists()
    reopened = Pyramid(path, 1700, 900, root)
    assert not reopened.complete(), "the manifest must stop claiming the damaged level"
    build(reopened)
    assert reopened.complete() and reopened.compose(level) is not None

    reopened.tile_path(0, 1, 0).unlink()
    cache = TileCache()
    assert cache.get(reopened, 0, 1, 0) is None
    assert not reopened.has_level(0) and not Pyramid(path, 1700, 900, root).complete()
    assert cache.get(reopened, 0, 0, 0) is not None, "other tiles stay usable meanwhile"


@pytest.mark.parametrize("text", ["[]", "null", '"x"', '{"levels":5}', "{", ""])
def test_malformed_manifest_means_nothing_is_built(tmp_path, qt, text):
    path = source_image(tmp_path, 1200, 800)
    pyramid = Pyramid(path, 1200, 800, tmp_path / "cache")
    pyramid.folder.mkdir(parents=True)
    pyramid.manifest.write_text(text, encoding="utf-8")
    again = Pyramid(path, 1200, 800, tmp_path / "cache")
    assert not again.complete() and again._done == set()


def test_manifest_levels_are_checked_exactly(tmp_path, qt):
    path = source_image(tmp_path, 1200, 800)
    pyramid = Pyramid(path, 1200, 800, tmp_path / "cache")
    assert pyramid.levels == 3
    pyramid.folder.mkdir(parents=True)
    pyramid.manifest.write_text('{"width":1200,"height":800,"levels":[0,1,7,null,"2",true]}', encoding="utf-8")
    again = Pyramid(path, 1200, 800, tmp_path / "cache")
    assert again._done == {0, 1} and not again.complete()


def test_build_refuses_a_size_that_does_not_match_the_file(tmp_path, qt):
    path = source_image(tmp_path, 400, 300)
    stale = Pyramid(path, 1600, 1200, tmp_path / "cache")
    with pytest.raises(ValueError, match="400 × 300"):
        build(stale)
    assert not stale.complete() and not list(stale.folder.rglob("*.jpg"))


def test_cancel_before_decoding_writes_nothing(tmp_path, qt):
    path = source_image(tmp_path, 1600, 1600)
    pyramid = Pyramid(path, 1600, 1600, tmp_path / "cache")
    cancel = threading.Event()
    cancel.set()
    assert pyramid.build(cancel, lambda value, message: None)["cancelled"]
    assert not list(pyramid.folder.rglob("*.jpg"))


def test_prune_keeps_the_pyramid_viewed_last(tmp_path, qt):
    root = tmp_path / "cache"
    pyramids = []
    for i in range(3):
        path = source_image(tmp_path, 1200, 1200, f"img{i}.png")
        pyramid = Pyramid(path, 1200, 1200, root)
        build(pyramid)
        os.utime(pyramid.folder, (1000 + i, 1000 + i))
        pyramids.append(pyramid)
    assert TileCache().get(pyramids[0], 0, 0, 0) is not None  # the oldest build, viewed just now
    size = sum(f.stat().st_size for f in pyramids[0].folder.rglob("*.jpg"))
    prune(root, budget=size)
    assert pyramids[0].folder.is_dir() and not pyramids[1].folder.exists() and not pyramids[2].folder.exists()
    (root / "stray.txt").write_text("not a pyramid")
    assert prune(root, budget=0) == 0


def test_prune_leaves_a_pyramid_opened_while_it_was_measuring(tmp_path, qt, monkeypatch):
    root = tmp_path / "cache"
    used = Pyramid(source_image(tmp_path, 1200, 1200, "used.png"), 1200, 1200, root)
    idle = Pyramid(source_image(tmp_path, 1200, 1200, "idle.png"), 1200, 1200, root)
    for age, pyramid in enumerate((used, idle)):
        build(pyramid)
        os.utime(pyramid.folder, (1000 + age, 1000 + age))
    real = sorted

    def open_meanwhile(folders):
        # The window opens the oldest pyramid after prune() has measured it, before it deletes.
        assert used.compose(used.preview_level()) is not None
        return real(folders)

    monkeypatch.setattr("builtins.sorted", open_meanwhile)
    prune(root, budget=0)
    monkeypatch.undo()
    assert used.folder.is_dir() and not idle.folder.exists()
    assert Pyramid(used.path, 1200, 1200, root).compose(0) is not None
