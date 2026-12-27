"""Home, recent projects and intentional pipeline setup, independent of editor logic."""
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .i18n import N_, tr
from .icons import icon, logo

PIPELINES = {
    'classification': (N_('Classification'), N_('Assign classes to whole images. No drawing tools.'), ['classification']),
    'detection': (N_('Object detection'), N_('Locate objects with editable bounding boxes.'), ['box']),
    'segmentation': (N_('Segmentation'), N_('Trace precise regions with polygon vertices.'), ['polygon']),
    'combined': (N_('Combined pipeline'), N_('Classes, bounding boxes and polygons together.'), ['classification','box','polygon']),
}


def label_lines(value):
    """Labels typed one per line: whitespace collapsed, blanks and repeats dropped, order kept."""
    return list(dict.fromkeys(name for name in (' '.join(line.split()) for line in value.splitlines()) if name))


def text(value, role='muted'):
    widget=QLabel(value); widget.setObjectName(role); widget.setWordWrap(True); return widget


def pipeline_card(title,description):
    title,description=tr(title),tr(description)
    card=QPushButton(); card.setObjectName('pipeline')
    card.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred); card.setMinimumWidth(160)
    layout=QVBoxLayout(card); layout.setContentsMargins(18,16,18,16); layout.setSpacing(8)
    for content,role in [(title+'  ↗','cardTitle'),(description,'muted')]:
        item=text(content,role); item.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(item)
    card.setAccessibleName(title); return card


class Home(QWidget):
    create_requested=Signal(str)
    open_requested=Signal()
    continue_requested=Signal(str)
    join_requested=Signal()
    theme_requested=Signal()
    preferences_requested=Signal()

    def __init__(self):
        super().__init__(); self.setObjectName('home')
        shell=QHBoxLayout(self); shell.setContentsMargins(0,0,0,0); shell.setSpacing(0)
        rail=QWidget(); rail.setObjectName('rail'); rail.setFixedWidth(220); nav=QVBoxLayout(rail)
        nav.setContentsMargins(16,28,16,20); nav.setSpacing(8)
        brand=QHBoxLayout(); brand.setSpacing(10); self.logo=QLabel(); self.logo.setPixmap(logo().pixmap(QSize(30,30)))
        brand.addWidget(self.logo); brand.addWidget(text('Lannotex','brand')); brand.addStretch(); nav.addLayout(brand); nav.addSpacing(36)
        self.nav_buttons={}
        def nav_button(key,title,signal):
            b=QPushButton(tr(title)); b.setObjectName('nav'); b.setIconSize(QSize(18,18)); b.clicked.connect(signal); self.nav_buttons[key]=b; return b
        # Slots must not return a value (emit() returns True), so signals are chained or wrapped.
        for key,title,signal in [('plus',N_('New project'),self.create_default),
                                 ('folder-open',N_('Open project'),self.open_requested),('users',N_('Join team'),self.join_requested)]:
            nav.addWidget(nav_button(key,title,signal))
        nav.addStretch(); nav.addWidget(text(tr('YOUR WORKSPACE\nSolo or together. Your data.')))
        nav.addWidget(nav_button('theme',N_('Light / dark'),self.theme_requested))
        nav.addWidget(nav_button('settings',N_('Settings && shortcuts'),self.preferences_requested))
        shell.addWidget(rail)
        scroll=QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.NoFrame)
        page=QWidget(); layout=QVBoxLayout(page); layout.setContentsMargins(52,38,52,28); layout.setSpacing(18)
        layout.addStretch(1); layout.addWidget(text(tr('A little more clarity.\nA lot better data.'),'hero'))
        layout.addWidget(text(tr('Choose your workflow. Pick up where you left off.'),'subtitle')); layout.addSpacing(12)
        grid=QGridLayout(); grid.setSpacing(12)
        for i,(key,(title,description,_)) in enumerate(PIPELINES.items()):
            card=pipeline_card(title,description)
            card.setToolTip(tr(description)); card.clicked.connect(self.creator(key))
            grid.addWidget(card,i//2,i%2)
        layout.addLayout(grid); layout.addSpacing(14)
        row=QHBoxLayout(); row.addWidget(text(tr('Continue working'),'cardTitle')); row.addStretch()
        self.continue_button=QPushButton(tr('Continue  →')); self.continue_button.setObjectName('primary')
        self.continue_button.clicked.connect(self.resume); row.addWidget(self.continue_button)
        b=QPushButton(tr('Open another…')); b.clicked.connect(self.open_requested); row.addWidget(b); layout.addLayout(row)
        self.recents=QListWidget(); self.recents.setMaximumHeight(260)
        self.recents.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff); self.recents.setTextElideMode(Qt.ElideMiddle)
        self.recents.itemDoubleClicked.connect(self.resume_item)
        layout.addWidget(self.recents)
        self.empty=text(tr('No recent projects yet. Create your first project above.')); layout.addWidget(self.empty)
        layout.addStretch(1)
        layout.addWidget(text(tr('Solo projects work offline. Team projects connect only to the host you choose.')))
        scroll.setWidget(page); shell.addWidget(scroll,1)

    def set_icon_color(self, color):
        for key, b in self.nav_buttons.items(): b.setIcon(icon(key, color))

    def refresh(self, recent):
        self.recents.clear()
        for path in recent:
            exists=(Path(path)/'project.sqlite3').is_file()
            name=Path(path).name if exists else tr('{0} · unavailable').format(Path(path).name)
            item=QListWidgetItem(f'{name}\n{path}')
            item.setData(Qt.UserRole,path); self.recents.addItem(item)
        count=self.recents.count()
        if count:
            self.recents.setCurrentRow(0)
            row=self.recents.sizeHintForRow(0) or 44
            self.recents.setFixedHeight(min(260,count*row+2*self.recents.frameWidth()+2))
        # An empty list is an empty box with a border; say why it is empty instead.
        self.recents.setVisible(bool(count))
        self.empty.setVisible(not count)
        self.continue_button.setEnabled(bool(count))

    def resume(self):
        item=self.recents.currentItem()
        if item: self.continue_requested.emit(item.data(Qt.UserRole))

    def resume_item(self, item):
        self.continue_requested.emit(item.data(Qt.UserRole))

    def create_default(self):
        self.create_requested.emit('classification')

    def creator(self, key):
        def request(checked=False):
            self.create_requested.emit(key)
        return request


class CreateProjectDialog(QDialog):
    def __init__(self, pipeline='classification', parent=None):
        super().__init__(parent); self.setWindowTitle(tr('Create a project')); self.resize(680,650)
        layout=QVBoxLayout(self); layout.setContentsMargins(28,24,28,24); layout.setSpacing(12)
        layout.addWidget(text(tr('Make room for your next dataset.'),'cardTitle'))
        self.name=QLineEdit(); self.name.setPlaceholderText(tr('Project name')); layout.addWidget(self.name)
        location=QHBoxLayout(); self.location=QLineEdit(); self.location.setPlaceholderText(tr('Parent folder for the project'))
        location.addWidget(self.location); browse=QPushButton(tr('Browse…')); browse.clicked.connect(self.browse); location.addWidget(browse); layout.addLayout(location)
        self.pipelines=QButtonGroup(self); self.pipelines.setExclusive(True); grid=QGridLayout()
        self.buttons={}
        for i,(key,(title,description,_)) in enumerate(PIPELINES.items()):
            b=pipeline_card(title,description); b.setCheckable(True)
            self.pipelines.addButton(b); self.buttons[key]=b; grid.addWidget(b,i//2,i%2)
        self.buttons[pipeline].setChecked(True); layout.addLayout(grid)
        self.mode=QComboBox(); self.mode.addItem(tr('Solo · just me'),'solo'); self.mode.addItem(tr('Team · simultaneous reviewers on different computers'),'team')
        layout.addWidget(text(tr('Who is working on this project?'))); layout.addWidget(self.mode)
        self.classes=QTextEdit(); self.classes.setPlaceholderText(tr('Classes / object labels, one per line\nYou can also add them later.')); self.classes.setMaximumHeight(100); layout.addWidget(self.classes)
        layout.addWidget(text(tr('Team mode uses this computer as the project host. You control who can connect.')))
        buttons=QDialogButtonBox(QDialogButtonBox.Cancel); create=buttons.addButton(tr('Create project'),QDialogButtonBox.AcceptRole)
        create.setObjectName('primary'); buttons.accepted.connect(self.validate); buttons.rejected.connect(self.reject); layout.addWidget(buttons)

    def browse(self):
        path=QFileDialog.getExistingDirectory(self,tr('Choose parent folder'))
        if path: self.location.setText(path)

    def validate(self):
        name=self.name.text().strip()
        if not name or name in ('.','..') or any(c in name for c in '<>:"/\\|?*') or name.endswith(('.', ' ')):
            QMessageBox.warning(self,tr('Project name'),tr('Enter a valid folder name.')); return
        if not Path(self.location.text()).is_dir() or not self.location.text().strip():
            QMessageBox.warning(self,tr('Project location'),tr('Choose an existing parent folder.')); return
        if self.folder.exists() and any(self.folder.iterdir()):
            QMessageBox.warning(self,tr('Folder already exists'),tr('Choose a new name; this folder is not empty.')); return
        if any(len(s)>120 for s in self.labels):
            QMessageBox.warning(self,tr('Labels'),tr('Use labels of 1–120 characters.')); return
        self.accept()

    @property
    def labels(self): return label_lines(self.classes.toPlainText())

    @property
    def folder(self): return Path(self.location.text())/self.name.text().strip()

    @property
    def pipeline(self): return next(key for key,b in self.buttons.items() if b.isChecked())
