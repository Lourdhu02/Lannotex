"""Lannotex Desktop: local project orchestration and native Qt workspace."""
from __future__ import annotations

import json
import os
import sys
import uuid
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QEvent, QModelIndex, QSettings, QSignalBlocker, QSize, Qt, QThreadPool, QTimer, Slot
from PySide6.QtGui import QAction, QColor, QImage, QKeySequence
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import __version__, assist
from .canvas import Canvas
from .domain import Annotation, Document, validate_all
from .exporters import EXPORT_FORMATS, analyze, export_project
from .home import PIPELINES, CreateProjectDialog, Home, label_lines
from .i18n import LANGUAGES, N_, tr
from .i18n import install as install_translations
from .icons import icon, logo
from .importers import import_annotations
from .models import ImageListModel
from .palette import CommandPalette, menu_commands
from .storage import ConflictError, Project, atomic_text
from .team import TeamClient, TeamServer, add_member, resolve_conflict, sync_replica
from .theme import apply_theme
from .thumbnails import Thumbnails
from .tiles import Pyramid
from .tiles import cache_dir as tile_cache_dir
from .tiles import prune as prune_tiles
from .widgets import Section, fit_list
from .workers import FORMATS, ImageLoader, Job, import_images, repair_tiff_sizes, stored_size

COLORS = ['#37b8a5','#70a8f5','#d5a85a','#bf8bef','#ed8ca4','#74c9db','#9fbd68']
DRAFT_DEBOUNCE_MS = 250
IMAGE_FILTER = 'Images (' + ' '.join('*'+suffix for suffix in sorted(FORMATS)) + ')'
TASK_TITLES = {'box':N_('DETECTION'),'polygon':N_('SEGMENTATION'),'classification':N_('CLASSIFICATION')}
KIND_NAMES = {'box':N_('Box'),'polygon':N_('Polygon'),'classification':N_('Class')}
JOB_NAMES = {'import':N_('Import'),'annotations':N_('Annotation import'),'export':N_('Export'),'analysis':N_('Analysis'),
             'backup':N_('Backup'),'join':N_('Connecting'),'download':N_('Download'),'resolve':N_('Conflict resolution')}
# Controls whose tooltip repeats a shortcut: (attribute, binding key, tooltip text).
KEYED_TOOLTIPS = [('undo_button','undo',N_('Undo')),('redo_button','redo',N_('Redo')),('fit_button','fit',N_('Fit image')),
                  ('prev_button','previous',N_('Previous image')),('next_image_button','next',N_('Next image')),
                  ('import_button','import',N_('Import a folder of images'))]
_PRUNED = False
DEFAULT_KEYS = {'save':'Ctrl+S','save_next':'Ctrl+Return','previous':'Alt+Left','next':'Alt+Right',
                'undo':'Ctrl+Z','redo':'Ctrl+Shift+Z','delete':'Del','cancel':'Esc','finish':'Return',
                'fit':'F','select':'V','box':'B','polygon':'P','duplicate':'Ctrl+D','redraw':'R',
                'vertex':'Shift+Del','focus':'Ctrl+Shift+F','open':'Ctrl+O','import':'Ctrl+I',
                'zoom_in':'Ctrl+=','zoom_out':'Ctrl+-','actual':'Ctrl+1','minimap':'M','grid':'G','palette':'Ctrl+K','smart':'S'}


def button(text, callback, primary=False):
    widget = QPushButton(text)
    if primary: widget.setObjectName('primary')
    widget.clicked.connect(callback)
    return widget


def label(text, style='muted'):
    widget = QLabel(text); widget.setObjectName(style); return widget


class Main(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f'Lannotex Desktop · {__version__}')
        self.resize(1440,940); self.setMinimumSize(900,620)
        # Explicit INI format: the (org, app) constructor ignores setDefaultFormat/setPath, so tests couldn't isolate it.
        self.settings = QSettings(QSettings.IniFormat, QSettings.UserScope, 'Lannotex', 'Desktop')
        self.bindings = dict(DEFAULT_KEYS)
        stored = self.settings.value('keys', {})
        if isinstance(stored, dict): self.bindings.update(stored)
        self.dark = self.settings.value('dark',False,type=bool)
        apply_theme(QApplication.instance(),self.dark)
        self.project = None; self.current = None; self.document = Document()
        self.dirty = False; self.loading = False; self.guard = False; self.token = 0
        self.job = None; self.job_kind = ''; self.focus_mode = False; self.closing = False; self.resolving = False
        self.pool = QThreadPool(self); self.pool.setMaxThreadCount(1)
        self.loader = ImageLoader(self)
        self.thumbnails = Thumbnails(self); self.thumbnails.prune_later()
        self.loader.ready.connect(self.image_ready); self.loader.failed.connect(self.image_failed)
        self.tile_pool = QThreadPool(self); self.tile_pool.setMaxThreadCount(1); self.tile_job = None
        # Smart polygon: one model, a few cached image embeddings, one background encode at a time.
        self.assist_pool = QThreadPool(self); self.assist_pool.setMaxThreadCount(1)
        self.assist_predictor = None; self.assist_model = None; self.assist_cache = OrderedDict()
        self.assist_job = None; self.assist_again = False; self.assist_pending = None
        self.tile_cache_root = tile_cache_dir()
        global _PRUNED
        if not _PRUNED:
            # Housekeeping, once per process and behind any real work on this pool.
            _PRUNED = True
            self.tile_pool.start(Job(lambda cancel,progress: prune_tiles(self.tile_cache_root)), -1)
        self.timer = QTimer(self); self.timer.setSingleShot(True); self.timer.timeout.connect(self.autosave)
        self.filter_timer = QTimer(self); self.filter_timer.setSingleShot(True); self.filter_timer.timeout.connect(self.filter_images)
        self.draft_timer = QTimer(self); self.draft_timer.setSingleShot(True); self.draft_timer.timeout.connect(self.flush_draft)
        self.actions = {}; self._build_ui(); self._build_menus()
        self.workspace=self.takeCentralWidget(); self.workspace.setObjectName('workspace')
        self.home=Home(); self.pages=QStackedWidget(); self.pages.addWidget(self.home); self.pages.addWidget(self.workspace)
        self.setCentralWidget(self.pages)
        self.home.create_requested.connect(self.new_project); self.home.open_requested.connect(self.open_project)
        self.home.continue_requested.connect(self.open_recent); self.home.theme_requested.connect(self.toggle_theme)
        self.home.preferences_requested.connect(self.preferences); self.home.join_requested.connect(self.join_team)
        self.home.refresh(self.settings.value('recent_projects',[],type=list))
        self.host=None; self.team_client=None; self.team_token=''; self.sync_job=None; self.pending_team=None; self.current_revision=None
        self.sync_timer=QTimer(self); self.sync_timer.setInterval(4000); self.sync_timer.timeout.connect(self.sync_team)
        QApplication.instance().installEventFilter(self)
        geometry = self.settings.value('geometry')
        if geometry: self.restoreGeometry(geometry)
        layout = self.settings.value('layout')
        if layout: self.dock_host.restoreState(layout)
        self.set_save_state(tr('No project')); self.refresh_controls(); self.apply_icons()

    def apply_icons(self):
        palette=QApplication.palette(); color=palette.text().color().name(); on_accent=palette.highlightedText().color().name()
        for widget,name in [(self.home_button,'home'),(self.new_button,'plus'),(self.open_button,'folder-open'),(self.team_button,'users'),
                            (self.theme_button,'theme'),(self.analysis_button,'chart'),(self.import_button,'folder-plus'),(self.files_button,'file-plus'),
                            (self.undo_button,'undo'),(self.redo_button,'redo'),(self.fit_button,'fit'),(self.prev_button,'prev'),
                            (self.next_image_button,'next'),(self.save_button,'save'),(self.add_label_button,'plus')]:
            widget.setIcon(icon(name,color)); widget.setIconSize(QSize(18,18))
        self.export_button.setIcon(icon('export',on_accent)); self.export_button.setIconSize(QSize(18,18))
        for mode,tool in self.tool_buttons.items():
            tool.setIcon(icon(mode,color)); tool.setIconSize(QSize(18,18)); tool.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.home.set_icon_color(color)
        self.setWindowIcon(logo())

    def _build_ui(self):
        root = QWidget(); outer = QVBoxLayout(root); outer.setContentsMargins(0,0,0,0); outer.setSpacing(0)
        header=QFrame(); header.setObjectName('header'); bar=QHBoxLayout(header); bar.setContentsMargins(20,14,20,14)
        self.home_button=button(tr('Home'),self.go_home); bar.addWidget(self.home_button)
        brand=QVBoxLayout(); brand.setSpacing(1); brand.addWidget(label('Lannotex','brand')); self.pipeline_title=label(tr('ANNOTATION WORKSPACE')); brand.addWidget(self.pipeline_title)
        bar.addLayout(brand); bar.addSpacing(28)
        self.project_title=label(tr('No project open')); bar.addWidget(self.project_title,1)
        self.new_button=button(tr('New project'),self.new_project); bar.addWidget(self.new_button)
        self.open_button=button(tr('Open'),self.open_project); bar.addWidget(self.open_button)
        self.team_button=button(tr('Team'),self.team_dialog); bar.addWidget(self.team_button)
        self.sync_button=button(tr('Sync'),self.sync_team); bar.addWidget(self.sync_button); self.sync_button.hide()
        self.theme_button=button('',self.toggle_theme); self.theme_button.setToolTip(tr('Light / dark theme')); self.theme_button.setAccessibleName(tr('Toggle theme')); bar.addWidget(self.theme_button)
        self.analysis_button=button(tr('Analysis'),self.show_analysis); bar.addWidget(self.analysis_button)
        self.export_button=button(tr('Export'),self.export_dialog,True); bar.addWidget(self.export_button)
        outer.addWidget(header)
        # Inner main window so panels dock, tab, float and persist within the workspace page only.
        self.dock_host=QMainWindow(); self.dock_host.setWindowFlags(Qt.Widget); self.dock_host.setObjectName('dockHost')
        self.dock_host.setDockOptions(QMainWindow.AnimatedDocks|QMainWindow.AllowTabbedDocks|QMainWindow.AllowNestedDocks)
        # Tabs belong above their panel: at the bottom they read as a status bar and get missed.
        self.dock_host.setTabPosition(Qt.AllDockWidgetAreas,QTabWidget.North)
        self.left=QFrame(); self.left.setObjectName('panel'); left=QVBoxLayout(self.left); left.setContentsMargins(12,10,12,10)
        self.dataset_count=label(tr('0 images')); left.addWidget(self.dataset_count)
        row=QHBoxLayout(); self.import_button=button(tr('Folder'),self.import_folder); self.import_button.setToolTip(tr('Import a folder of images (Ctrl+I)')); row.addWidget(self.import_button)
        self.files_button=button(tr('Files'),self.import_files); self.files_button.setToolTip(tr('Import image files')); row.addWidget(self.files_button); left.addLayout(row)
        self.search=QLineEdit(); self.search.setPlaceholderText(tr('Search image names…')); self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda:self.filter_timer.start(180)); left.addWidget(self.search)
        self.filter=QComboBox()
        for text,data in [(N_('All images'),'all'),(N_('Unlabeled'),'new'),(N_('Labeled'),'done'),(N_('No targets'),'empty')]: self.filter.addItem(tr(text),data)
        self.filter.currentIndexChanged.connect(self.filter_images); left.addWidget(self.filter)
        self.model=ImageListModel(self,self.thumbnails); self.images=QListView(); self.images.setModel(self.model)
        self.images.setIconSize(QSize(56,42)); self.model.set_show_thumbnails(self.settings.value('thumbnails',True,type=bool))
        self.images.setUniformItemSizes(True); self.images.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.images.setAccessibleName(tr('Project images')); self.images.selectionModel().currentChanged.connect(self.select_index)
        left.addWidget(self.images,1)
        self.left_hint=label(tr('Images stay on your disk. Nothing is uploaded.')); self.left_hint.setWordWrap(True)
        left.addWidget(self.left_hint)
        self.left.setMinimumWidth(240)
        center=QWidget(); middle=QVBoxLayout(center); middle.setContentsMargins(8,0,8,0); middle.setSpacing(8)
        top=QHBoxLayout(); self.image_title=label(tr('Annotation studio'),'section'); top.addWidget(self.image_title,1)
        self.save_badge=label(tr('No project'),'save'); top.addWidget(self.save_badge); middle.addLayout(top)
        tools=QHBoxLayout(); self.tool_buttons={}
        for text,mode,key in [(N_('Select'),'select','V'),(N_('Box'),'box','B'),(N_('Polygon'),'polygon','P'),(N_('Smart'),'smart','S')]:
            text=tr(text); tool=QToolButton(); tool.setText(f'{text}  {key}'); tool.setCheckable(True); tool.setToolTip(tr('{0} tool ({1})').format(text, key)); tool.setProperty('caption',text)
            tool.clicked.connect(lambda checked=False,m=mode:self.set_tool(m)); tools.addWidget(tool); self.tool_buttons[mode]=tool
        self.tool_buttons['select'].setChecked(True)
        tools.addStretch(); self.undo_button=button('',self.undo); self.undo_button.setToolTip(tr('Undo (Ctrl+Z)')); self.undo_button.setAccessibleName(tr('Undo')); tools.addWidget(self.undo_button)
        self.redo_button=button('',self.redo); self.redo_button.setToolTip(tr('Redo (Ctrl+Shift+Z)')); self.redo_button.setAccessibleName(tr('Redo')); tools.addWidget(self.redo_button)
        self.zoom_button=QToolButton(); self.zoom_button.setText('100%'); self.zoom_button.setPopupMode(QToolButton.InstantPopup)
        self.zoom_button.setToolTip(tr('Zoom level')); self.zoom_button.setAccessibleName(tr('Zoom level'))
        zooms=QMenu(self.zoom_button)
        for percent in (25,50,100,200,400,800):
            zooms.addAction(f'{percent}%',lambda p=percent:self.canvas.set_source_scale(p/100))
        zooms.addSeparator(); zooms.addAction(tr('Fit image'),lambda:self.canvas.fit())
        self.zoom_button.setMenu(zooms); tools.addWidget(self.zoom_button)
        self.fit_button=button(tr('Fit'),lambda:self.canvas.fit()); self.fit_button.setToolTip(tr('Fit image (F)')); tools.addWidget(self.fit_button)
        middle.addLayout(tools)
        self.canvas=Canvas(); self.canvas.edited.connect(self.commit); self.canvas.selected.connect(self.selection_changed)
        self.canvas.message.connect(self.notice); self.canvas.zoomed.connect(self.zoom_changed)
        self.canvas.tiles_wanted.connect(self.request_tiles); self.canvas.mode_changed.connect(self.show_tool)
        self.canvas.prompted.connect(self.smart_prompted)
        self.canvas.show_minimap=self.settings.value('minimap',True,type=bool); self.canvas.show_grid=self.settings.value('pixel_grid',True,type=bool)
        middle.addWidget(self.canvas,1)
        footer=QHBoxLayout(); self.prev_button=button('',lambda:self.navigate(-1)); self.prev_button.setToolTip(tr('Previous image (Alt+Left)'))
        self.prev_button.setAccessibleName(tr('Previous image')); footer.addWidget(self.prev_button)
        self.position=label('— / —'); footer.addWidget(self.position)
        self.next_image_button=button('',lambda:self.navigate(1)); self.next_image_button.setToolTip(tr('Next image (Alt+Right)'))
        self.next_image_button.setAccessibleName(tr('Next image')); footer.addWidget(self.next_image_button)
        footer.addStretch(); self.save_button=button(tr('Save'),self.save_now); footer.addWidget(self.save_button)
        self.next_button=button(tr('Save && next→'),self.save_next,True); footer.addWidget(self.next_button); middle.addLayout(footer)
        self.dock_host.setCentralWidget(center)
        self.right=QScrollArea(); self.right.setWidgetResizable(True); self.right.setMinimumWidth(260)
        self.right.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inspector=QWidget(); form=QVBoxLayout(inspector); form.setContentsMargins(14,12,14,14); form.setSpacing(10)
        self.label_section=Section(tr('Labels')); form.addWidget(self.label_section)
        labelbar=QHBoxLayout(); self.label_combo=QComboBox(); self.label_combo.setMinimumWidth(100)
        self.label_combo.setToolTip(tr('The label applied to new shapes. Press 1–9 to switch.'))
        self.label_combo.currentTextChanged.connect(self.label_changed); labelbar.addWidget(self.label_combo,1)
        self.add_label_button=button('',self.add_label); self.add_label_button.setToolTip(tr('Add a label')); self.add_label_button.setAccessibleName(tr('Add label'))
        labelbar.addWidget(self.add_label_button)
        self.label_menu_button=QToolButton(); self.label_menu_button.setText('⋯'); self.label_menu_button.setObjectName('iconOnly')
        self.label_menu_button.setToolTip(tr('Rename or remove this label'))
        self.label_menu_button.setAccessibleName(tr('Label actions')); self.label_menu_button.setPopupMode(QToolButton.InstantPopup)
        menu=QMenu(self.label_menu_button)
        self.rename_button=menu.addAction(tr('Rename label…')); self.rename_button.triggered.connect(self.rename_label)
        self.remove_label_button=menu.addAction(tr('Remove label')); self.remove_label_button.triggered.connect(self.remove_label)
        self.label_menu_button.setMenu(menu); labelbar.addWidget(self.label_menu_button)
        self.label_section.add(labelbar)

        self.class_section=Section(tr('Image classes')); form.addWidget(self.class_section)
        self.classes=QListWidget(); self.classes.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.classes.itemChanged.connect(self.class_changed)
        self.classes.currentItemChanged.connect(self.class_focused)
        self.class_section.add(self.classes)
        # Outside the class section: detection and segmentation projects need it too.
        self.negative=QCheckBox(tr('No target objects in this image')); self.negative.toggled.connect(self.negative_changed)
        form.addWidget(self.negative)

        self.object_section=Section(tr('Objects')); form.addWidget(self.object_section)
        self.annotation_list=QListWidget(); self.annotation_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.annotation_list.currentItemChanged.connect(self.annotation_selected)
        self.object_section.add(self.annotation_list)
        self.selection_info=label(tr('Select an object to edit it.')); self.selection_info.setWordWrap(True)
        self.object_section.add(self.selection_info)
        self.geometry_widget=QWidget(); grid=QGridLayout(self.geometry_widget); grid.setContentsMargins(0,0,0,0); self.coordinates=[]
        for i,name in enumerate([tr('Left %'),tr('Top %'),tr('Right %'),tr('Bottom %')]):
            box=QDoubleSpinBox(); box.setRange(0,100); box.setDecimals(3); box.setSingleStep(.1)
            grid.addWidget(label(name),i//2*2,i%2); grid.addWidget(box,i//2*2+1,i%2)
            box.editingFinished.connect(self.geometry_changed); self.coordinates.append(box)
        self.object_section.add(self.geometry_widget); self.geometry_widget.hide()
        editrow=QHBoxLayout(); self.duplicate_button=button(tr('Duplicate'),self.duplicate); editrow.addWidget(self.duplicate_button)
        self.redraw_button=button(tr('Redraw'),lambda:self.canvas.redraw()); editrow.addWidget(self.redraw_button)
        self.object_section.add(editrow)
        self.delete_button=button(tr('Delete selected'),self.delete_selected); self.delete_button.setObjectName('danger')
        self.object_section.add(self.delete_button)
        self.clear_button=button(tr('Clear image annotations'),self.clear_annotations); self.object_section.add(self.clear_button)

        # Display settings live in the same column, folded away, rather than in a tab that
        # repeats its own title and hides whatever is not in front.
        self.view_section=Section(tr('Display')); self.view_section.set_open(False); form.addWidget(self.view_section)
        self.view_panel=QWidget(); vp=QVBoxLayout(self.view_panel); vp.setContentsMargins(0,0,0,0); vp.setSpacing(4)
        self.view_section.add(self.view_panel)
        form.addStretch()
        self.right.setWidget(inspector)
        vp.addWidget(label(tr('Annotation overlay'),'section')); self.opacity=QSlider(Qt.Horizontal); self.opacity.setRange(0,70)
        self.opacity.setValue(self.settings.value('opacity',15,type=int)); self.canvas.opacity=self.opacity.value()/100
        self.opacity.setAccessibleName(tr('Overlay opacity')); self.opacity.setToolTip(tr('How solid annotation fills look'))
        self.opacity.valueChanged.connect(self.opacity_changed); vp.addWidget(self.opacity); vp.addSpacing(10)
        vp.addWidget(label(tr('Image adjustments'),'section'))
        self.adjust_sliders={}
        for key,title,low,high,default in [('brightness',tr('Brightness'),-100,100,0),('contrast',tr('Contrast'),-100,100,0),('gamma',tr('Gamma'),20,300,100)]:
            row=QHBoxLayout(); row.addWidget(label(title)); row.addStretch(); value=label(''); row.addWidget(value); vp.addLayout(row)
            slider=QSlider(Qt.Horizontal); slider.setRange(low,high); slider.setValue(default); slider.setAccessibleName(title)
            slider.valueChanged.connect(self.adjustments_changed); vp.addWidget(slider); self.adjust_sliders[key]=(slider,value,default)
        vp.addWidget(button(tr('Reset adjustments'),self.reset_adjustments)); vp.addSpacing(8)
        self.minimap_check=QCheckBox(tr('Minimap when zoomed in')); self.minimap_check.setChecked(self.canvas.show_minimap)
        self.minimap_check.toggled.connect(self.minimap_checked); vp.addWidget(self.minimap_check)
        self.grid_check=QCheckBox(tr('Pixel grid from 1200%')); self.grid_check.setChecked(self.canvas.show_grid)
        self.grid_check.toggled.connect(self.grid_checked); vp.addWidget(self.grid_check)
        vp.addStretch(); self.adjustments_changed()
        self.docks={}
        for key,title,widget,area in [('dataset',tr('Dataset'),self.left,Qt.LeftDockWidgetArea),
                                      ('inspector',tr('Inspector'),self.right,Qt.RightDockWidgetArea)]:
            dock=QDockWidget(title,self.dock_host); dock.setObjectName(f'dock-{key}'); dock.setWidget(widget)
            dock.setFeatures(QDockWidget.DockWidgetMovable|QDockWidget.DockWidgetFloatable|QDockWidget.DockWidgetClosable)
            self.dock_host.addDockWidget(area,dock); self.docks[key]=dock
        self.dock_host.resizeDocks([self.docks['dataset'],self.docks['inspector']],[280,320],Qt.Horizontal)
        self.default_layout=self.dock_host.saveState()
        wrap=QWidget(); layout=QVBoxLayout(wrap); layout.setContentsMargins(8,8,8,8); layout.addWidget(self.dock_host)
        outer.addWidget(wrap,1); self.setCentralWidget(root)
        self.status=label(tr('Ready · local-only workspace')); self.statusBar().addWidget(self.status,1)
        self.progress=QProgressBar(); self.progress.setMaximumWidth(180); self.progress.hide(); self.statusBar().addPermanentWidget(self.progress)
        self.cancel_button=button(tr('Cancel job'),self.cancel_job); self.cancel_button.hide(); self.statusBar().addPermanentWidget(self.cancel_button)

    def _build_menus(self):
        def add(menu,text,slot,key=None):
            action=QAction(text,self); action.triggered.connect(slot); menu.addAction(action)
            if key: self.actions[key]=(action,text,slot)
            return action
        file=self.menuBar().addMenu(tr('Project'))
        add(file,tr('New project…'),self.new_project); add(file,tr('Open project…'),self.open_project,'open')
        add(file,tr('Import image folder…'),self.import_folder,'import'); add(file,tr('Import image files…'),self.import_files)
        add(file,tr('Import annotations…'),self.import_annotation_dialog)
        add(file,tr('Import dataset folder…'),lambda:self.import_annotation_dialog(folder=True)); file.addSeparator()
        add(file,tr('Save'),self.save_now,'save'); add(file,tr('Save && next'),self.save_next,'save_next')
        add(file,tr('Export…'),self.export_dialog); add(file,tr('Backup project…'),self.backup_dialog)
        add(file,tr('Restore backup…'),self.restore_dialog); add(file,tr('Relink current image…'),self.relink_dialog)
        add(file,tr('Project tasks…'),self.task_settings)
        edit=self.menuBar().addMenu(tr('Edit'))
        for key,text,slot in [('undo',N_('Undo'),self.undo),('redo',N_('Redo'),self.redo),('duplicate',N_('Duplicate'),self.duplicate),
                              ('delete',N_('Delete annotation'),self.delete_selected),('redraw',N_('Redraw'),self.canvas.redraw),
                              ('vertex',N_('Delete polygon vertex'),self.canvas.delete_vertex),('cancel',N_('Cancel drawing'),self.canvas.cancel),
                              ('finish',N_('Finish polygon'),self.canvas.finish_polygon)]: add(edit,tr(text),slot,key)
        view=self.menuBar().addMenu(tr('View'))
        add(view,tr('Command palette…'),self.open_palette,'palette'); view.addSeparator()
        add(view,tr('Fit image'),self.canvas.fit,'fit'); add(view,tr('Actual pixels (100%)'),self.canvas.actual_pixels,'actual')
        add(view,tr('Zoom in'),lambda:self.canvas.zoom_by(1.25),'zoom_in'); add(view,tr('Zoom out'),lambda:self.canvas.zoom_by(1/1.25),'zoom_out')
        add(view,tr('Show minimap'),self.toggle_minimap,'minimap'); add(view,tr('Show pixel grid'),self.toggle_grid,'grid')
        add(view,tr('Reset image adjustments'),self.reset_adjustments)
        add(view,tr('Show thumbnails in image list'),self.toggle_thumbnails); view.addSeparator()
        panels=view.addMenu(tr('Panels'))
        for dock in self.docks.values(): panels.addAction(dock.toggleViewAction())
        panels.addSeparator()
        add(panels,tr('Default layout'),lambda:self.apply_layout('default'))
        add(panels,tr('All panels on the right'),lambda:self.apply_layout('right'))
        add(view,tr('Focus mode'),self.toggle_focus,'focus')
        add(view,tr('Toggle light / dark'),self.toggle_theme); add(view,tr('Analysis'),self.show_analysis)
        add(view,tr('Previous image'),lambda:self.navigate(-1),'previous'); add(view,tr('Next image'),lambda:self.navigate(1),'next')
        for mode,text in (('select',N_('Select tool')),('box',N_('Box tool')),('polygon',N_('Polygon tool')),('smart',N_('Smart polygon tool'))): add(view,tr(text),lambda checked=False,m=mode:self.set_tool(m),mode)
        helpmenu=self.menuBar().addMenu(tr('Help')); add(helpmenu,tr('Keyboard && preferences'),self.preferences)
        add(helpmenu,tr('About Lannotex'),self.about)
        self.update_action_labels()

    def about(self):
        QMessageBox.information(self,tr('Lannotex Desktop'),tr('Lannotex Desktop {0}\nLocal image annotation. No login, telemetry or uploads.\n\nDisplay previews are capped at 2560 px. Geometry uses original dimensions.').format(__version__))

    def update_action_labels(self):
        for key,(action,text,_) in self.actions.items(): action.setText(text+'\t'+self.bindings.get(key,''))
        # Buttons repeat their shortcut, so a remapped key has to reach them as well.
        for mode,tool in self.tool_buttons.items():
            caption=tool.property('caption'); key=self.bindings.get(mode,'')
            tool.setText(f'{caption}  {key}' if key else caption); tool.setToolTip(tr('{0} tool ({1})').format(caption, key) if key else tr('{0} tool').format(caption))
        for name,key,text in KEYED_TOOLTIPS:
            text=tr(text); binding=self.bindings.get(key,''); getattr(self,name).setToolTip(f'{text} ({binding})' if binding else text)

    def eventFilter(self, obj, event):
        if event.type()!=QEvent.KeyPress or QApplication.activeWindow()!=self: return super().eventFilter(obj,event)
        if hasattr(self,'pages') and self.pages.currentWidget()==self.home: return super().eventFilter(obj,event)
        seq=QKeySequence(event.key() | event.modifiers().value).toString()
        typing=isinstance(QApplication.focusWidget(),(QLineEdit,QTextEdit,QAbstractSpinBox,QComboBox,QKeySequenceEdit))
        for key,binding in self.bindings.items():
            if seq != QKeySequence(binding).toString(): continue
            if typing and key not in ('save','save_next'): return False
            if key in self.actions:
                self.actions[key][2](); return True
        if not typing and Qt.Key_1<=event.key()<=Qt.Key_9 and event.modifiers() in (Qt.NoModifier,Qt.KeypadModifier):
            if self.pick_label(event.key()-Qt.Key_1): return True
        if not typing and event.key() in (Qt.Key_Left,Qt.Key_Right,Qt.Key_Up,Qt.Key_Down) and event.modifiers() in (Qt.NoModifier,Qt.ShiftModifier):
            # Only take the arrows when there is a shape to nudge, and never from a slider or a
            # list that needs them, or the keyboard cannot drive the rest of the window.
            focus=QApplication.focusWidget()
            if self.canvas.selection and not isinstance(focus,QSlider) and focus not in (self.images,self.classes):
                self.nudge(event.key(), .01 if event.modifiers()==Qt.ShiftModifier else .001); return True
        return super().eventFilter(obj,event)

    def notice(self, message): self.status.setText(message)

    def fail(self, title, error):
        self.notice(f'{title}: {error}')
        QMessageBox.warning(self,title,str(error))

    def set_save_state(self, text):
        self.save_badge.setText(text)
        self.setWindowTitle(f"{'● ' if self.dirty else ''}Lannotex Desktop · {self.project.root.name if self.project else __version__}")

    def refresh_controls(self):
        opened=self.project is not None; ready=opened and self.current is not None and not self.loading and self.canvas.image is not None
        for b in (self.import_button,self.files_button,self.analysis_button,self.export_button,self.add_label_button): b.setEnabled(opened and self.job is None)
        remote=bool(self.project.setting('team_remote')) if opened else False
        self.left_hint.setText(tr('Local cache, shared with your chosen team host.') if remote else tr('Images stay on your disk. Nothing is uploaded.'))
        self.team_button.setEnabled(opened); self.sync_button.setVisible(remote)
        for b in (self.import_button,self.files_button,self.add_label_button,self.rename_button,self.remove_label_button):
            b.setEnabled(opened and self.job is None and not remote)
        self.label_combo.setEnabled(not remote or ready)
        for b in (self.save_button,self.next_button,self.negative,self.classes,self.annotation_list): b.setEnabled(ready)
        tasks=self.project.setting('tasks',['box','polygon','classification']) if opened else []
        objects=bool(set(tasks)&{'box','polygon'})
        for mode,b in self.tool_buttons.items():
            needs='polygon' if mode=='smart' else mode
            b.setEnabled(ready and (mode=='select' or needs in tasks)); b.setVisible(objects if mode=='select' else needs in tasks)
        self.pipeline_title.setText(' / '.join(tr(TASK_TITLES[t]) for t in tasks if t in TASK_TITLES) if opened else tr('ANNOTATION WORKSPACE'))
        self.class_section.setVisible('classification' in tasks)
        self.object_section.setVisible(objects)
        classification_only=tasks==['classification']
        # A classification project has no drawing label, but still needs to add, rename and remove classes.
        self.label_section.setVisible(objects or classification_only)
        self.label_section.set_title(tr('Edit classes') if classification_only else tr('Labels'))
        self.class_section.set_title(tr('Classes') if classification_only else tr('Image classes'))
        self.add_label_button.setToolTip(tr('Add a class') if classification_only else tr('Add a label'))
        self.label_menu_button.setToolTip(tr('Rename or remove the highlighted class') if classification_only else tr('Rename or remove this label'))
        self.rename_button.setText(tr('Rename class…') if classification_only else tr('Rename label…'))
        self.remove_label_button.setText(tr('Remove class') if classification_only else tr('Remove label'))
        # No drawing label to choose here; Rename and Remove follow the class highlighted in the list.
        self.label_combo.setVisible(not classification_only)
        self.negative.setVisible(opened)
        self.negative.setText(tr('None of these classes apply') if classification_only else tr('No target objects in this image'))
        if classification_only: self.geometry_widget.hide()
        self.classes.setEnabled(ready and 'classification' in tasks)
        self.undo_button.setEnabled(ready and bool(self.document.undo_stack)); self.redo_button.setEnabled(ready and bool(self.document.redo_stack))
        selected=ready and self.canvas.selection is not None
        for b in (self.duplicate_button,self.redraw_button,self.delete_button): b.setEnabled(selected)

    def new_project(self,pipeline='classification'):
        if not isinstance(pipeline,str): pipeline='classification'
        if self.job or not self.save(): return
        dialog=CreateProjectDialog(pipeline,self)
        if dialog.exec()!=QDialog.Accepted: return
        try:
            project=Project(dialog.folder)
            project.set_setting('tasks',PIPELINES[dialog.pipeline][2]); project.set_setting('pipeline',dialog.pipeline)
            project.set_setting('mode',dialog.mode.currentData()); project.set_setting('name',dialog.name.text().strip())
            for i,name in enumerate(label_lines(dialog.classes.toPlainText())): project.add_label(name,COLORS[i%len(COLORS)])
            project.close()
        except Exception as error: self.fail(tr('Could not create project'),error); return
        if self.load_project(dialog.folder) and dialog.mode.currentData()=='team': self.team_dialog()

    def open_project(self):
        folder=QFileDialog.getExistingDirectory(self,tr('Open project folder'),self.settings.value('last_project',''))
        if folder: self.load_project(folder)

    def open_recent(self, folder):
        self.load_project(folder)

    def load_project(self, folder, create=False, client=None):
        if self.sync_job: self.notice(tr('Wait for the current team sync before switching.')); return False
        if self.host and Path(folder).resolve()!=self.project.root:
            self.notice(tr('Stop hosting from Team before switching projects.')); return False
        if self.job: self.notice(tr('Finish or cancel the background job before switching projects.')); return False
        if not self.save(): return False
        try: next_project=Project(folder,create=create)
        except Exception as error: self.fail(tr('Cannot open project'),error); return False
        try: repaired=repair_tiff_sizes(next_project)
        except Exception: repaired=0  # a read-only or busy project still opens
        self.timer.stop(); self.token+=1
        self.sync_timer.stop(); self.team_client=client; self.team_token=''
        if self.project: self.project.close()
        self.project=next_project; self.current=None; self.document=Document(); self.dirty=False; self.loading=False
        self.canvas.set_image(None); self.canvas.set_annotations([])
        # Nothing from the previous project may linger: not its tool, its image name or its position.
        self.canvas.cancel(); self.canvas.set_mode('select')
        for mode,tool in self.tool_buttons.items(): tool.setChecked(mode=='select')
        self.image_title.setText(tr('Annotation studio')); self.image_title.setToolTip(''); self.position.setText('— / —')
        self.project_title.setText(self.project.root.name); self.project_title.setToolTip(str(self.project.root))
        self.settings.setValue('last_project',str(self.project.root))
        recent=self.settings.value('recent_projects',[],type=list)
        recent=[str(self.project.root)]+[p for p in recent if p!=str(self.project.root)]
        self.settings.setValue('recent_projects',recent[:12]); self.home.refresh(recent[:12])
        self.pages.setCurrentWidget(self.workspace)
        self.search.blockSignals(True); self.search.clear(); self.search.blockSignals(False)
        self.filter.blockSignals(True); self.filter.setCurrentIndex(0); self.filter.blockSignals(False)
        # Set the badge first: opening the first image may replace it with "Recovered draft".
        self.set_save_state(tr('Saved')); self.refresh_labels(); self.refresh_images(); self.refresh_controls()
        self.notice(tr('Project open. Corrected the stored size of {0:,} rotated TIFF images.').format(repaired) if repaired
                    else tr('Project open. Add labels, import images, and start annotating.'))
        if self.team_client: self.sync_timer.start()
        return True

    def go_home(self):
        if not self.save(): return
        self.canvas.cancel(); self.home.refresh(self.settings.value('recent_projects',[],type=list)); self.pages.setCurrentWidget(self.home)

    def refresh_images(self):
        self.model.refresh(self.project,self.search.text(),self.filter.currentData())
        total=self.project.query(count=True) if self.project else 0
        self.dataset_count.setText(tr('{0:,} images · {1:,} shown').format(total, self.model.total))
        if self.current is not None: self.show_row(self.model.row_of(self.current['id']))
        elif self.model.total: self.images.setCurrentIndex(self.model.index(0))
        else:
            self.canvas.empty_title=tr('Ready for your images')
            self.canvas.empty_detail=tr('Import a folder or select image files using the dataset panel.')
            self.canvas.update()

    def show_row(self,row):
        """Point the list at the open image without reopening it. A reset model forgets its selection."""
        with QSignalBlocker(self.images.selectionModel()):
            self.images.setCurrentIndex(self.model.index(row) if row>=0 else QModelIndex())
        self.position.setText(f'{row+1:,} / {self.model.total:,}' if row>=0 else f'— / {self.model.total:,}')

    def filter_images(self):
        # Filtering only changes what is listed; the open image stays open, so nothing has to be saved first.
        if self.project: self.refresh_images()

    @Slot(QModelIndex,QModelIndex)
    def select_index(self,index,previous=QModelIndex()):
        if not index.isValid() or not self.project: return
        record=self.model.record(index.row())
        if record is None: return
        if self.current and record['id']==self.current['id'] and (self.canvas.image is not None or self.loading): return
        if not self.save():
            self.show_row(self.model.row_of(self.current['id']) if self.current else -1); return
        self.canvas.cancel(); self.timer.stop(); self.cancel_tiles(); self.token+=1; self.current=dict(record)
        # Saving under a status filter re-queries the list, so the row may have moved.
        row=self.model.row_of(record['id'])
        if self.images.currentIndex().row()!=row: self.show_row(row)
        annotations,negative,recovered,revision=self.project.load_document(record['id'])
        self.document=Document(annotations,negative); self.dirty=recovered; self.loading=True
        if recovered: self.document.restore_history(self.project.load_history(record['id']))
        self.current_revision=revision
        self.canvas.empty_title=tr('Loading image…'); self.canvas.empty_detail=Path(record['path']).name
        self.canvas.set_image(None); self.canvas.set_annotations(annotations)
        self.image_title.setText(Path(record['path']).name); self.image_title.setToolTip(str(self.project.resolve(record['path'])))
        self.position.setText(f'{row+1:,} / {self.model.total:,}' if row>=0 else f'— / {self.model.total:,}')
        self.set_save_state(tr('Recovered draft') if recovered else tr('Saved')); self.sync_inspector(); self.refresh_controls()
        path=self.project.resolve(record['path'])
        if self.team_client and not path.is_file():
            if self.job: self.notice(tr('Wait for the current operation, then select the image again.')); self.loading=False; return
            client=self.team_client; token=self.token; ident=record['id']
            def download(cancel,progress):
                client.download(ident,path,cancel); return (token,str(path))
            self.start_job('download',download)
        else:
            cached=self.cached_pyramid(path,record)
            if cached is not None:
                # Reopening a huge image: its tiles are already on disk, so skip decoding the source.
                preview=cached.compose(cached.preview_level())
            if cached is not None and preview is not None:
                self.image_ready(self.token,preview)
                self.canvas.set_pyramid(cached); self.canvas.tiles_requested=True
            # A damaged tile makes compose() fail and marks its level for rebuilding; decode the source instead.
            else: self.loader.request(self.token,path)

    def cached_pyramid(self,path,record):
        if not record['width'] or not record['height']: return None
        try: pyramid=Pyramid(path,record['width'],record['height'],self.tile_cache_root)
        except (OSError,ValueError): return None
        return pyramid if pyramid.complete() else None

    @Slot(object,object)
    def image_ready(self,token,image):
        if token!=self.token or not self.project or not self.current: return
        source=(self.current['width'],self.current['height']) if self.current['width'] and self.current['height'] else None
        self.loading=False; self.canvas.set_image(image,source); self.refresh_controls()
        self.notice(tr('{0} × {1} px · full-resolution coordinates · local project').format(self.current['width'], self.current['height']))
        if self.dirty and self.settings.value('autosave',True,type=bool): self.timer.start(700)
        self.prefetch_neighbors()
        if self.canvas.mode=='smart': self.request_embedding()

    def prefetch_neighbors(self):
        if not self.project or not self.current: return
        row=self.images.currentIndex().row(); paths=[]
        for r in (row+1,row-1,row+2):
            record=self.model.record(r)
            if record:
                path=self.project.resolve(record['path'])
                if path.is_file(): paths.append(path)
        self.loader.prefetch(paths)

    def request_tiles(self):
        """Zooming past the preview asks for full-resolution tiles; build them once, then reuse."""
        if not self.current or not self.project: return
        path=self.project.resolve(self.current['path'])
        if not path.is_file(): return
        try: pyramid=Pyramid(path,self.current['width'],self.current['height'],tile_cache_dir())
        except OSError as error:
            self.notice(tr('Showing the preview at this zoom: {0}').format(error)); return
        self.canvas.set_pyramid(pyramid)
        if pyramid.complete() or self.tile_job: return
        job=Job(pyramid.build)
        job.events.progress.connect(self.tiles_progress)
        job.events.error.connect(self.tiles_error)
        job.events.finished.connect(self.tiles_finished)
        self.tile_job=job
        self.tile_pool.start(job, 1)

    @Slot(int,str)
    def tiles_progress(self,value,message):
        self.notice(message); self.canvas.update()

    @Slot(str)
    def tiles_error(self,error):
        self.notice(tr('Showing the preview at this zoom: {0}').format(error))

    @Slot()
    def tiles_finished(self):
        self.tile_job=None
        # A build cancelled for the previous image may have swallowed this image's request; ask again.
        if self.canvas.pyramid is None or not self.canvas.pyramid.complete(): self.canvas.reset_tile_request()
        self.canvas.update()

    def cancel_tiles(self):
        if self.tile_job: self.tile_job.cancel.set()

    @Slot(int)
    def zoom_changed(self,percent):
        self.zoom_button.setText(f'{percent}%')

    def toggle_minimap(self):
        self.canvas.toggle_minimap(); self.settings.setValue('minimap',self.canvas.show_minimap)
        self.minimap_check.blockSignals(True); self.minimap_check.setChecked(self.canvas.show_minimap); self.minimap_check.blockSignals(False)

    def minimap_checked(self,on):
        if self.canvas.show_minimap!=on: self.toggle_minimap()

    def grid_checked(self,on):
        if self.canvas.show_grid!=on: self.toggle_grid()

    def toggle_grid(self):
        self.canvas.toggle_grid(); self.settings.setValue('pixel_grid',self.canvas.show_grid)
        self.grid_check.blockSignals(True); self.grid_check.setChecked(self.canvas.show_grid); self.grid_check.blockSignals(False)

    @Slot(object,str)
    def image_failed(self,token,error):
        if token!=self.token: return
        self.loading=False; self.canvas.empty_title=tr('Image unavailable')
        self.canvas.empty_detail=tr('Project → Relink current image to locate the original file.')+'\n'+error
        self.canvas.update(); self.notice(error); self.refresh_controls()

    def navigate(self,step):
        if not self.project: return
        index=self.images.currentIndex().row()
        if index<0 and self.current:
            # The open image is not listed (a filter or search hides it): step from where it would be.
            before=self.model.position(self.current['path'])
            index=before-1 if step>0 else before
        next_row=max(0,min(self.model.total-1,index+step))
        if self.model.total: self.images.setCurrentIndex(self.model.index(next_row))

    def save_next(self):
        if self.save(): self.navigate(1)

    def save_now(self):
        """Slot for the Save button, menu and shortcut. A slot must not return a value."""
        self.save()

    def autosave(self):
        """Autosave timer. While a shape is being drawn, wait quietly instead of giving up."""
        if self.canvas.points or (self.canvas.drag and self.canvas.drag['kind']!='pan'): self.timer.start(700)
        else: self.save()

    def save(self):
        if self.canvas.points or (self.canvas.drag and self.canvas.drag['kind']!='pan'):
            self.notice(tr('Finish or cancel the current drawing before saving or leaving this image.')); return False
        if not self.project or not self.current or not self.dirty: return True
        self.timer.stop(); self.draft_timer.stop(); self.set_save_state(tr('Saving…'))
        try:
            self.project.save_annotations(self.current['id'],self.document.annotations,self.document.negative,
                                          expected_revision=self.current_revision)
            self.current_revision=self.project.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(self.current['id'],)).fetchone()[0]
        except Exception as error:
            # The pending draft write was cancelled above; without it a crash now would lose the edit.
            self.flush_draft()
            self.set_save_state(tr('Save failed · retry')); self.notice(tr('Save failed: {0}. Your edits are still open.').format(error))
            if isinstance(error,ConflictError):
                if self.project.setting('team_remote'):
                    with self.project.conn: self.project.conn.execute('UPDATE team_links SET conflict=1 WHERE image_id=?',(self.current['id'],))
                # Without a way to choose a version here, the image could never be saved or left.
                elif not self.resolving: return self.resolve_owner_conflict()
            return False
        self.dirty=False; self.set_save_state(tr('Saved locally · queued') if self.project.setting('team_remote') else tr('Saved'))
        # Under a status filter the saved image may leave the list, which shifts every row after it.
        if self.model.status!='all': self.refresh_images()
        else: self.model.invalidate()
        return True

    def commit(self,annotations,negative=False):
        if not self.current or self.loading or self.canvas.image is None: return
        errors=validate_all(annotations,set(self.canvas.colors),negative)
        allowed=set(self.project.setting('tasks',['box','polygon','classification']))
        old_ids={a.id for a in self.document.annotations}
        if any(a.kind not in allowed and a.id not in old_ids for a in annotations): errors.append(tr('This annotation type is not enabled in the project pipeline'))
        if errors: self.notice(errors[0]); return
        if self.document.change(annotations,negative): self.document_changed()

    def document_changed(self):
        self.dirty=True
        self.canvas.set_annotations(self.document.annotations)
        self.sync_inspector(); self.refresh_controls(); self.set_save_state(tr('Unsaved'))
        # Coalesce rapid edits: one draft write per 250 ms instead of one per mouse move.
        self.draft_timer.start(DRAFT_DEBOUNCE_MS)
        if self.settings.value('autosave',True,type=bool): self.timer.start(700)

    def flush_draft(self):
        """Persist the recovery draft and the undo history. Safe to call when nothing is pending."""
        self.draft_timer.stop()
        if not self.project or not self.current or not self.dirty: return
        try:
            self.project.save_draft(self.current['id'],self.document.annotations,self.document.negative,
                                    self.current_revision,self.document.history_json())
        except Exception as error:
            self.set_save_state(tr('Draft write failed')); self.notice(tr('Keep this window open: {0}').format(error))

    def undo(self):
        if not self.current or self.loading: return
        self.canvas.cancel()
        if self.document.undo(): self.document_changed()

    def redo(self):
        if not self.current or self.loading: return
        self.canvas.cancel()
        if self.document.redo(): self.document_changed()

    @Slot(str)
    def show_tool(self,mode):
        """The canvas changed tool by itself (a redraw finished); only the buttons follow."""
        for m,b in self.tool_buttons.items(): b.setChecked(m==mode)

    def set_tool(self,mode):
        if not self.current or self.loading: return
        needs='polygon' if mode=='smart' else mode
        if mode!='select' and needs not in self.project.setting('tasks',['box','polygon','classification']): return
        if mode=='smart' and not self.prepare_assist():
            self.show_tool(self.canvas.mode); return
        self.canvas.set_mode(mode)
        for m,b in self.tool_buttons.items(): b.setChecked(m==mode)
        hints={'select':tr('Drag to move · corner handles resize · arrow keys nudge · double-click an edge to add a vertex'),
               'box':tr('Drag across an object to draw a box · Escape cancels'),
               'polygon':tr('Click each vertex · Enter finishes · Escape cancels'),
               'smart':tr('Click an object to outline it · right-click excludes an area · Enter adds it · Backspace undoes a click')}
        self.notice(hints[mode])
        if mode=='smart': self.request_embedding()

    def prepare_assist(self):
        """True when smart polygon can run: the optional runtime is installed and a model is chosen."""
        if not assist.available():
            QMessageBox.information(self,tr('Smart polygon'),tr('Smart polygon needs the optional AI runtime, which the standalone downloads do not include yet. Install Lannotex with it:\n\npip install "lannotex[ai]"\n\nthen restart Lannotex.'))
            return False
        folder=self.settings.value('sam_model','')
        try:
            if folder: assist.find_model(folder); return True
        except assist.AssistError: pass
        folder=QFileDialog.getExistingDirectory(self,tr('Choose the folder with your Segment Anything encoder and decoder (.onnx)'))
        if not folder: return False
        try: assist.find_model(folder)
        except assist.AssistError as error: self.fail(tr('Smart polygon'),error); return False
        self.settings.setValue('sam_model',folder); return True

    def assist_key(self):
        image=self.canvas.image
        if not self.current or image is None: return None
        return (self.current['id'],image.width(),image.height(),str(self.settings.value('sam_model','')))

    def request_embedding(self):
        """Encode the open image in the background, once; clicks wait for it if they come early."""
        key=self.assist_key()
        if key is None or key in self.assist_cache: return
        if self.assist_job: self.assist_again=True; return
        image=self.canvas.image.convertToFormat(QImage.Format_RGB888)
        width,height,line=image.width(),image.height(),image.bytesPerLine()
        import numpy as np
        rgb=np.frombuffer(image.constBits(),np.uint8,count=height*line).reshape(height,line)[:,:width*3].reshape(height,width,3).copy()
        folder=key[3]; predictor=self.assist_predictor if self.assist_model==folder else None
        def encode(cancel,progress):
            model=predictor or assist.Predictor(*assist.find_model(folder))
            return key,folder,model,model.embed(rgb)
        job=Job(encode); job.events.result.connect(self.embedding_ready)
        job.events.error.connect(self.embedding_failed); job.events.finished.connect(self.embedding_finished)
        self.assist_job=job; self.notice(tr('Preparing the image for smart polygon…')); self.assist_pool.start(job)

    @Slot(object)
    def embedding_ready(self,result):
        key,folder,model,embedding=result
        self.assist_model,self.assist_predictor=folder,model
        self.assist_cache[key]=embedding
        while len(self.assist_cache)>4: self.assist_cache.popitem(last=False)
        if key==self.assist_key():
            if self.assist_pending: self.smart_prompted(self.assist_pending)
            else: self.notice(tr('Smart polygon is ready. Click an object.'))
        self.assist_pending=None

    @Slot(str)
    def embedding_failed(self,error):
        self.assist_pending=None
        if self.canvas.mode=='smart': self.canvas.set_mode('select')
        self.fail(tr('Smart polygon'),error)

    @Slot()
    def embedding_finished(self):
        self.assist_job=None
        if self.assist_again: self.assist_again=False; self.request_embedding()

    def smart_prompted(self,prompts):
        """The clicks changed: ask the model for the matching polygon, or wait for the image to be encoded."""
        if not prompts: self.canvas.set_proposal(None); return
        key=self.assist_key(); embedding=self.assist_cache.get(key) if key else None
        if embedding is None or self.assist_predictor is None:
            self.assist_pending=prompts; self.request_embedding(); return
        height,width=embedding['size']
        try: polygon=self.assist_predictor.polygon(embedding,[(x*width,y*height,int(label)) for x,y,label in prompts])
        except Exception as error: self.fail(tr('Smart polygon'),error); return
        self.canvas.set_proposal(polygon)
        self.notice(tr('Enter adds it · click to refine · right-click excludes an area · Escape clears') if polygon
                    else tr('Nothing found there. Click inside the object, or add another point.'))

    def refresh_labels(self):
        self.guard=True; active=self.label_combo.currentText(); self.label_combo.clear(); self.classes.clear()
        self.canvas.colors={row['name']:row['color'] for row in self.project.labels()} if self.project else {}
        for name,color in self.canvas.colors.items():
            self.label_combo.addItem(name)
            item=QListWidgetItem(name); item.setFlags(item.flags()|Qt.ItemIsUserCheckable); item.setCheckState(Qt.Unchecked)
            item.setForeground(QColor(color)); self.classes.addItem(item)
        if active in self.canvas.colors: self.label_combo.setCurrentText(active)
        fit_list(self.classes,visible_rows=10)
        self.canvas.label=self.label_combo.currentText(); self.guard=False; self.sync_inspector()

    def add_label(self):
        if not self.project or self.job or self.project.setting('team_remote'): return
        name,ok=QInputDialog.getText(self,tr('Add label'),tr('Label name'))
        if ok and name.strip():
            try: self.project.add_label(name,COLORS[len(self.canvas.colors)%len(COLORS)])
            except Exception as e: self.fail(tr('Cannot add label'),e); return
            # Choosing the new label must not relabel the shape that happens to be selected.
            self.refresh_labels(); self.guard=True; self.label_combo.setCurrentText(name.strip()); self.guard=False
            self.canvas.label=self.label_combo.currentText()

    def target_label(self):
        """The label Rename and Remove act on: the drawing label, or the highlighted class when there is none."""
        if self.project.setting('tasks',['box','polygon','classification'])!=['classification']: return self.label_combo.currentText()
        item=self.classes.currentItem()
        if item is None: self.notice(tr('Highlight a class in the list first.')); return ''
        return item.text()

    def rename_label(self):
        if not self.project or self.job or self.project.setting('team_remote'): return
        old=self.target_label()
        if not old: return
        if self.host: self.fail(tr('Stop hosting first'),tr('Taxonomy changes require stopping team hosting so no review changes during the rename.')); return
        new,ok=QInputDialog.getText(self,tr('Rename label'),tr('New name · updates every annotation'),text=old)
        if not ok or new.strip()==old: return
        if not self.save(): return
        try: self.project.rename_label(old,new)
        except Exception as e: self.fail(tr('Cannot rename label'),e); return
        if self.current:
            anns,negative,_,self.current_revision=self.project.load_document(self.current['id']); self.document=Document(anns,negative); self.canvas.set_annotations(anns)
        self.refresh_labels(); self.refresh_controls()

    def remove_label(self):
        if not self.project or self.job or self.project.setting('team_remote') or not self.save(): return
        if self.host: self.fail(tr('Stop hosting first'),tr('Stop team hosting before removing a label.')); return
        name=self.target_label()
        if not name: return
        try: self.project.remove_label(name)
        except Exception as e: self.fail(tr('Cannot remove label'),e); return
        # Undo must not bring back a shape whose label no longer exists: it could never be saved.
        def mentions(edit): return any(a.label==name for a in [*edit.added,*edit.removed,*(a for pair in edit.updated for a in pair)])
        if any(mentions(edit) for edit in self.document.undo_stack+self.document.redo_stack):
            self.document.undo_stack.clear(); self.document.redo_stack.clear()
        self.refresh_labels(); self.refresh_controls()

    def label_changed(self,name):
        self.canvas.label=name
        if self.guard or not name or not self.canvas.selection: return
        annotations=deepcopy(self.document.annotations)
        for a in annotations:
            if a.id==self.canvas.selection: a.label=name
        self.commit(annotations)

    def sync_inspector(self):
        self.guard=True
        selected=self.canvas.selection; self.annotation_list.clear()
        classes={a.label for a in self.document.annotations if a.kind=='classification'}
        for i in range(self.classes.count()):
            item=self.classes.item(i); item.setCheckState(Qt.Checked if item.text() in classes else Qt.Unchecked)
        self.negative.setChecked(self.document.negative)
        for i,a in enumerate(self.document.annotations,1):
            if a.kind=='classification': continue
            detail=tr(KIND_NAMES.get(a.kind,a.kind))+(' · '+tr('{0} vertices').format(len(a.geometry)) if a.kind=='polygon' else '')
            item=QListWidgetItem(f'{i:02d}   {a.label}\n{detail}')
            item.setData(Qt.UserRole,a.id); self.annotation_list.addItem(item)
            if a.id==selected: self.annotation_list.setCurrentItem(item)
        self.guard=False; self.selection_changed(selected)
        count=self.annotation_list.count()
        fit_list(self.annotation_list,visible_rows=6)
        self.annotation_list.setVisible(bool(count))  # an empty list is just an empty box
        self.object_section.set_title(tr('Objects · {0}').format(count) if count else tr('Objects'))

    def class_focused(self,item,previous=None):
        if self.guard or not item or not self.project: return
        if self.project.setting('tasks')==['classification']:
            self.guard=True; self.label_combo.setCurrentText(item.text()); self.guard=False

    def class_changed(self,item):
        if self.guard: return
        annotations=[a for a in self.document.annotations if not(a.kind=='classification' and a.label==item.text())]
        if item.checkState()==Qt.Checked: annotations.append(Annotation(item.text(),'classification'))
        self.commit(annotations)

    def negative_changed(self,checked):
        if self.guard: return
        if checked and self.document.annotations:
            if QMessageBox.question(self,tr('Mark no targets'),tr('Clear annotations and mark this image as containing no targets? This can be undone.'))!=QMessageBox.Yes:
                self.sync_inspector(); return
        self.commit([] if checked else self.document.annotations,checked)

    def describe(self,a):
        """Size in real pixels is what a labeller checks; the internal id is not."""
        if not self.current: return tr(KIND_NAMES.get(a.kind,a.kind))
        width,height=self.current['width'],self.current['height']
        if a.kind=='box':
            x0,y0,x1,y1=a.geometry
            return tr('Box · {0} × {1} px').format(round((x1-x0)*width),round((y1-y0)*height))
        if a.kind=='polygon':
            xs=[p[0] for p in a.geometry]; ys=[p[1] for p in a.geometry]
            return tr('Polygon · {0} vertices · {1} × {2} px').format(len(a.geometry),round((max(xs)-min(xs))*width),round((max(ys)-min(ys))*height))
        return tr(KIND_NAMES.get(a.kind,a.kind))

    def annotation_selected(self,item,previous=None):
        if not self.guard: self.canvas.select(item.data(Qt.UserRole) if item else None)

    def selection_changed(self,ident):
        a=next((x for x in self.document.annotations if x.id==ident),None)
        self.guard=True
        if a:
            self.label_combo.setCurrentText(a.label)
            self.selection_info.setText(self.describe(a))
            for i in range(self.annotation_list.count()):
                if self.annotation_list.item(i).data(Qt.UserRole)==ident: self.annotation_list.setCurrentRow(i)
            if a.kind=='box':
                for box,value in zip(self.coordinates,a.geometry,strict=False): box.setValue(value*100)
        else: self.selection_info.setText(tr('Select an object to edit it.'))
        self.geometry_widget.setVisible(a is not None and a.kind=='box')
        self.guard=False; self.refresh_controls()

    def geometry_changed(self):
        if self.guard or not self.canvas.selection: return
        annotations=deepcopy(self.document.annotations)
        for a in annotations:
            if a.id==self.canvas.selection and a.kind=='box': a.geometry=[w.value()/100 for w in self.coordinates]
        self.commit(annotations); self.selection_changed(self.canvas.selection)

    def delete_selected(self):
        if self.canvas.selection: self.commit([a for a in self.document.annotations if a.id!=self.canvas.selection])

    def duplicate(self):
        a=next((deepcopy(x) for x in self.document.annotations if x.id==self.canvas.selection),None)
        if a:
            a.id=str(uuid.uuid4()); self.commit(self.document.annotations+[a]); self.canvas.select(a.id)

    def clear_annotations(self):
        if not self.current: return
        if QMessageBox.question(self,tr('Clear annotations'),tr('Clear this image and return it to unlabeled? You can undo this action.'))==QMessageBox.Yes:
            self.canvas.cancel(); self.commit([])

    def nudge(self,key,amount):
        a=next((deepcopy(x) for x in self.document.annotations if x.id==self.canvas.selection),None)
        if not a or a.kind=='classification': return
        dx,dy={Qt.Key_Left:(-amount,0),Qt.Key_Right:(amount,0),Qt.Key_Up:(0,-amount),Qt.Key_Down:(0,amount)}[key]
        pts=self.canvas.vertices(a)
        dx=max(-min(p[0] for p in pts),min(dx,1-max(p[0] for p in pts)))
        dy=max(-min(p[1] for p in pts),min(dy,1-max(p[1] for p in pts)))
        if a.kind=='box': a.geometry=[a.geometry[0]+dx,a.geometry[1]+dy,a.geometry[2]+dx,a.geometry[3]+dy]
        else: a.geometry=[[x+dx,y+dy] for x,y in a.geometry]
        self.commit([a if x.id==a.id else x for x in self.document.annotations])

    def opacity_changed(self,value): self.canvas.opacity=value/100; self.canvas.update(); self.settings.setValue('opacity',value)

    def import_folder(self):
        if not self.project or self.job: return
        path=QFileDialog.getExistingDirectory(self,tr('Import image folder'))
        if path: self.start_import([path])

    def import_files(self):
        if not self.project or self.job: return
        paths,_=QFileDialog.getOpenFileNames(self,tr('Import images'),'',IMAGE_FILTER)
        if paths: self.start_import(paths)

    def start_import(self,paths):
        if self.project.setting('team_remote'): self.notice(tr('Import images on the project host.')); return
        root=self.project.root
        self.start_job('import',lambda cancel,progress:import_images(root,paths,cancel,progress))

    def import_annotation_dialog(self,folder=False):
        if not self.project or self.job or self.project.setting('team_remote'): return
        if folder: path=QFileDialog.getExistingDirectory(self,tr('Import a LabelMe, COCO, YOLO or Pascal VOC folder (subfolders included)'))
        else: path,_=QFileDialog.getOpenFileName(self,tr('Import LabelMe or COCO JSON, Pascal VOC XML, YOLO data.yaml or native annotations.jsonl'),'',tr('Annotations (*.json *.jsonl *.xml *.yaml *.yml *.JSON *.JSONL *.XML *.YAML *.YML);;All files (*)'))
        if path and self.save():
            root=self.project.root; self.start_job('annotations',lambda cancel,progress:import_annotations(root,path,cancel,progress))

    def start_job(self,kind,function):
        if self.job: return
        self.job_kind=kind; self.job=Job(function)
        self.job.events.progress.connect(self.job_progress); self.job.events.result.connect(self.job_result)
        self.job.events.error.connect(self.job_error); self.job.events.finished.connect(self.job_finished)
        self.progress.setRange(0,0); self.progress.show(); self.cancel_button.show(); self.refresh_controls()
        self.notice(tr('{0} running…').format(tr(JOB_NAMES.get(kind,kind)))); self.pool.start(self.job)

    @Slot(int,str)
    def job_progress(self,value,message):
        if self.job_kind=='export': self.progress.setRange(0,100); self.progress.setValue(value)
        self.notice(message)

    @Slot(object)
    def job_result(self,result):
        if self.job_kind in ('import','annotations'):
            self.refresh_images(); self.refresh_labels(); self.adopt_external_change()
            text=tr('Imported {0:,} images').format(result['added'])+(' · '+tr('cancelled') if result.get('cancelled') else '')
            shapes=result.get('skipped_shapes') or {}
            adjusted=result.get('adjusted_shapes') or {}
            details=[]
            for title,counts in ((tr('Shapes adjusted'),adjusted),(tr('Shapes skipped'),shapes)):
                if counts: details.append(title+':\n'+'\n'.join(f'  {n:,} × {reason}' for reason,n in sorted(counts.items())))
            if result.get('errors'): details.append('\n'.join(result['errors']))
            if details: self.show_report(tr('Import summary'),text+'\n\n'+'\n\n'.join(details))
            self.notice(text)
        elif self.job_kind=='export':
            parts=[tr('Included: {0}').format(result['included']),tr('Skipped images: {0}').format(result['skipped'])]
            for key,text in (('unlabeled_included',N_('Unlabeled images included')),
                             ('unlabeled',N_('Unlabeled images left out')),
                             ('excluded',N_('Images left out, nothing this format can hold')),
                             ('unsupported_annotations',N_('Annotations unsupported by this format'))):
                if result.get(key): parts.append(f'{tr(text)}: {result[key]}')
            if result.get('split'): parts.append(tr('Split: {0}').format(', '.join(f'{k} {v}' for k,v in result['split'].items())))
            parts.append(tr('Cancelled: {0}').format(tr('yes') if result.get('cancelled') else tr('no')))
            self.show_report(tr('Export summary'),'\n'.join(parts)+f"\n\n{result['path']}\n\n"+'\n'.join(result['errors']+result.get('warnings',[])))
        elif self.job_kind=='analysis': self.analysis_result(result)
        elif self.job_kind=='backup': self.notice(tr('Backup saved: {0}').format(result))
        elif self.job_kind=='join': self.pending_team=result
        elif self.job_kind=='download':
            token,path=result
            if token==self.token: self.loader.request(token,path)
            elif self.current and self.canvas.image is None: self.pending_image_retry=True
        elif self.job_kind=='resolve':
            self.reload_current(); self.notice(tr('Conflict resolved; project history retains the save.'))

    @Slot(str)
    def job_error(self,error):
        if self.job_kind=='download': self.image_failed(self.token,error)
        else: self.fail(tr('Background operation failed'),error)

    @Slot()
    def job_finished(self):
        self.job=None; self.job_kind=''; self.progress.hide(); self.cancel_button.hide(); self.refresh_controls()
        if self.pending_team:
            root,client=self.pending_team; self.pending_team=None; self.load_project(root,client=client)
        elif getattr(self,'pending_image_retry',False):
            self.pending_image_retry=False; self.select_index(self.images.currentIndex())

    def cancel_job(self):
        if self.job: self.job.cancel.set(); self.notice(tr('Cancelling after the current file…'))

    def export_dialog(self):
        if not self.project or self.job or not self.save(): return
        format_name,ok=QInputDialog.getItem(self,tr('Export annotations'),tr('Editable local export format'),
                                          EXPORT_FORMATS,0,False)
        if not ok: return
        split=False
        if format_name.startswith('YOLO'):
            answer=QMessageBox.question(self,tr('Split the dataset?'),
                                        tr('Divide the export into train, val and test (80/10/10)?\n\n'
                                        'Choose No to put every image in one set.'),
                                        QMessageBox.Yes|QMessageBox.No,QMessageBox.Yes)
            split=answer==QMessageBox.Yes
        path=QFileDialog.getExistingDirectory(self,tr('Choose export destination'))
        if path:
            root=self.project.root
            self.start_job('export',lambda cancel,progress:export_project(root,path,format_name,cancel,progress,split=split))

    def show_analysis(self):
        if self.project and not self.job and self.save():
            root=self.project.root; self.start_job('analysis',lambda cancel,progress:analyze(root,cancel,progress))

    def analysis_result(self,result):
        dialog=QDialog(self); dialog.setWindowTitle(tr('Dataset analysis')); dialog.resize(760,620)
        layout=QVBoxLayout(dialog); layout.addWidget(label(tr('Dataset overview'),'brand'))
        layout.addWidget(label(tr('{0:,} images   ·   {1:,} labeled   ·   {2:,} unlabeled   ·   {3:,} no targets').format(result['total'], result['labeled'], result['unlabeled'], result['negative'])))
        bar=QProgressBar(); bar.setRange(0,max(1,result['total'])); bar.setValue(result['labeled']+result['negative']); layout.addWidget(bar)
        layout.addWidget(label(tr('{0} boxes   ·   {1} polygons   ·   {2} classes   ·   {3} recovery drafts').format(result['boxes'], result['polygons'], result['classes'], result['drafts'])))
        table=QTableWidget(len(result['distribution']),2); table.setHorizontalHeaderLabels([tr('Label'),tr('Annotation count')]); table.horizontalHeader().setStretchLastSection(True)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        for i,(name,count) in enumerate(sorted(result['distribution'].items(),key=lambda x:-x[1])):
            table.setItem(i,0,QTableWidgetItem(name)); table.setItem(i,1,QTableWidgetItem(str(count)))
        layout.addWidget(table); issues=QTextEdit(); issues.setReadOnly(True); issues.setPlainText('\n'.join(result['problems']) or tr('No annotation-validation problems or missing images found.')); layout.addWidget(issues)
        layout.addWidget(button(tr('Close'),dialog.accept)); dialog.exec()

    def show_report(self,title,text):
        dialog=QDialog(self); dialog.setWindowTitle(title); dialog.resize(720,460); layout=QVBoxLayout(dialog)
        report=QTextEdit(); report.setReadOnly(True); report.setPlainText(text); layout.addWidget(report)
        layout.addWidget(button(tr('Close'),dialog.accept)); dialog.exec()

    def backup_dialog(self):
        if not self.project or self.job or not self.save(): return
        path,_=QFileDialog.getSaveFileName(self,tr('Backup project database'),str(self.project.root.parent/(self.project.root.name+'.sqlite3')),tr('Project backup (*.sqlite3)'))
        if not path: return
        root=self.project.root
        def backup(cancel,progress):
            project=Project(root,create=False)
            try: project.backup(path); return path
            finally: project.close()
        self.start_job('backup',backup)

    def restore_dialog(self):
        if self.job or not self.save(): return
        path,_=QFileDialog.getOpenFileName(self,tr('Choose backup'),'',tr('Project backup (*.sqlite3)'))
        if not path: return
        folder=QFileDialog.getExistingDirectory(self,tr('Restore into a new project folder'))
        if not folder: return
        try: restored=Project.restore(path,folder); restored.close()
        except Exception as e: self.fail(tr('Restore failed'),e); return
        self.load_project(folder)

    def relink_dialog(self):
        if not self.current or not self.save(): return
        path,_=QFileDialog.getOpenFileName(self,tr('Locate this image'),'',IMAGE_FILTER)
        if not path: return
        try:
            w,h=stored_size(path)
            self.project.relink(self.current['id'],path,w,h)
            self.current=dict(self.project.image(self.current['id'])); self.token+=1; self.loading=True
            self.loader.request(self.token,path); self.model.invalidate()
            self.image_title.setText(Path(self.current['path']).name); self.image_title.setToolTip(str(self.project.resolve(self.current['path'])))
        except Exception as e: self.fail(tr('Relink failed'),e)

    def task_settings(self):
        if not self.project or not self.save(): return
        if self.project.setting('team_remote') or self.host:
            self.notice(tr('Pipeline settings are managed on the host while team hosting is stopped.')); return
        dialog=QDialog(self); dialog.setWindowTitle(tr('Project tasks')); layout=QVBoxLayout(dialog)
        layout.addWidget(label(tr('Enable any combination of tasks. Existing annotations are retained.')))
        tasks=self.project.setting('tasks',['box','polygon','classification']); boxes={}
        for key,title in [('box',tr('Bounding-box detection')),('polygon',tr('Polygon segmentation')),('classification',tr('Multi-label classification'))]:
            box=QCheckBox(title); box.setChecked(key in tasks); boxes[key]=box; layout.addWidget(box)
        buttons=QDialogButtonBox(QDialogButtonBox.Save|QDialogButtonBox.Cancel); buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
        if dialog.exec()==QDialog.Accepted:
            tasks=[key for key,box in boxes.items() if box.isChecked()]
            if not tasks: self.fail(tr('Choose a pipeline'),tr('Enable at least one task.')); return
            used={row[0] for row in self.project.conn.execute("SELECT DISTINCT json_extract(data,'$.kind') FROM annotations")}
            if used-set(tasks): self.fail(tr('Existing annotations use this task'),tr('Export or remove those annotations before disabling their task.')); return
            self.project.set_setting('tasks',tasks); self.set_tool('select'); self.refresh_controls()

    def toggle_focus(self):
        self.focus_mode=not self.focus_mode
        if self.focus_mode:
            self.pre_focus=self.dock_host.saveState()
            for dock in self.docks.values(): dock.hide()
        else: self.dock_host.restoreState(self.pre_focus)

    def pick_label(self,index):
        """Number keys: toggle a class in classification projects, otherwise choose the drawing label
        (which relabels the selected shape, like choosing it in the label box)."""
        if not self.project or not self.current or self.loading: return False
        if self.project.setting('tasks',['box','polygon','classification'])==['classification']:
            if index>=self.classes.count() or not self.classes.isEnabled(): return False
            item=self.classes.item(index); item.setCheckState(Qt.Unchecked if item.checkState()==Qt.Checked else Qt.Checked)
            return True
        if index>=self.label_combo.count(): return False
        self.label_combo.setCurrentIndex(index); self.notice(tr('Label {0}: {1}').format(index+1, self.label_combo.currentText()))
        return True

    def toggle_thumbnails(self):
        self.model.set_show_thumbnails(not self.model.show_thumbnails); self.settings.setValue('thumbnails',self.model.show_thumbnails)

    def open_palette(self):
        commands=[c for c in menu_commands(self.menuBar()) if c[3] is not self.actions['palette'][0]]
        self.command_palette=CommandPalette(self,commands); self.command_palette.open()

    def apply_layout(self,name):
        self.focus_mode=False
        self.dock_host.restoreState(self.default_layout)
        for dock in self.docks.values(): dock.setFloating(False); dock.show()
        if name=='right':
            self.dock_host.addDockWidget(Qt.RightDockWidgetArea,self.docks['dataset'])
            self.dock_host.tabifyDockWidget(self.docks['inspector'],self.docks['dataset'])
        self.docks['inspector'].raise_()

    def adjustments_changed(self,*_):
        values={key:slider.value() for key,(slider,_,_) in self.adjust_sliders.items()}
        for key,(_slider,text,_) in self.adjust_sliders.items():
            text.setText(f"{values[key]/100:.2f}" if key=='gamma' else f"{values[key]:+d}")
        self.canvas.set_adjustments(values['brightness'],values['contrast'],values['gamma']/100)

    def reset_adjustments(self):
        for slider,_,default in self.adjust_sliders.values(): slider.setValue(default)

    def join_team(self):
        if self.job or self.sync_job or self.host or not self.save(): return
        dialog=QDialog(self); dialog.setWindowTitle(tr('Join a team project')); dialog.resize(580,420)
        layout=QVBoxLayout(dialog); layout.addWidget(label(tr('Connect to your project host'),'cardTitle'))
        url=QLineEdit(); url.setPlaceholderText(tr('http://192.168.1.20:8765 or https://your-host'))
        token=QLineEdit(); token.setPlaceholderText(tr('Your reviewer access token')); token.setEchoMode(QLineEdit.Password)
        folder=QLineEdit(); folder.setPlaceholderText(tr('Local project cache folder'))
        for title,widget in [(tr('Host address'),url),(tr('Access token'),token),(tr('Local cache'),folder)]: layout.addWidget(label(title)); layout.addWidget(widget)
        if self.project and self.project.setting('team_remote'):
            url.setText(self.project.setting('team_remote')); folder.setText(str(self.project.root))
        def browse():
            path=QFileDialog.getExistingDirectory(dialog,tr('Choose a private local project cache folder'))
            if path: folder.setText(path)
        layout.addWidget(button(tr('Choose local folder…'),browse))
        info=label(tr('Images are downloaded from your chosen host as you open them. Tokens stay in memory. Use HTTPS or a trusted LAN/VPN.')); info.setWordWrap(True); layout.addWidget(info)
        buttons=QDialogButtonBox(QDialogButtonBox.Cancel); buttons.addButton(tr('Connect'),QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
        if dialog.exec()!=QDialog.Accepted: return
        try:
            client=TeamClient(url.text().strip(),token.text().strip())
            if not token.text().strip() or not folder.text().strip(): raise ValueError(tr('Enter your token and a local cache folder'))
            root=Path(folder.text()).resolve()
            if (root/'project.sqlite3').exists():
                check=Project(root,create=False)
                try:
                    if check.setting('team_remote')!=client.url: raise ValueError(tr('Choose a new cache folder or the cache for this host'))
                finally: check.close()
            elif root.exists() and any(root.iterdir()): raise ValueError(tr('Use an empty folder for a new team cache'))
        except Exception as e: self.fail(tr('Cannot connect'),e); return
        def connect(cancel,progress):
            # Authenticate before creating any cache.
            client.request('/meta')
            project=Project(root); project.set_setting('team_remote',client.url); project.close()
            sync_replica(root,client,cancel,progress)
            return root,client
        self.start_job('join',connect)

    def sync_team(self):
        if not self.team_client:
            if self.project and self.project.setting('team_remote'): self.join_team()
            return
        if self.sync_job or self.job or not self.project: return
        if not self.save(): return
        root=self.project.root; client=self.team_client
        self.sync_job=Job(lambda cancel,progress:sync_replica(root,client,cancel,progress))
        self.sync_job.events.result.connect(self.sync_result); self.sync_job.events.error.connect(self.sync_error)
        self.sync_job.events.finished.connect(self.sync_finished)
        self.sync_button.setText(tr('Syncing…')); self.pool.start(self.sync_job)

    @Slot(object)
    def sync_result(self,result):
        current_id=self.current['id'] if self.current else None
        # Do not reset list selection on every timer tick.
        if self.model.total!=self.project.query(self.search.text(),self.filter.currentData(),count=True): self.refresh_images()
        else: self.model.invalidate()
        self.refresh_labels()
        if current_id in result['changed'] and not self.dirty: self.reload_current()
        if result['conflicts']:
            self.notice(tr('{0} image conflict(s). Open Team → resolve to choose a version.').format(len(result['conflicts'])))
            self.sync_button.setText(tr('Resolve conflicts'))
        elif result.get('rejected'):
            # The host refused a save; it is not retried until edited, so say why and where to settle it.
            first=result['rejected'][0]
            self.notice(tr('The host refused {0} save(s): {1} Open Team to settle them.').format(len(result['rejected']), first['message']))
            self.sync_button.setText(tr('Resolve conflicts'))
        else:
            queued=self.project.conn.execute('SELECT COUNT(*) FROM team_links WHERE dirty=1').fetchone()[0]
            skipped=result.get('skipped') or []
            self.notice(tr('Team synced · {0}').format(result['meta']['reviewer'])+(' · '+tr('{0} image(s) could not be fetched: {1}').format(len(skipped),skipped[0]['message']) if skipped else ''))
            if not self.dirty: self.set_save_state(tr('Queued for sync') if queued else tr('Synced to team'))

    @Slot(str)
    def sync_error(self,error):
        self.notice(tr('Team offline / sync failed: {0}. Local work is retained.').format(error))
        self.sync_button.setText(tr('Retry sync'))

    @Slot()
    def sync_finished(self):
        self.sync_job=None
        if self.sync_button.text()==tr('Syncing…'): self.sync_button.setText(tr('Sync'))

    def adopt_external_change(self):
        """An import (or anything else in this project) saved the open image behind the window."""
        if not self.project or not self.current: return
        latest=self.project.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(self.current['id'],)).fetchone()
        if latest is None or latest[0]==self.current_revision: return
        if self.dirty: self.resolve_owner_conflict()
        else:
            self.reload_current(); self.set_save_state(tr('Saved')); self.refresh_controls()

    def reload_current(self):
        if not self.current: return
        anns,negative,recovered,revision=self.project.load_document(self.current['id'])
        self.current=dict(self.project.image(self.current['id']))
        self.current_revision=revision
        self.document=Document(anns,negative); self.dirty=recovered
        self.canvas.set_annotations(anns); self.sync_inspector(); self.model.invalidate()

    def team_dialog(self):
        if not self.project: return
        if self.project.setting('team_remote'):
            self.team_client_dialog(); return
        dialog=QDialog(self); dialog.setWindowTitle(tr('Team workspace')); dialog.resize(620,560)
        layout=QVBoxLayout(dialog); layout.addWidget(label(tr('Work together, on your host.'),'cardTitle'))
        if self.current and self.dirty:
            latest=self.project.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(self.current['id'],)).fetchone()[0]
            if latest!=self.current_revision:
                layout.addWidget(label(tr('The current image changed on the team while you were editing.')))
                def resolve_current():
                    dialog.accept(); self.resolve_owner_conflict()
                layout.addWidget(button(tr('Resolve my current image…'),resolve_current))
        info=label(tr('This computer owns the project. Teammates connect with individual reviewer tokens. Stop hosting to disconnect access.')); info.setWordWrap(True); layout.addWidget(info)
        host=QLineEdit('0.0.0.0'); host.setPlaceholderText(tr('Listen address')); port=QLineEdit('8765')
        row=QHBoxLayout(); row.addWidget(label(tr('Listen'))); row.addWidget(host); row.addWidget(label(tr('Port'))); row.addWidget(port); layout.addLayout(row)
        status=label(tr('Hosting is stopped')); layout.addWidget(status)
        def toggle():
            if self.host:
                self.host.stop(); self.host=None; status.setText(tr('Hosting stopped')); start.setText(tr('Start hosting')); return
            if not self.save(): return
            try:
                self.host=TeamServer(self.project.root,host.text().strip(),int(port.text())).start()
                self.project.set_setting('mode','team')
                status.setText(tr('Listening on port {0}. Share your LAN IP with teammates.').format(self.host.server_address[1]))
                start.setText(tr('Stop hosting'))
            except Exception as e: self.fail(tr('Could not start host'),e)
        start=button(tr('Stop hosting') if self.host else tr('Start hosting'),toggle,True); layout.addWidget(start)
        if self.host: status.setText(tr('Hosting on port {0}').format(self.host.server_address[1]))
        layout.addWidget(label(tr('REVIEWERS'),'section')); members=QListWidget(); layout.addWidget(members)
        def refresh():
            members.clear()
            for member in self.project.conn.execute('SELECT id,name,active FROM team_members ORDER BY name'):
                item=QListWidgetItem(member['name']+('' if member['active'] else ' · '+tr('revoked'))); item.setData(Qt.UserRole,member['id']); members.addItem(item)
        def invite():
            name,ok=QInputDialog.getText(dialog,tr('Invite reviewer'),tr('Reviewer name'))
            if not ok: return
            try: access=add_member(self.project.root,name)
            except Exception as e: self.fail(tr('Cannot invite'),e); return
            token_dialog=QDialog(dialog); token_dialog.setWindowTitle(tr('Reviewer access token')); token_layout=QVBoxLayout(token_dialog)
            token_layout.addWidget(label(tr('Share privately with this reviewer. It is displayed only now.')))
            field=QLineEdit(access); field.setReadOnly(True); field.setMinimumWidth(440); token_layout.addWidget(field)
            token_layout.addWidget(button(tr('Close'),token_dialog.accept)); token_dialog.exec(); refresh()
        def revoke():
            item=members.currentItem()
            if not item: return
            if QMessageBox.question(dialog,tr('Revoke access'),tr('Revoke this reviewer token? Their existing work remains in the project.'))!=QMessageBox.Yes: return
            with self.project.conn: self.project.conn.execute('UPDATE team_members SET active=0 WHERE id=?',(item.data(Qt.UserRole),))
            refresh()
        row=QHBoxLayout(); row.addWidget(button(tr('Invite reviewer'),invite)); row.addWidget(button(tr('Revoke selected'),revoke)); layout.addLayout(row); refresh()
        note=label(tr('Built-in desktop hosting uses HTTP on a trusted LAN/VPN. For TLS, use the CLI host command with a certificate.')); note.setWordWrap(True); layout.addWidget(note)
        layout.addWidget(button(tr('Done'),dialog.accept)); dialog.exec()

    def ask_version(self):
        """'mine', 'saved' or None. Kept apart from the resolution so tests can answer it."""
        team=bool(self.host) or self.project.setting('mode')=='team'
        box=QMessageBox(self); box.setWindowTitle(tr('Resolve changed image'))
        box.setText(tr('The team saved a newer version. Choose which version to keep. Previous saved versions remain in project history.') if team else
                    tr('This image was saved again in the project after you started editing it, for example by an import. Choose which version to keep. Previous saved versions remain in project history.'))
        mine=box.addButton(tr('Publish my version') if team else tr('Keep my version'),QMessageBox.AcceptRole)
        theirs=box.addButton(tr('Use team version') if team else tr('Use the saved version'),QMessageBox.DestructiveRole)
        box.addButton(QMessageBox.Cancel); box.exec()
        return 'mine' if box.clickedButton()==mine else 'saved' if box.clickedButton()==theirs else None

    def resolve_owner_conflict(self):
        """Let the user pick a version of the open image. True when the image is saved afterwards."""
        if not self.current or self.resolving: return False
        self.resolving=True
        try:
            choice=self.ask_version()
            if choice=='mine':
                self.current_revision=self.project.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(self.current['id'],)).fetchone()[0]
                return self.save()
            if choice=='saved':
                self.timer.stop(); self.draft_timer.stop(); self.canvas.cancel()
                with self.project.conn: self.project.conn.execute('DELETE FROM drafts WHERE image_id=?',(self.current['id'],))
                self.reload_current(); self.set_save_state(tr('Saved')); self.refresh_controls(); return True
            return False
        finally: self.resolving=False

    def team_client_dialog(self):
        dialog=QDialog(self); dialog.setWindowTitle(tr('Team sync & conflicts')); dialog.resize(630,480); layout=QVBoxLayout(dialog)
        layout.addWidget(label(self.project.setting('name',self.project.root.name),'cardTitle'))
        layout.addWidget(label(self.project.setting('team_remote')))
        conflicts=QListWidget(); layout.addWidget(conflicts)
        for row in self.project.conn.execute('SELECT images.id,images.path FROM team_links JOIN images ON images.id=team_links.image_id WHERE conflict=1'):
            item=QListWidgetItem(Path(row['path']).name); item.setData(Qt.UserRole,row['id']); conflicts.addItem(item)
        for ident,entry in (self.project.setting('team_rejected',{}) or {}).items():
            row=self.project.image(int(ident))
            if row is None: continue
            item=QListWidgetItem(tr('{0} — refused by the host: {1}').format(Path(row['path']).name,entry.get('message','')))
            item.setData(Qt.UserRole,row['id']); conflicts.addItem(item)
        if not conflicts.count(): layout.addWidget(label(tr('No conflicts. Each saved image is synchronized in the background.')))
        def reconnect():
            dialog.accept(); self.join_team()
        layout.addWidget(button(tr('Reconnect with reviewer token…'),reconnect))
        def resolve(keep):
            if self.sync_job or self.job: self.notice(tr('Wait for the current sync to finish.')); return
            if not self.team_client or not conflicts.currentItem(): return
            ident=conflicts.currentItem().data(Qt.UserRole)
            message=tr('Publish your local version over the current team version?') if keep else tr('Use the team version? Your local conflicting version will be replaced.')
            if QMessageBox.question(dialog,tr('Resolve conflict'),message)!=QMessageBox.Yes: return
            root=self.project.root; client=self.team_client
            dialog.accept()
            self.start_job('resolve',lambda cancel,progress:resolve_conflict(root,ident,client,keep))
        row=QHBoxLayout(); row.addWidget(button(tr('Use team version'),lambda:resolve(False))); row.addWidget(button(tr('Publish my version'),lambda:resolve(True))); layout.addLayout(row)
        layout.addWidget(button(tr('Close'),dialog.accept)); dialog.exec()

    def toggle_theme(self):
        self.dark=not self.dark; self.settings.setValue('dark',self.dark); apply_theme(QApplication.instance(),self.dark); self.apply_icons()

    def preferences(self):
        dialog=QDialog(self); dialog.setWindowTitle(tr('Keyboard & preferences')); dialog.resize(530,700); layout=QVBoxLayout(dialog)
        autosave=QCheckBox(tr('Autosave after 700 ms · recovery drafts are always written')); autosave.setChecked(self.settings.value('autosave',True,type=bool)); layout.addWidget(autosave)
        layout.addWidget(label(tr('Space + drag pans. Arrow keys nudge; Shift increases the step.')))
        table=QTableWidget(len(self.bindings),2); table.setHorizontalHeaderLabels([tr('Command'),tr('Shortcut')]); table.horizontalHeader().setStretchLastSection(True); fields={}
        for i,(key,value) in enumerate(self.bindings.items()):
            name=self.actions[key][1].replace('&&','&') if key in self.actions else key.replace('_',' ').title()
            item=QTableWidgetItem(name); item.setFlags(item.flags() & ~Qt.ItemIsEditable); table.setItem(i,0,item)
            editor=QKeySequenceEdit(QKeySequence(value)); editor.setMaximumSequenceLength(1); table.setCellWidget(i,1,editor); fields[key]=editor
        layout.addWidget(table)
        layout.addWidget(button(tr('Toggle light / dark'),self.toggle_theme))
        model=QLineEdit(self.settings.value('sam_model','')); model.setPlaceholderText(tr('Folder with a Segment Anything encoder and decoder (.onnx)'))
        def browse_model():
            path=QFileDialog.getExistingDirectory(dialog,tr('Choose the folder with your Segment Anything encoder and decoder (.onnx)'),model.text())
            if path: model.setText(path)
        row=QHBoxLayout(); row.addWidget(label(tr('Smart polygon model'))); row.addWidget(model,1); row.addWidget(button(tr('Browse…'),browse_model)); layout.addLayout(row)
        layout.addWidget(label(tr('Runs on this computer. Nothing is downloaded or sent anywhere.')))
        language=QComboBox(); language.addItem(tr('System language'),'system')
        for code,name in LANGUAGES.items(): language.addItem(name,code)
        language.setCurrentIndex(max(0,language.findData(self.settings.value('language','system'))))
        row=QHBoxLayout(); row.addWidget(label(tr('Language'))); row.addWidget(language,1); layout.addLayout(row)
        layout.addWidget(label(tr('A new language takes effect the next time Lannotex starts.')))
        buttons=QDialogButtonBox(QDialogButtonBox.Save|QDialogButtonBox.Cancel); layout.addWidget(buttons)
        def accept():
            bindings={k:v.keySequence().toString() for k,v in fields.items()}
            values=[v for v in bindings.values() if v]
            if len(values)!=len(set(values)): QMessageBox.warning(dialog,tr('Shortcut conflict'),tr('Choose unique shortcuts.')); return
            self.bindings=bindings; self.settings.setValue('keys',bindings); self.settings.setValue('autosave',autosave.isChecked())
            self.settings.setValue('language',language.currentData())
            if model.text().strip()!=self.settings.value('sam_model',''):
                self.settings.setValue('sam_model',model.text().strip()); self.assist_cache.clear()
            self.update_action_labels(); dialog.accept()
        buttons.accepted.connect(accept); buttons.rejected.connect(dialog.reject); dialog.exec()

    def closeEvent(self,event):
        """Cancel background work, then save. Closing should never need a second click.

        Only two things keep the window open: a background task that will not stop, and a save
        that actually failed. Both would otherwise lose the user's annotations.
        """
        if self.closing: event.ignore(); return
        self.closing=True
        self.timer.stop(); self.draft_timer.stop(); self.sync_timer.stop()
        for job in (self.job,self.sync_job):
            if job: job.cancel.set()
        # A decode that finishes after this point belongs to nothing; its result must be ignored.
        self.token+=1
        self.cancel_tiles(); self.loader.stop()
        for pool,limit in ((self.thumbnails.pool,3000),(self.tile_pool,5000),(self.assist_pool,30000),(self.pool,8000)):
            pool.clear()
            if not pool.waitForDone(limit):
                self.closing=False
                self.notice(tr('Still finishing a background operation. Close again to retry.'))
                event.ignore(); return
        self.job=None; self.job_kind=''; self.sync_job=None
        # An unfinished polygon is scratch work, never part of the document, so it is dropped
        # rather than blocking the save the way it blocks navigation.
        self.canvas.cancel()
        if not self.save():
            self.closing=False
            self.fail(tr('Cannot close safely'),tr('Saving failed. Your edits remain in this window. Resolve disk space or permissions and try Save again.')); event.ignore(); return
        self.settings.setValue('geometry',self.saveGeometry()); self.settings.setValue('layout',self.pre_focus if self.focus_mode else self.dock_host.saveState())
        if self.host: self.host.stop(); self.host=None
        self.model.detach()
        if self.project: self.project.close(); self.project=None
        QApplication.instance().removeEventFilter(self); event.accept()


def main():
    app=QApplication(sys.argv); app.setOrganizationName('Lannotex'); app.setApplicationName('Lannotex Desktop')
    app.setStyle('Fusion'); app.setWindowIcon(logo())
    install_translations(app)
    window=Main(); window.show()
    # A bounded test must actually enter the Qt event loop and report completion.
    if '--smoke-test' in sys.argv:
        def done():
            target=os.environ.get('LANNOTEX_SMOKE_RESULT')
            if target: atomic_text(target,json.dumps({'version':__version__,'window_visible':window.isVisible(),'qt_event_loop':True}))
            window.close()
        QTimer.singleShot(300,done)
    raise SystemExit(app.exec())
