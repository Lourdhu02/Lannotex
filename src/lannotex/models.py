from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QAbstractListModel, QModelIndex, QSize, Qt
from PySide6.QtGui import QColor

from .i18n import N_, tr

STATES = {'new': N_('Unlabeled'), 'done': N_('Labeled'), 'empty': N_('No targets')}


class ImageListModel(QAbstractListModel):
    """Virtual list: at most eight pages of 128 metadata records in memory."""
    def __init__(self, parent=None, thumbnails=None):
        super().__init__(parent)
        self.project = None
        self.search = ''
        self.status = 'all'
        self.total = 0
        self.pages = OrderedDict()
        self.thumbnails = thumbnails
        self.show_thumbnails = thumbnails is not None
        self.waiting = {}
        if thumbnails: thumbnails.ready.connect(self.thumbnail_ready)

    def thumbnail_ready(self, key):
        row = self.waiting.pop(key, None)
        if row is not None and row < self.total: self.dataChanged.emit(self.index(row), self.index(row), [Qt.DecorationRole])

    def set_show_thumbnails(self, on):
        self.show_thumbnails = on and self.thumbnails is not None
        if self.total: self.dataChanged.emit(self.index(0), self.index(self.total-1))

    def refresh(self, project=None, search=None, status=None):
        self.beginResetModel()
        if project is not None: self.project = project
        if search is not None: self.search = search
        if status is not None: self.status = status
        self.pages.clear(); self.waiting.clear()
        self.total = self.project.query(self.search,self.status,count=True) if self.project else 0
        self.endResetModel()

    def detach(self):
        """Forget the project before it is closed, so a late repaint cannot query a closed database."""
        self.beginResetModel()
        self.project = None; self.total = 0; self.pages.clear(); self.waiting.clear()
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()): return 0 if parent.isValid() else self.total

    def record(self, row):
        if not 0 <= row < self.total: return None
        page = row//128
        if page not in self.pages:
            self.pages[page] = self.project.query(self.search,self.status,offset=page*128)
            while len(self.pages)>8: self.pages.popitem(last=False)
        self.pages.move_to_end(page)
        # A save can move an image out of a filtered list before the count is refreshed.
        rows = self.pages[page]
        return rows[row%128] if row%128 < len(rows) else None

    def _filter(self):
        where, args = [], []
        if self.search:
            where.append("path LIKE ? ESCAPE '\\'")
            args.append('%'+self.search.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
        if self.status != 'all': where.append('status=?'); args.append(self.status)
        return ''.join(' AND '+clause for clause in where), args

    def position(self, path):
        """How many listed images sort before `path`: its row if it is listed, else where it would be."""
        if not self.project: return 0
        clause, args = self._filter()
        return self.project.conn.execute('SELECT COUNT(*) FROM images WHERE path<?'+clause, [path,*args]).fetchone()[0]

    def row_of(self, image_id):
        """Row of an image in the current search and filter, or -1 when it is not listed."""
        if not self.project or image_id is None: return -1
        clause, args = self._filter()
        row = self.project.conn.execute('SELECT path FROM images WHERE id=?'+clause, [image_id,*args]).fetchone()
        return self.position(row[0]) if row else -1

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid(): return None
        if role == Qt.SizeHintRole: return QSize(200,58)
        row = self.record(index.row())
        if row is None: return None
        if role == Qt.DisplayRole:
            state = tr(STATES[row['status']]) if row['status'] in STATES else row['status']
            return f"{Path(row['path']).name}\n{state}  ·  {row['width']} × {row['height']}"
        if role == Qt.ToolTipRole: return row['path']
        if role == Qt.DecorationRole and self.show_thumbnails:
            path = self.project.resolve(row['path'])
            if not path.is_file(): return None
            pixmap = self.thumbnails.get(path)
            if pixmap is None: self.waiting[str(path)] = index.row()
            return pixmap
        if role == Qt.ForegroundRole and row['status'] != 'new': return QColor('#888888')
        if role == Qt.UserRole: return dict(row)

    def invalidate(self):
        self.pages.clear()
        if self.total: self.dataChanged.emit(self.index(0),self.index(self.total-1))
