"""The canvas on its own: gestures, modes and view state, driven with real Qt events."""
import os

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QKeyEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from lannotex.canvas import Canvas
from lannotex.domain import Annotation


@pytest.fixture(scope='module')
def qt():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def canvas(qt):
    c=Canvas(); c.resize(800,600); c.colors={'cat':'#ff0000','dog':'#00ff00'}; c.label='cat'
    image=QImage(400,300,QImage.Format_ARGB32_Premultiplied); image.fill(0xff808080)
    c.set_image(image); c.show(); qt.processEvents()
    c.committed=[]
    def accept(annotations): c.committed.append(annotations); c.set_annotations(annotations)
    c.edited.connect(accept)
    yield c
    c.close()


def at(c,x,y): return c.screen([x,y]).toPoint()

def drag(c,a,b,button=Qt.LeftButton):
    QTest.mousePress(c,button,Qt.NoModifier,at(c,*a)); QTest.mouseMove(c,at(c,*b)); QTest.mouseRelease(c,button,Qt.NoModifier,at(c,*b))

def wheel(c,dx,dy):
    pos=QPointF(400,300)
    QApplication.sendEvent(c,QWheelEvent(pos,c.mapToGlobal(pos),QPoint(),QPoint(dx,dy),Qt.NoButton,Qt.NoModifier,Qt.NoScrollPhase,False))

def key(c,kind,code,repeat=False): QApplication.sendEvent(c,QKeyEvent(kind,code,Qt.NoModifier,'',repeat))


def test_redraw_returns_to_select_and_keeps_the_shape_in_place(canvas):
    c=canvas; first=Annotation('cat','box',[.1,.1,.3,.3]); second=Annotation('dog','box',[.6,.6,.8,.8])
    c.set_annotations([first,second]); modes=[]; c.mode_changed.connect(modes.append)
    c.select(first.id); c.redraw()
    assert c.mode=='box' and modes==['box']
    drag(c,(.2,.2),(.4,.5))
    assert c.mode=='select' and modes==['box','select'] and c.redraw_id is None
    assert [a.id for a in c.annotations]==[first.id,second.id]   # same number, same stacking order
    assert c.annotations[0].geometry!=first.geometry and c.selection==first.id
    drag(c,(.7,.7),(.75,.75))                                    # a move, not a third shape
    assert len(c.annotations)==2


def test_cancelled_redraw_and_polygon_redraw_return_to_select(canvas):
    c=canvas; shape=Annotation('cat','polygon',[[.1,.1],[.4,.1],[.4,.4]]); other=Annotation('dog','box',[.6,.6,.8,.8])
    c.set_annotations([shape,other]); c.select(shape.id); c.redraw(); assert c.mode=='polygon'
    c.cancel(); assert c.mode=='select' and c.annotations[0].geometry==shape.geometry
    c.select(shape.id); c.redraw(); c.points=[[.2,.2],[.5,.2],[.5,.5]]; c.finish_polygon()
    assert c.mode=='select' and [a.id for a in c.annotations]==[shape.id,other.id]
    assert c.annotations[0].geometry==[[.2,.2],[.5,.2],[.5,.5]]
    c.set_mode('box'); c.set_mode('box'); c.cancel()
    assert c.mode=='box'                                         # a plain cancel keeps the tool


def test_a_second_button_cannot_corrupt_a_drag(canvas):
    c=canvas; c.set_mode('box')
    QTest.mousePress(c,Qt.LeftButton,Qt.NoModifier,at(c,.2,.2)); QTest.mouseMove(c,at(c,.5,.5))
    QTest.mousePress(c,Qt.MiddleButton,Qt.NoModifier,at(c,.5,.5))      # must not turn the draw into a pan
    assert c.drag['kind']=='draw'
    QTest.mouseRelease(c,Qt.RightButton,Qt.NoModifier,at(c,.5,.5))     # nor may another button finish it
    assert c.committed==[] and c.drag is not None
    QTest.mouseRelease(c,Qt.MiddleButton,Qt.NoModifier,at(c,.5,.5))
    QTest.mouseMove(c,at(c,.6,.6)); QTest.mouseRelease(c,Qt.LeftButton,Qt.NoModifier,at(c,.6,.6))
    assert len(c.committed)==1 and c.preview is None and c.drag is None
    QTest.mouseClick(c,Qt.LeftButton,Qt.NoModifier,at(c,.9,.9))        # no phantom box on the next click
    assert len(c.committed)==1


def test_a_lost_release_does_not_block_the_next_gesture(canvas):
    c=canvas; c.set_mode('box')
    QTest.mousePress(c,Qt.LeftButton,Qt.NoModifier,at(c,.2,.2)); QTest.mouseMove(c,at(c,.3,.3))
    drag(c,(.5,.5),(.7,.7))                                            # the first release never came
    assert len(c.committed)==1 and c.committed[0][0].geometry[0]==pytest.approx(.5,abs=.01)


def test_stale_vertex_index_is_dropped(canvas):
    c=canvas; five=Annotation('cat','polygon',[[.2,.2],[.5,.15],[.6,.4],[.5,.6],[.2,.6]])
    c.set_annotations([five]); c.select(five.id); c.vertex=4
    four=Annotation('cat','polygon',five.geometry[:4],five.id); c.set_annotations([four])
    assert c.selection==five.id and c.vertex is None
    c.vertex=9; c.delete_vertex()                                     # out of range: ignored, not IndexError
    assert c.vertex is None and c.committed==[]
    moved=Annotation('cat','polygon',[[.25,.2]]+four.geometry[1:],five.id); c.vertex=1; c.set_annotations([moved])
    assert c.vertex==1                                                # same vertex count: the handle stays


def test_wheel_ignores_horizontal_and_zero_delta_events(canvas):
    c=canvas; c.set_zoom(2); before=c.zoom
    wheel(c,120,0); wheel(c,0,0)
    assert c.zoom==before
    wheel(c,0,120); assert c.zoom==pytest.approx(before*1.15)
    wheel(c,0,-60); assert c.zoom==pytest.approx(before*1.15**.5)     # a half step from a touchpad


def test_focus_loss_and_auto_repeat_leave_no_stuck_state(canvas):
    c=canvas; c.set_mode('polygon'); c.setFocus()
    key(c,QEvent.KeyPress,Qt.Key_Space); assert c.space
    key(c,QEvent.KeyRelease,Qt.Key_Space,repeat=True); assert c.space  # still held
    key(c,QEvent.KeyRelease,Qt.Key_Space); assert not c.space
    assert c.cursor().shape()==Qt.CrossCursor                          # the drawing cursor comes back
    c.points=[[.1,.1],[.2,.1]]; c.minimap_drag=True
    c.drag={'kind':'pan','start':QPointF(),'pan':QPointF(),'button':Qt.LeftButton}; c.space=True
    c.focusOutEvent(__import__('PySide6.QtGui',fromlist=['QFocusEvent']).QFocusEvent(QEvent.FocusOut))
    assert not c.minimap_drag and c.drag is None and not c.space
    assert c.points==[[.1,.1],[.2,.1]] and c.cursor().shape()==Qt.CrossCursor


def test_polygon_closes_on_its_first_vertex_and_backspace_steps_back(canvas):
    c=canvas; c.set_mode('polygon')
    for p in ((.2,.2),(.5,.2),(.5,.5),(.2,.5)): QTest.mouseClick(c,Qt.LeftButton,Qt.NoModifier,at(c,*p))
    QTest.mouseClick(c,Qt.LeftButton,Qt.NoModifier,at(c,.2,.5))        # a repeat click adds no duplicate
    assert len(c.points)==4
    key(c,QEvent.KeyPress,Qt.Key_Backspace); assert len(c.points)==3
    override=QKeyEvent(QEvent.ShortcutOverride,Qt.Key_Backspace,Qt.NoModifier); QApplication.sendEvent(c,override)
    assert override.isAccepted()
    QTest.mouseClick(c,Qt.LeftButton,Qt.NoModifier,at(c,.2,.2))        # clicking the start closes it
    assert c.points==[] and len(c.committed)==1 and len(c.committed[0][0].geometry)==3


def test_actual_pixels_is_reachable_for_a_tiny_image(canvas):
    c=canvas; tiny=QImage(28,28,QImage.Format_ARGB32_Premultiplied); tiny.fill(0xff000000); c.set_image(tiny)
    seen=[]; c.zoomed.connect(seen.append); c.actual_pixels()
    assert c.source_scale()==pytest.approx(1) and seen[-1]==100


def test_double_click_just_outside_an_edge_inserts_a_vertex(canvas):
    c=canvas; shape=Annotation('cat','polygon',[[.2,.2],[.6,.2],[.6,.6],[.2,.6]]); c.set_annotations([shape]); c.select(shape.id)
    spot=at(c,.4,.2)-QPoint(0,6)                                       # six pixels above the top edge
    QTest.mousePress(c,Qt.LeftButton,Qt.NoModifier,spot); QTest.mouseRelease(c,Qt.LeftButton,Qt.NoModifier,spot)
    assert c.selection==shape.id
    QTest.mouseDClick(c,Qt.LeftButton,Qt.NoModifier,spot)
    assert len(c.committed)==1 and len(c.committed[0][0].geometry)==5
    far=at(c,.9,.9); QTest.mouseClick(c,Qt.LeftButton,Qt.NoModifier,far)
    assert c.selection is None                                         # a click well away still deselects


def test_pixel_grid_rows_follow_the_image_height(canvas,qt):
    c=canvas; preview=QImage(300,200,QImage.Format_ARGB32_Premultiplied); preview.fill(0xffffffff)
    c.set_image(preview,(30000,20001)); c.set_source_scale(16); r=c.image_rect()
    lines=[]
    class Recorder:
        def save(self): pass
        def restore(self): pass
        def setRenderHint(self,*a): pass
        def setPen(self,*a): pass
        def drawLine(self,a,b): lines.append((a,b))
    c.pan=c.pan+QPointF(0,c.height()-40-r.bottom()); r=c.image_rect()   # look at the bottom edge
    c.draw_grid(Recorder(),r,c.source_scale())
    rows=[a.y() for a,b in lines if a.y()==b.y() and a.x()!=b.x()]
    assert len(rows)>10
    pitch=r.height()/20001
    assert all(abs((y-r.top())/pitch-round((y-r.top())/pitch))<1e-6 for y in rows)
    assert max(rows)>=r.bottom()-pitch-1e-6                            # the last row lines up with the image edge


def test_reset_tile_request_asks_again(canvas,qt):
    c=canvas; preview=QImage(400,300,QImage.Format_ARGB32_Premultiplied); preview.fill(0xff404040)
    c.set_image(preview,(4000,3000)); asked=[]; c.tiles_wanted.connect(lambda: asked.append(1))
    c.set_source_scale(1); c.repaint(); c.repaint()
    assert len(asked)==1                                               # latched: one request per image
    c.reset_tile_request(); c.repaint()
    assert len(asked)==2
