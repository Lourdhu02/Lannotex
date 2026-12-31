"""Smart polygon: the model pipeline, mask-to-polygon conversion, and the tool in the real window.

The stand-in models in tests/fixtures/sam have the real Segment Anything inputs and outputs; the
decoder answers a click with a disk centred on it (see make_fake_models.py).
"""
import os
import tempfile
import time
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('LANNOTEX_CACHE_DIR', tempfile.mkdtemp(prefix='lannotex-cache-'))

import pytest

np = pytest.importorskip('numpy')
pytest.importorskip('onnxruntime')

from lannotex import assist  # noqa: E402
from lannotex.domain import Annotation, polygon_area, validate  # noqa: E402

MODELS = Path(__file__).parent / 'fixtures' / 'sam'


def valid(polygon):
    return polygon is not None and not validate(Annotation('o', 'polygon', polygon), {'o'})


def extent(polygon, width, height):
    xs = [p[0] * width for p in polygon]; ys = [p[1] * height for p in polygon]
    return min(xs), max(xs), min(ys), max(ys)


@pytest.fixture(scope='module')
def predictor():
    return assist.Predictor(*assist.find_model(MODELS))


def test_runtime_is_detected():
    assert assist.available()


def test_find_model_prefers_full_precision(tmp_path):
    for name in ('m.encoder.quant.onnx', 'm.encoder.onnx', 'm.decoder.onnx'): (tmp_path / name).write_bytes(b'x')
    encoder, decoder = assist.find_model(tmp_path)
    assert encoder.name == 'm.encoder.onnx' and decoder.name == 'm.decoder.onnx'


def test_find_model_explains_what_is_missing(tmp_path):
    with pytest.raises(assist.AssistError, match='encoder'): assist.find_model(tmp_path)
    with pytest.raises(assist.AssistError, match='not found'): assist.find_model(tmp_path / 'absent')


def test_wrong_model_files_are_refused(tmp_path):
    (tmp_path / 'x.encoder.onnx').write_bytes(b'not a model'); (tmp_path / 'x.decoder.onnx').write_bytes(b'nope')
    with pytest.raises(assist.AssistError): assist.Predictor(*assist.find_model(tmp_path))


@pytest.mark.parametrize('height,width,click', [(600, 800, (300, 200)), (1200, 500, (250, 900)), (1700, 2560, (2000, 1500))])
def test_click_returns_a_valid_polygon_where_clicked(predictor, height, width, click):
    embedding = predictor.embed(np.zeros((height, width, 3), np.uint8))
    polygon = predictor.polygon(embedding, [(*click, 1)])
    assert valid(polygon)
    left, right, top, bottom = extent(polygon, width, height)
    # The stand-in returns a disk of 80 px at SAM's 1024 px scale around the click.
    radius = 80 * max(height, width) / 1024
    assert abs((left + right) / 2 - click[0]) < radius * .1 and abs((top + bottom) / 2 - click[1]) < radius * .1
    assert abs((right - left) / 2 - radius) < radius * .1


def test_prediction_is_fast_after_encoding(predictor):
    embedding = predictor.embed(np.zeros((1700, 2560, 3), np.uint8))
    started = time.perf_counter()
    for _ in range(3): predictor.polygon(embedding, [(1000, 800, 1)])
    assert (time.perf_counter() - started) / 3 < .5


def test_mask_to_polygon_keeps_the_clicked_object_and_fills_its_holes():
    mask = np.zeros((400, 400), bool)
    mask[50:200, 50:200] = True; mask[100:120, 100:120] = False      # a square with a hole
    mask[120, 200:300] = True                                         # a one-pixel strand
    mask[250:350, 250:350] = True                                     # another object
    for seed, expected in (((60, 60), (50, 200)), ((110, 110), (50, 200)), ((300, 300), (250, 350)), ((5, 5), (50, 200))):
        polygon = assist.mask_to_polygon(mask, seed)
        assert valid(polygon)
        left, right, _, _ = extent(polygon, 400, 400)
        assert (round(left), round(right)) == expected, seed


def test_concave_shapes_stay_concave():
    mask = np.zeros((300, 300), bool)
    mask[50:250, 50:100] = True; mask[50:100, 50:250] = True; mask[200:250, 50:250] = True
    polygon = assist.mask_to_polygon(mask, (70, 150))
    assert valid(polygon) and abs(polygon_area(polygon) * 300 * 300 - mask.sum()) / mask.sum() < .05


def test_noisy_and_tiny_masks():
    rng = np.random.default_rng(1)
    noisy = rng.random((300, 300)) > .5; noisy[100:200, 100:200] = True
    assert valid(assist.mask_to_polygon(noisy, (150, 150)))
    tiny = np.zeros((100, 100), bool); tiny[50:52, 50:52] = True
    assert assist.mask_to_polygon(tiny, (50, 50)) is None
    assert assist.mask_to_polygon(np.zeros((50, 50), bool), (5, 5)) is None


def test_corner_touching_parts_never_make_an_invalid_polygon():
    mask = np.zeros((100, 100), bool); mask[20:40, 20:40] = True; mask[40:60, 40:60] = True
    assert valid(assist.mask_to_polygon(mask, (30, 30)))


# ── The tool in the real window ─────────────────────────────────────────────────────────────

@pytest.fixture(scope='module')
def qt(tmp_path_factory):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path_factory.mktemp('settings')))
    yield app


def wait_for(qt, predicate, timeout=20):
    from PySide6.QtTest import QTest
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline: qt.processEvents(); QTest.qWait(10)
    assert predicate()


def test_smart_polygon_tool_end_to_end(qt, tmp_path):
    from PIL import Image
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    from lannotex.app import Main
    from lannotex.storage import Project
    root = tmp_path / 'project'; project = Project(root); project.add_label('boat'); project.set_setting('tasks', ['polygon'])
    image = tmp_path / 'harbour.png'; Image.new('RGB', (800, 600), (40, 90, 140)).save(image)
    project.add_image(image, 800, 600); project.close()

    w = Main(); w.settings.setValue('sam_model', str(MODELS)); w.show(); qt.processEvents()
    try:
        assert w.load_project(str(root))
        wait_for(qt, lambda: w.canvas.image is not None)
        assert w.tool_buttons['smart'].isVisible() and w.tool_buttons['smart'].isEnabled()
        w.set_tool('smart'); assert w.canvas.mode == 'smart'
        wait_for(qt, lambda: w.assist_key() in w.assist_cache)

        # Click at 3/8, 1/3 of the image: the proposal should centre there.
        point = w.canvas.screen((300 / 800, 200 / 600))
        QTest.mouseClick(w.canvas, Qt.LeftButton, Qt.NoModifier, QPoint(round(point.x()), round(point.y())))
        assert w.canvas.prompts and valid(w.canvas.proposal)
        left, right, top, bottom = extent(w.canvas.proposal, 800, 600)
        assert abs((left + right) / 2 - 300) < 15 and abs((top + bottom) / 2 - 200) < 15

        # Backspace takes the click back; a new click and Enter add the polygon.
        w.canvas.setFocus(); QTest.keyClick(w.canvas, Qt.Key_Backspace)
        assert not w.canvas.prompts and w.canvas.proposal is None
        QTest.mouseClick(w.canvas, Qt.LeftButton, Qt.NoModifier, QPoint(round(point.x()), round(point.y())))
        w.canvas.finish_polygon()
        added = [a for a in w.document.annotations if a.kind == 'polygon']
        assert len(added) == 1 and added[0].label == 'boat' and valid(added[0].geometry)
        assert w.canvas.mode == 'smart' and not w.canvas.prompts and w.canvas.proposal is None
        assert w.save()
    finally:
        w.dirty = False; w.close(); qt.processEvents()


def test_smart_tool_asks_for_a_model_when_none_is_set(qt, tmp_path, monkeypatch):
    from PIL import Image
    from PySide6.QtWidgets import QFileDialog

    from lannotex.app import Main
    from lannotex.storage import Project
    root = tmp_path / 'project'; project = Project(root); project.add_label('boat'); project.set_setting('tasks', ['polygon'])
    image = tmp_path / 'a.png'; Image.new('RGB', (64, 48)).save(image); project.add_image(image, 64, 48); project.close()
    asked = []
    monkeypatch.setattr(QFileDialog, 'getExistingDirectory', staticmethod(lambda *a, **k: asked.append(a) or ''))
    w = Main(); w.settings.setValue('sam_model', ''); w.show(); qt.processEvents()
    try:
        assert w.load_project(str(root)); wait_for(qt, lambda: w.canvas.image is not None)
        w.set_tool('smart')
        assert asked and w.canvas.mode == 'select'   # cancelled: the tool does not switch
        monkeypatch.setattr(QFileDialog, 'getExistingDirectory', staticmethod(lambda *a, **k: str(MODELS)))
        w.set_tool('smart')
        assert w.canvas.mode == 'smart' and w.settings.value('sam_model') == str(MODELS)
    finally:
        w.dirty = False; w.close(); qt.processEvents()
