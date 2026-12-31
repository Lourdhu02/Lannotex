"""Native canvas. Geometry lives in the document, never in disposable graphics items."""
import math
from copy import deepcopy

from PIL import Image
from PySide6.QtCore import QEvent, QPointF, QRectF, QSizeF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from .domain import Annotation, validate, validate_cached
from .i18n import tr
from .tiles import TILE, TileCache

CACHE_LIMIT = 8192
MAX_PIXEL_SCALE = 64
GRID_FROM_SCALE = 12
MINIMAP = QSizeF(200, 140)
CLOSE_RADIUS = 8      # px: a click this near the first vertex closes the polygon
REPEAT_RADIUS = 3     # px: a click this near the last vertex is a double press, not a new vertex
EDGE_RADIUS = 12      # px: a double-click this near an edge inserts a vertex


def build_lut(brightness=0, contrast=0, gamma=1.):
    """Display-only tone curve. brightness/contrast in -100..100, gamma 0.2..3. None = identity."""
    if brightness == 0 and contrast == 0 and gamma == 1: return None
    factor = 1 + contrast/100 if contrast <= 0 else 1 / (1 - min(contrast, 99)/100)
    lut = []
    for v in range(256):
        x = min(1., max(0., (v/255 - .5)*factor + .5 + brightness/200))
        lut.append(round(x ** (1/gamma) * 255))
    return lut


def apply_lut(image, lut):
    w, h = image.width(), image.height()
    pil = Image.frombuffer('RGBA', (w, h), bytes(image.constBits()), 'raw', 'BGRA', image.bytesPerLine(), 1)
    out = pil.point(lut*3 + list(range(256))).tobytes('raw', 'BGRA')
    return QImage(out, w, h, w*4, QImage.Format_ARGB32_Premultiplied).copy()


class Canvas(QWidget):
    edited = Signal(object)
    selected = Signal(object)
    zoomed = Signal(int)
    message = Signal(str)
    tiles_wanted = Signal()
    mode_changed = Signal(str)
    # Smart polygon: the click prompts changed; the window answers with set_proposal().
    prompted = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumSize(280, 200)
        self.setAccessibleName(tr('Image annotation canvas'))
        self.image = None
        self.annotations = []
        self.colors = {}
        self.label = ''
        self.mode = 'select'
        self.selection = None
        self.vertex = None
        self.opacity = .15
        self.zoom = 1.
        self.pan = QPointF()
        self.points = []
        self.prompts = []       # smart polygon clicks: [x, y, 1 to add | 0 to exclude], normalized
        self.proposal = None    # the polygon the model suggests for those clicks, normalized
        self.drag = None
        self.preview = None
        self.redraw_id = None
        self.space = False
        self.empty_title = tr('Your next dataset starts here')
        self.empty_detail = tr('Create or open a project, then import your images.')
        self.pyramid = None
        self.draw_tiles_count = 0
        self.tiles = TileCache()
        self.source = None
        self.tiles_requested = False
        self.show_minimap = True
        self.show_grid = True
        self.minimap_rect = QRectF()
        self.minimap_drag = False
        self._polygons = {}
        self._boxes = {}
        self.adjustments = (0, 0, 1.)
        self.lut = None
        self.adjusted = None

    def set_adjustments(self, brightness=0, contrast=0, gamma=1.):
        self.adjustments = (brightness, contrast, gamma)
        self.lut = build_lut(brightness, contrast, gamma)
        self.adjusted = None
        self.update()

    def set_image(self, image, source=None):
        """`image` is a display preview; `source` is the original (width, height) after EXIF rotation."""
        self.cancel()
        self.image = image
        self.pyramid = None
        self.adjusted = None
        self.tiles_requested = False
        self.source = source or ((image.width(), image.height()) if image is not None else None)
        self.fit()

    def set_pyramid(self, pyramid):
        self.pyramid = pyramid
        self.update()

    def preview_scale(self):
        """Screen pixels per source pixel at which the preview stops carrying real detail."""
        if self.image is None or not self.source: return 1.
        return self.image.width() / self.source[0]

    def needs_detail(self):
        return self.image is not None and self.source is not None and self.source[0] > self.image.width()

    def source_scale(self):
        """Screen pixels per original image pixel (1.0 = 100%)."""
        if self.image is None or not self.source: return 1.
        return self.image_rect().width() / self.source[0]

    def base_scale(self):
        w, h = self.image.width(), self.image.height()
        return min(max(1, self.width()-64)/w, max(1, self.height()-64)/h)

    def set_zoom(self, zoom, anchor=None):
        if self.image is None: return
        actual = self.source[0] / (self.image.width() * self.base_scale())
        top = MAX_PIXEL_SCALE * actual
        anchor = anchor if anchor is not None else QPointF(self.width()/2, self.height()/2)
        before = self.image_rect()
        u = (anchor.x()-before.x())/before.width(); v = (anchor.y()-before.y())/before.height()
        # A tiny image fits the window at well over 10x, so 100% lies below the usual floor.
        self.zoom = max(min(.1, actual), min(max(1., top), zoom))
        after = self.image_rect()
        self.pan += QPointF(anchor.x()-(after.x()+u*after.width()), anchor.y()-(after.y()+v*after.height()))
        self.zoomed.emit(round(self.source_scale()*100))
        self.update()

    def zoom_by(self, factor, anchor=None): self.set_zoom(self.zoom*factor, anchor)

    def set_source_scale(self, scale):
        """Zoom so one source pixel covers `scale` screen pixels (1.0 is actual size)."""
        if self.image is not None:
            self.set_zoom(scale * self.source[0] / (self.image.width() * self.base_scale()))

    def actual_pixels(self):
        self.set_source_scale(1.)

    def center_on(self, nx, ny):
        r = self.image_rect()
        self.pan += QPointF(self.width()/2-(r.left()+nx*r.width()), self.height()/2-(r.top()+ny*r.height()))
        self.update()

    def toggle_minimap(self): self.show_minimap = not self.show_minimap; self.update()
    def toggle_grid(self): self.show_grid = not self.show_grid; self.update()

    def set_annotations(self, annotations):
        before = next((a for a in self.annotations if a.id == self.selection), None)
        self.annotations = deepcopy(annotations)
        self._polygons.clear()
        self._boxes.clear()
        after = next((a for a in self.annotations if a.id == self.selection), None)
        if after is None: self.select(None)
        elif self.vertex is not None and (before is None or len(self.vertices(before)) != len(self.vertices(after))):
            # The remembered index would now point at a different vertex, or past the end.
            self.vertex = None
        self.update()

    def reset_tile_request(self):
        """Ask for tiles again on the next paint. A request made while another image's build
        was still winding down is dropped by the app, and nothing else would repeat it."""
        self.tiles_requested = False
        self.update()

    def visible_bounds(self, rect):
        """The on-screen viewport expressed in normalized image coordinates."""
        view = QRectF(self.rect())
        return ((view.left()-rect.left())/rect.width(), (view.top()-rect.top())/rect.height(),
                (view.right()-rect.left())/rect.width(), (view.bottom()-rect.top())/rect.height())

    def bounds(self, a):
        """Normalized (left, top, right, bottom), memoized per annotation object."""
        hit = self._boxes.get(id(a))
        if hit is not None and hit[0] is a:
            return hit[1]
        points = self.vertices(a)
        if not points:
            box = None
        else:
            xs = [p[0] for p in points]
            ys = [p[1] for p in points]
            box = (min(xs), min(ys), max(xs), max(ys))
        if len(self._boxes) > CACHE_LIMIT: self._boxes.clear()
        self._boxes[id(a)] = (a, box)
        return box

    def screen_polygon(self, a, rect):
        """Screen-space QPolygonF, rebuilt only when the shape or the view transform changes."""
        key = (round(rect.left(), 3), round(rect.top(), 3), round(rect.width(), 3), round(rect.height(), 3))
        hit = self._polygons.get(id(a))
        if hit is not None and hit[0] is a and hit[1] == key:
            return hit[2]
        poly = QPolygonF([self.screen(p) for p in self.vertices(a)])
        if len(self._polygons) > CACHE_LIMIT: self._polygons.clear()
        self._polygons[id(a)] = (a, key, poly)
        return poly

    def mode_cursor(self):
        if self.space: return Qt.OpenHandCursor
        return Qt.CrossCursor if self.mode in ('box', 'polygon', 'smart') else Qt.ArrowCursor

    def _apply_mode(self, mode):
        changed = mode != self.mode
        self.mode = mode
        self.setCursor(self.mode_cursor())
        if changed: self.mode_changed.emit(mode)

    def set_mode(self, mode):
        self._reset_drawing()
        self._apply_mode(mode)
        self.update()
        self.setFocus()

    def select(self, ident):
        self.selection = ident
        self.vertex = None
        self.selected.emit(ident)
        self.update()

    def fit(self):
        self.zoom = 1.
        self.pan = QPointF()
        self.zoomed.emit(round(self.source_scale()*100))
        self.update()

    def image_rect(self):
        if self.image is None: return QRectF()
        w, h = self.image.width(), self.image.height()
        scale = min(max(1, self.width()-64)/w, max(1, self.height()-64)/h)*self.zoom
        return QRectF((self.width()-w*scale)/2+self.pan.x(), (self.height()-h*scale)/2+self.pan.y(), w*scale, h*scale)

    def screen(self, p):
        r = self.image_rect()
        return QPointF(r.left()+p[0]*r.width(), r.top()+p[1]*r.height())

    def normalized(self, p):
        r = self.image_rect()
        return [max(0., min(1., (p.x()-r.left())/max(1,r.width()))), max(0., min(1., (p.y()-r.top())/max(1,r.height())))]

    @staticmethod
    def vertices(a):
        if a.kind == 'polygon': return a.geometry
        if a.kind == 'box':
            x,y,r,b = a.geometry
            return [[x,y],[r,y],[r,b],[x,b]]
        return []

    def sized_font(self, points, weight=QFont.Normal):
        font = QFont(self.font())
        font.setPointSize(points)
        font.setWeight(weight)
        return font

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().base())
        painter.setRenderHint(QPainter.Antialiasing)
        if self.image is None:
            painter.setPen(self.palette().text().color())
            painter.setFont(self.sized_font(20, QFont.DemiBold))
            painter.drawText(self.rect().adjusted(24,-30,-24,-30), Qt.AlignCenter, self.empty_title)
            painter.setFont(self.sized_font(10))
            painter.drawText(self.rect().adjusted(24,50,-24,50), Qt.AlignCenter | Qt.TextWordWrap, self.empty_detail)
            return
        r = self.image_rect()
        scale = self.source_scale()
        zoomed_in = scale > self.preview_scale() * 1.05 and self.needs_detail()
        if zoomed_in and not self.tiles_requested:
            self.tiles_requested = True; self.tiles_wanted.emit()
        # The preview is always painted first, so missing tiles simply look soft, never blank.
        self.draw_visible(painter, r, self.image)
        self.draw_tiles_count = self.draw_tiles(painter, r, scale) if zoomed_in and self.pyramid is not None else 0
        painter.setClipRect(r)
        if self.show_grid and scale >= GRID_FROM_SCALE: self.draw_grid(painter, r, scale)
        shown = self.preview if self.preview is not None else self.annotations
        window = self.visible_bounds(r)
        for n, a in enumerate(shown, 1):
            pts = self.vertices(a)
            if not pts: continue
            box = self.bounds(a)
            if box and (box[2] < window[0] or box[0] > window[2] or box[3] < window[1] or box[1] > window[3]):
                continue
            color = QColor(self.colors.get(a.label, '#38bfa7'))
            selected = a.id == self.selection
            painter.setPen(QPen(color, 2.4 if selected else 1.5))
            fill = QColor(color); fill.setAlphaF(self.opacity)
            painter.setBrush(fill)
            poly = self.screen_polygon(a, r)
            painter.drawPolygon(poly)
            anchor = poly.boundingRect().topLeft()
            text = f'{n}  {a.label}'
            painter.setFont(self.sized_font(9, QFont.DemiBold))
            width = painter.fontMetrics().horizontalAdvance(text)+14
            badge = QRectF(anchor.x(), max(r.top(), anchor.y()-23), width, 22)
            painter.fillRect(badge, color)
            painter.setPen(QColor('#101820'))
            painter.drawText(badge, Qt.AlignCenter, text)
            if selected:
                for i, p in enumerate(poly):
                    painter.setPen(QPen(color, 1.5))
                    painter.setBrush(QColor('#f4f8fc') if i != self.vertex else QColor('#f4ba58'))
                    painter.drawRect(QRectF(p.x()-4,p.y()-4,8,8))
        painter.setClipping(False)
        if self.points:
            painter.setPen(QPen(QColor('#f4ba58'), 2, Qt.DashLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawPolyline(QPolygonF([self.screen(p) for p in self.points]))
            for p in self.points:
                painter.setBrush(QColor('#f4ba58')); painter.drawEllipse(self.screen(p), 3.5, 3.5)
        if self.proposal:
            color = QColor(self.colors.get(self.label, '#38bfa7'))
            fill = QColor(color); fill.setAlphaF(max(.2, self.opacity))
            painter.setPen(QPen(color, 2, Qt.DashLine)); painter.setBrush(fill)
            painter.drawPolygon(QPolygonF([self.screen(p) for p in self.proposal]))
        for x, y, label in self.prompts:
            painter.setPen(QPen(QColor('#ffffff'), 1.5))
            painter.setBrush(QColor('#2fbf71') if label else QColor('#e5484d'))
            painter.drawEllipse(self.screen((x, y)), 5, 5)
        self.draw_minimap(painter, r)

    def draw_visible(self, painter, r, image):
        """Draw only the on-screen part of the image; cost tracks the viewport, not the image size."""
        visible = r.intersected(QRectF(self.rect()))
        if visible.isEmpty(): return
        sx, sy = image.width()/r.width(), image.height()/r.height()
        source = QRectF((visible.left()-r.left())*sx, (visible.top()-r.top())*sy, visible.width()*sx, visible.height()*sy)
        painter.save()
        painter.setRenderHint(QPainter.SmoothPixmapTransform, r.width()/image.width() < 3)
        if self.lut is None:
            painter.drawImage(visible, image, source)
        else:
            # Tone-adjust only the on-screen pixels; whole-pixel bounds keep the crop aligned with the geometry.
            src = source.toAlignedRect().intersected(image.rect())
            key = (image.cacheKey(), src.x(), src.y(), src.width(), src.height(), self.adjustments)
            if self.adjusted is None or self.adjusted[0] != key:
                self.adjusted = (key, apply_lut(image.copy(src), self.lut))
            target = QRectF(r.left()+src.x()/sx, r.top()+src.y()/sy, src.width()/sx, src.height()/sy)
            painter.drawImage(target, self.adjusted[1])
        painter.restore()

    def draw_tiles(self, painter, r, scale):
        """Paint only the tiles the viewport touches, at the level closest to screen resolution."""
        pyramid = self.pyramid
        level = pyramid.level_for_scale(scale)
        if not pyramid.has_level(level):
            level = next((k for k in range(level, pyramid.levels) if pyramid.has_level(k)), None)
            if level is None: return 0
        width, height = pyramid.level_size(level)
        cols, rows = pyramid.grid(level)
        left, top, right, bottom = self.visible_bounds(r)
        first_col = max(0, int(left * width) // TILE)
        last_col = min(cols - 1, int(right * width) // TILE)
        first_row = max(0, int(top * height) // TILE)
        last_row = min(rows - 1, int(bottom * height) // TILE)
        painter.save()
        painter.setRenderHint(QPainter.SmoothPixmapTransform, scale < 2)
        drawn = 0
        for row in range(first_row, last_row + 1):
            for col in range(first_col, last_col + 1):
                tile = self.tiles.get(pyramid, level, col, row)
                if tile is None:
                    # A finished level with an unreadable tile was just invalidated: ask for a rebuild.
                    if not pyramid.has_level(level): self.tiles_requested = False
                    continue
                if self.lut is not None: tile = apply_lut(tile, self.lut)
                x0, y0 = col * TILE / width, row * TILE / height
                x1 = min(1., (col * TILE + tile.width()) / width)
                y1 = min(1., (row * TILE + tile.height()) / height)
                painter.drawImage(QRectF(r.left() + x0 * r.width(), r.top() + y0 * r.height(),
                                         (x1 - x0) * r.width(), (y1 - y0) * r.height()), tile)
                drawn += 1
        painter.restore()
        return drawn

    def draw_grid(self, painter, r, scale):
        visible = r.intersected(QRectF(self.rect()))
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, False)
        painter.setPen(QPen(QColor(16, 16, 16, 120), 1))
        # Rows use their own pitch: the preview's aspect is rounded, so the x pitch drifts down the image.
        pitch = r.height()/self.source[1] if self.source else scale
        first_x = math.floor((visible.left()-r.left())/scale); last_x = math.ceil((visible.right()-r.left())/scale)
        first_y = math.floor((visible.top()-r.top())/pitch); last_y = math.ceil((visible.bottom()-r.top())/pitch)
        for i in range(first_x, last_x+1):
            x = r.left()+i*scale; painter.drawLine(QPointF(x, visible.top()), QPointF(x, visible.bottom()))
        for j in range(first_y, last_y+1):
            y = r.top()+j*pitch; painter.drawLine(QPointF(visible.left(), y), QPointF(visible.right(), y))
        painter.restore()

    def draw_minimap(self, painter, r):
        self.minimap_rect = QRectF()
        if not self.show_minimap or QRectF(self.rect()).contains(r): return
        w, h = self.image.width(), self.image.height()
        k = min(MINIMAP.width()/w, MINIMAP.height()/h)
        box = QRectF(self.width()-w*k-14, self.height()-h*k-14, w*k, h*k)
        self.minimap_rect = box
        painter.save()
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.setOpacity(.92)
        painter.fillRect(box.adjusted(-3, -3, 3, 3), self.palette().window())
        painter.drawImage(box, self.image)
        painter.setOpacity(1)
        view = QRectF(self.rect()).intersected(r)
        viewport = QRectF(box.left()+(view.left()-r.left())/r.width()*box.width(), box.top()+(view.top()-r.top())/r.height()*box.height(),
                          view.width()/r.width()*box.width(), view.height()/r.height()*box.height())
        if viewport.width() < 8 or viewport.height() < 8:
            center = viewport.center(); viewport = QRectF(center.x()-4, center.y()-4, 8, 8)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(0, 0, 0, 160), 3)); painter.drawRect(viewport)
        painter.setPen(QPen(QColor('#37b8a5'), 1.6)); painter.drawRect(viewport)
        painter.setPen(QPen(self.palette().mid().color(), 1)); painter.drawRect(box.adjusted(-3, -3, 3, 3))
        painter.restore()

    def minimap_jump(self, pos):
        box = self.minimap_rect
        self.center_on(min(1, max(0, (pos.x()-box.left())/box.width())), min(1, max(0, (pos.y()-box.top())/box.height())))

    def wheelEvent(self, event):
        if self.image is None: return
        steps = event.angleDelta().y()/120
        # Horizontal scrolling and the zero-delta events a touchpad sends are not a zoom.
        if not steps: event.ignore(); return
        self.zoom_by(1.15 ** max(-4., min(4., steps)), event.position())

    def mousePressEvent(self, event):
        self.setFocus()
        if self.image is None: return
        # One gesture at a time: a second button must not replace or finish the drag in progress.
        if self.drag:
            if event.button() != self.drag.get('button'): return
            self.drag = None; self.preview = None  # its release never arrived; start over
        if self.minimap_drag:
            if event.button() != Qt.LeftButton: return
            self.minimap_drag = False
        if event.button() == Qt.LeftButton and self.minimap_rect.contains(event.position()):
            self.minimap_drag = True; self.minimap_jump(event.position()); return
        if event.button() == Qt.MiddleButton or (self.space and event.button() == Qt.LeftButton):
            self.preview = None
            self.drag = {'kind':'pan','start':event.position(),'pan':QPointF(self.pan),'button':event.button()}
            self.setCursor(Qt.ClosedHandCursor)
            return
        if self.mode == 'smart' and event.button() in (Qt.LeftButton, Qt.RightButton):
            if not self.image_rect().contains(event.position()): return
            if not self.label:
                self.message.emit(tr('Add and select a label before drawing.')); return
            # Left click adds the object under it; right click or Shift-click excludes that area.
            exclude = event.button() == Qt.RightButton or bool(event.modifiers() & Qt.ShiftModifier)
            self.prompts.append([*self.normalized(event.position()), 0 if exclude else 1])
            self.prompted.emit([list(p) for p in self.prompts]); self.update(); return
        if event.button() != Qt.LeftButton or not self.image_rect().contains(event.position()): return
        p = self.normalized(event.position())
        if self.mode in ('box','polygon'):
            if not self.label:
                self.message.emit(tr('Add and select a label before drawing.')); return
            if self.mode == 'polygon':
                if len(self.points) >= 3 and self._near(self.points[0], event.position(), CLOSE_RADIUS):
                    self.finish_polygon(); return
                if self.points and self._near(self.points[-1], event.position(), REPEAT_RADIUS): return
                if len(self.points) >= 1000: self.message.emit(tr('A polygon supports up to 1000 vertices.')); return
                self.points.append(p); self.update(); return
            self.drag = {'kind':'draw','start':p,'button':event.button()}
            return
        chosen = next((a for a in self.annotations if a.id == self.selection), None)
        if chosen:
            for i, vertex in enumerate(self.vertices(chosen)):
                q = self.screen(vertex)
                if math.hypot(q.x()-event.position().x(),q.y()-event.position().y()) < 10:
                    self.vertex = i
                    self.drag = {'kind':'vertex','start':p,'original':deepcopy(chosen),'vertex':i,'button':event.button()}
                    self.update(); return
        rect = self.image_rect()
        for a in reversed(self.annotations):
            box = self.bounds(a)
            if box is None or not (box[0] <= p[0] <= box[2] and box[1] <= p[1] <= box[3]):
                continue
            if self.screen_polygon(a, rect).containsPoint(event.position(), Qt.OddEvenFill):
                self.select(a.id)
                self.drag = {'kind':'move','start':p,'original':deepcopy(a),'button':event.button()}
                return
        # Just outside the selected polygon but on its outline: keep it selected, so the
        # double-click that adds a vertex still has something to add it to.
        if chosen and chosen.kind == 'polygon' and self._nearest_edge(chosen, event.position())[0] < EDGE_RADIUS: return
        self.select(None)

    def _near(self, point, pos, radius):
        q = self.screen(point)
        return math.hypot(q.x()-pos.x(), q.y()-pos.y()) <= radius

    def _nearest_edge(self, a, pos):
        """(distance in px, edge index, normalized point on that edge) for a polygon."""
        best = (math.inf, 0, None)
        for i, (p,q) in enumerate(zip(a.geometry,a.geometry[1:]+a.geometry[:1],strict=True)):
            u,v = self.screen(p),self.screen(q)
            dx,dy = v.x()-u.x(),v.y()-u.y()
            t = max(0,min(1,((pos.x()-u.x())*dx+(pos.y()-u.y())*dy)/max(1e-8,dx*dx+dy*dy)))
            distance = math.hypot(pos.x()-u.x()-t*dx,pos.y()-u.y()-t*dy)
            if distance < best[0]: best = (distance,i,[p[0]+t*(q[0]-p[0]),p[1]+t*(q[1]-p[1])])
        return best

    def mouseMoveEvent(self, event):
        if self.minimap_drag: self.minimap_jump(event.position()); return
        if not self.drag: return
        d = self.drag
        if d['kind'] == 'pan':
            self.pan = d['pan']+event.position()-d['start']; self.update(); return
        p = self.normalized(event.position())
        if d['kind'] == 'draw':
            x,y = d['start']
            a = Annotation(self.label, 'box', [min(x,p[0]),min(y,p[1]),max(x,p[0]),max(y,p[1])])
            self.preview = self._placed(a)
        else:
            a = deepcopy(d['original'])
            if d['kind'] == 'move':
                pts = self.vertices(a)
                dx = max(-min(v[0] for v in pts),min(1-max(v[0] for v in pts),p[0]-d['start'][0]))
                dy = max(-min(v[1] for v in pts),min(1-max(v[1] for v in pts),p[1]-d['start'][1]))
                if a.kind == 'box': a.geometry = [a.geometry[0]+dx,a.geometry[1]+dy,a.geometry[2]+dx,a.geometry[3]+dy]
                else: a.geometry = [[v[0]+dx,v[1]+dy] for v in pts]
            elif a.kind == 'polygon': a.geometry[d['vertex']] = p
            else:
                opposite = self.vertices(a)[(d['vertex']+2)%4]
                a.geometry = [min(p[0],opposite[0]),min(p[1],opposite[1]),max(p[0],opposite[0]),max(p[1],opposite[1])]
            self.preview = [a if b.id == a.id else b for b in self.annotations]
        self.update()

    def mouseReleaseEvent(self, event):
        if self.minimap_drag:
            if event.button() == Qt.LeftButton: self.minimap_drag = False
            return
        if not self.drag or event.button() != self.drag.get('button', event.button()): return
        kind = self.drag['kind']
        self.drag = None
        if kind == 'pan': self.preview = None; self.setCursor(self.mode_cursor()); self.update(); return
        if self.preview is not None:
            labels = set(self.colors)
            errors = [error for a in self.preview for error in validate_cached(a, labels)]
            if errors: self.message.emit(errors[0])
            else:
                redrawn = kind == 'draw' and self.redraw_id is not None
                if kind == 'draw': self.selection = self.redraw_id or self.preview[-1].id
                self.edited.emit(deepcopy(self.preview))
                self.selected.emit(self.selection)
                self.redraw_id = None
                # The replacement is drawn: back to Select, or the next drag draws another shape.
                if redrawn: self._apply_mode('select')
        self.preview = None
        self.update()

    def _placed(self, a):
        """The annotations with a newly drawn shape added; a redraw replaces its original in
        place, so the shape keeps its number and its position in the stacking order."""
        if self.redraw_id is None: return self.annotations+[a]
        a.id = self.redraw_id
        if not any(b.id == a.id for b in self.annotations): return self.annotations+[a]
        return [a if b.id == a.id else b for b in self.annotations]

    def set_proposal(self, polygon):
        """Show the model's polygon for the current clicks, or clear it with None."""
        self.proposal = polygon
        self.update()

    def accept_proposal(self):
        """Add the suggested polygon as a real annotation; the tool stays ready for the next object."""
        if not self.proposal: return False
        a = Annotation(self.label, 'polygon', deepcopy(self.proposal))
        errors = validate(a, set(self.colors))
        if errors: self.message.emit(errors[0]); return False
        placed = self._placed(a)
        redrawn = self.redraw_id is not None
        self.selection = a.id
        self.prompts = []; self.proposal = None; self.redraw_id = None
        self.edited.emit(placed)
        self.selected.emit(a.id)
        if redrawn: self._apply_mode('select')
        self.update()
        return True

    def finish_polygon(self):
        if self.mode == 'smart': self.accept_proposal(); return
        if not self.points: return
        a = Annotation(self.label,'polygon',deepcopy(self.points))
        redrawn = self.redraw_id is not None
        placed = self._placed(a)
        errors = validate(a, set(self.colors))
        if errors: self.message.emit(errors[0]); return
        self.selection = a.id
        self.points = []; self.redraw_id = None
        self.edited.emit(placed)
        self.selected.emit(a.id)
        if redrawn: self._apply_mode('select')
        self.update()

    def remove_last_point(self):
        """Step back one vertex of the polygon being drawn, or one smart-polygon click."""
        if self.points: self.points.pop(); self.update()
        elif self.prompts:
            self.prompts.pop()
            if not self.prompts: self.proposal = None
            self.prompted.emit([list(p) for p in self.prompts]); self.update()

    def mouseDoubleClickEvent(self, event):
        if self.mode != 'select' or self.image is None: return
        a = next((deepcopy(x) for x in self.annotations if x.id == self.selection and x.kind == 'polygon'), None)
        if a is None: return
        best = self._nearest_edge(a, event.position())
        if best[0] < EDGE_RADIUS:
            a.geometry.insert(best[1]+1,best[2])
            if not validate(a,set(self.colors)): self.edited.emit([a if b.id==a.id else b for b in self.annotations])
        self.drag = None

    def delete_vertex(self):
        a = next((deepcopy(x) for x in self.annotations if x.id == self.selection and x.kind=='polygon'), None)
        if a is None or self.vertex is None: return
        if not 0 <= self.vertex < len(a.geometry): self.vertex = None; self.update(); return
        if len(a.geometry) <= 3: self.message.emit(tr('A polygon must retain at least three vertices.')); return
        a.geometry.pop(self.vertex)
        errors = validate(a,set(self.colors))
        if errors: self.message.emit(errors[0]); return
        self.vertex = None
        self.edited.emit([a if b.id==a.id else b for b in self.annotations])

    def redraw(self):
        a = next((x for x in self.annotations if x.id == self.selection and x.kind != 'classification'), None)
        if a:
            self.set_mode(a.kind); self.redraw_id = a.id; self.label = a.label
            self.message.emit(tr('Draw the replacement. Escape keeps the original annotation.'))

    def _reset_drawing(self):
        self.points = []; self.drag = None; self.preview = None; self.redraw_id = None
        self.prompts = []; self.proposal = None

    def cancel(self):
        redrawing = self.redraw_id is not None
        self._reset_drawing()
        # Escape during a redraw keeps the original and hands the Select tool back.
        if redrawing: self._apply_mode('select')
        else: self.setCursor(self.mode_cursor())
        self.update()

    def event(self, event):
        # Claim Backspace while a polygon is being drawn, ahead of any window shortcut on it.
        if event.type() == QEvent.ShortcutOverride and event.key() == Qt.Key_Backspace and (self.points or self.prompts):
            event.accept(); return True
        return super().event(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Space:
            if not event.isAutoRepeat():
                self.space = True
                if not self.drag: self.setCursor(Qt.OpenHandCursor)
            event.accept(); return
        if event.key() == Qt.Key_Backspace and (self.points or self.prompts):
            self.remove_last_point(); event.accept(); return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key_Space:
            # X11 sends a release with every auto-repeat while the key is still held.
            if not event.isAutoRepeat():
                self.space = False
                if not self.drag: self.setCursor(self.mode_cursor())
            event.accept(); return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        # The release that would end a gesture may never arrive. Drop the gesture, but keep the
        # vertices of a polygon in progress: losing focus is not a reason to lose the drawing.
        self.space = False
        self.minimap_drag = False
        if self.drag or self.preview is not None:
            self.drag = None; self.preview = None; self.update()
        self.setCursor(self.mode_cursor())
        super().focusOutEvent(event)
