"""Lannotex Desktop: local project orchestration and native Qt workspace."""
from __future__ import annotations

import json
import os
import sys
import uuid
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QEvent, QModelIndex, QSettings, QSignalBlocker, QSize, Qt, QThreadPool, QTimer, Slot
from PySide6.QtGui import QAction, QColor, QKeySequence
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

from . import __version__
from .canvas import Canvas
from .domain import Annotation, Document, validate_all
from .exporters import EXPORT_FORMATS, analyze, export_project
from .home import PIPELINES, CreateProjectDialog, Home, label_lines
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
TASK_TITLES = {'box':'DETECTION','polygon':'SEGMENTATION','classification':'CLASSIFICATION'}
# Controls whose tooltip repeats a shortcut: (attribute, binding key, tooltip text).
KEYED_TOOLTIPS = [('undo_button','undo','Undo'),('redo_button','redo','Redo'),('fit_button','fit','Fit image'),
                  ('prev_button','previous','Previous image'),('next_image_button','next','Next image'),
                  ('import_button','import','Import a folder of images')]
_PRUNED = False
DEFAULT_KEYS = {'save':'Ctrl+S','save_next':'Ctrl+Return','previous':'Alt+Left','next':'Alt+Right',
                'undo':'Ctrl+Z','redo':'Ctrl+Shift+Z','delete':'Del','cancel':'Esc','finish':'Return',
                'fit':'F','select':'V','box':'B','polygon':'P','duplicate':'Ctrl+D','redraw':'R',
                'vertex':'Shift+Del','focus':'Ctrl+Shift+F','open':'Ctrl+O','import':'Ctrl+I',
                'zoom_in':'Ctrl+=','zoom_out':'Ctrl+-','actual':'Ctrl+1','minimap':'M','grid':'G','palette':'Ctrl+K'}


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
        self.set_save_state('No project'); self.refresh_controls(); self.apply_icons()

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
        self.home_button=button('Home',self.go_home); bar.addWidget(self.home_button)
        brand=QVBoxLayout(); brand.setSpacing(1); brand.addWidget(label('Lannotex','brand')); self.pipeline_title=label('ANNOTATION WORKSPACE'); brand.addWidget(self.pipeline_title)
        bar.addLayout(brand); bar.addSpacing(28)
        self.project_title=label('No project open'); bar.addWidget(self.project_title,1)
        self.new_button=button('New project',self.new_project); bar.addWidget(self.new_button)
        self.open_button=button('Open',self.open_project); bar.addWidget(self.open_button)
        self.team_button=button('Team',self.team_dialog); bar.addWidget(self.team_button)
        self.sync_button=button('Sync',self.sync_team); bar.addWidget(self.sync_button); self.sync_button.hide()
        self.theme_button=button('',self.toggle_theme); self.theme_button.setToolTip('Light / dark theme'); self.theme_button.setAccessibleName('Toggle theme'); bar.addWidget(self.theme_button)
        self.analysis_button=button('Analysis',self.show_analysis); bar.addWidget(self.analysis_button)
        self.export_button=button('Export',self.export_dialog,True); bar.addWidget(self.export_button)
        outer.addWidget(header)
        # Inner main window so panels dock, tab, float and persist within the workspace page only.
        self.dock_host=QMainWindow(); self.dock_host.setWindowFlags(Qt.Widget); self.dock_host.setObjectName('dockHost')
        self.dock_host.setDockOptions(QMainWindow.AnimatedDocks|QMainWindow.AllowTabbedDocks|QMainWindow.AllowNestedDocks)
        # Tabs belong above their panel: at the bottom they read as a status bar and get missed.
        self.dock_host.setTabPosition(Qt.AllDockWidgetAreas,QTabWidget.North)
        self.left=QFrame(); self.left.setObjectName('panel'); left=QVBoxLayout(self.left); left.setContentsMargins(12,10,12,10)
        self.dataset_count=label('0 images'); left.addWidget(self.dataset_count)
        row=QHBoxLayout(); self.import_button=button('Folder',self.import_folder); self.import_button.setToolTip('Import a folder of images (Ctrl+I)'); row.addWidget(self.import_button)
        self.files_button=button('Files',self.import_files); self.files_button.setToolTip('Import image files'); row.addWidget(self.files_button); left.addLayout(row)
        self.search=QLineEdit(); self.search.setPlaceholderText('Search image names…'); self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda:self.filter_timer.start(180)); left.addWidget(self.search)
        self.filter=QComboBox()
        for text,data in [('All images','all'),('Unlabeled','new'),('Labeled','done'),('No targets','empty')]: self.filter.addItem(text,data)
        self.filter.currentIndexChanged.connect(self.filter_images); left.addWidget(self.filter)
        self.model=ImageListModel(self,self.thumbnails); self.images=QListView(); self.images.setModel(self.model)
        self.images.setIconSize(QSize(56,42)); self.model.set_show_thumbnails(self.settings.value('thumbnails',True,type=bool))
        self.images.setUniformItemSizes(True); self.images.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.images.setAccessibleName('Project images'); self.images.selectionModel().currentChanged.connect(self.select_index)
        left.addWidget(self.images,1)
        self.left_hint=label('Images stay on your disk. Nothing is uploaded.'); self.left_hint.setWordWrap(True)
        left.addWidget(self.left_hint)
        self.left.setMinimumWidth(240)
        center=QWidget(); middle=QVBoxLayout(center); middle.setContentsMargins(8,0,8,0); middle.setSpacing(8)
        top=QHBoxLayout(); self.image_title=label('Annotation studio','section'); top.addWidget(self.image_title,1)
        self.save_badge=label('No project','save'); top.addWidget(self.save_badge); middle.addLayout(top)
        tools=QHBoxLayout(); self.tool_buttons={}
        for text,mode,key in [('Select','select','V'),('Box','box','B'),('Polygon','polygon','P')]:
            tool=QToolButton(); tool.setText(f'{text}  {key}'); tool.setCheckable(True); tool.setToolTip(f'{text} tool ({key})'); tool.setProperty('caption',text)
            tool.clicked.connect(lambda checked=False,m=mode:self.set_tool(m)); tools.addWidget(tool); self.tool_buttons[mode]=tool
        self.tool_buttons['select'].setChecked(True)
        tools.addStretch(); self.undo_button=button('',self.undo); self.undo_button.setToolTip('Undo (Ctrl+Z)'); self.undo_button.setAccessibleName('Undo'); tools.addWidget(self.undo_button)
        self.redo_button=button('',self.redo); self.redo_button.setToolTip('Redo (Ctrl+Shift+Z)'); self.redo_button.setAccessibleName('Redo'); tools.addWidget(self.redo_button)
        self.zoom_button=QToolButton(); self.zoom_button.setText('100%'); self.zoom_button.setPopupMode(QToolButton.InstantPopup)
        self.zoom_button.setToolTip('Zoom level'); self.zoom_button.setAccessibleName('Zoom level')
        zooms=QMenu(self.zoom_button)
        for percent in (25,50,100,200,400,800):
            zooms.addAction(f'{percent}%',lambda p=percent:self.canvas.set_source_scale(p/100))
        zooms.addSeparator(); zooms.addAction('Fit image',lambda:self.canvas.fit())
        self.zoom_button.setMenu(zooms); tools.addWidget(self.zoom_button)
        self.fit_button=button('Fit',lambda:self.canvas.fit()); self.fit_button.setToolTip('Fit image (F)'); tools.addWidget(self.fit_button)
        middle.addLayout(tools)
        self.canvas=Canvas(); self.canvas.edited.connect(self.commit); self.canvas.selected.connect(self.selection_changed)
        self.canvas.message.connect(self.notice); self.canvas.zoomed.connect(self.zoom_changed)
        self.canvas.tiles_wanted.connect(self.request_tiles); self.canvas.mode_changed.connect(self.show_tool)
        self.canvas.show_minimap=self.settings.value('minimap',True,type=bool); self.canvas.show_grid=self.settings.value('pixel_grid',True,type=bool)
        middle.addWidget(self.canvas,1)
        footer=QHBoxLayout(); self.prev_button=button('',lambda:self.navigate(-1)); self.prev_button.setToolTip('Previous image (Alt+Left)')
        self.prev_button.setAccessibleName('Previous image'); footer.addWidget(self.prev_button)
        self.position=label('— / —'); footer.addWidget(self.position)
        self.next_image_button=button('',lambda:self.navigate(1)); self.next_image_button.setToolTip('Next image (Alt+Right)')
        self.next_image_button.setAccessibleName('Next image'); footer.addWidget(self.next_image_button)
        footer.addStretch(); self.save_button=button('Save',self.save_now); footer.addWidget(self.save_button)
        self.next_button=button('Save && next→',self.save_next,True); footer.addWidget(self.next_button); middle.addLayout(footer)
        self.dock_host.setCentralWidget(center)
        self.right=QScrollArea(); self.right.setWidgetResizable(True); self.right.setMinimumWidth(260)
        self.right.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inspector=QWidget(); form=QVBoxLayout(inspector); form.setContentsMargins(14,12,14,14); form.setSpacing(10)
        self.label_section=Section('Labels'); form.addWidget(self.label_section)
        labelbar=QHBoxLayout(); self.label_combo=QComboBox(); self.label_combo.setMinimumWidth(100)
        self.label_combo.setToolTip('The label applied to new shapes. Press 1–9 to switch.')
        self.label_combo.currentTextChanged.connect(self.label_changed); labelbar.addWidget(self.label_combo,1)
        self.add_label_button=button('',self.add_label); self.add_label_button.setToolTip('Add a label'); self.add_label_button.setAccessibleName('Add label')
        labelbar.addWidget(self.add_label_button)
        self.label_menu_button=QToolButton(); self.label_menu_button.setText('⋯'); self.label_menu_button.setObjectName('iconOnly')
        self.label_menu_button.setToolTip('Rename or remove this label')
        self.label_menu_button.setAccessibleName('Label actions'); self.label_menu_button.setPopupMode(QToolButton.InstantPopup)
        menu=QMenu(self.label_menu_button)
        self.rename_button=menu.addAction('Rename label…'); self.rename_button.triggered.connect(self.rename_label)
        self.remove_label_button=menu.addAction('Remove label'); self.remove_label_button.triggered.connect(self.remove_label)
        self.label_menu_button.setMenu(menu); labelbar.addWidget(self.label_menu_button)
        self.label_section.add(labelbar)

        self.class_section=Section('Image classes'); form.addWidget(self.class_section)
        self.classes=QListWidget(); self.classes.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.classes.itemChanged.connect(self.class_changed)
        self.classes.currentItemChanged.connect(self.class_focused)
        self.class_section.add(self.classes)
        # Outside the class section: detection and segmentation projects need it too.
        self.negative=QCheckBox('No target objects in this image'); self.negative.toggled.connect(self.negative_changed)
        form.addWidget(self.negative)

        self.object_section=Section('Objects'); form.addWidget(self.object_section)
        self.annotation_list=QListWidget(); self.annotation_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.annotation_list.currentItemChanged.connect(self.annotation_selected)
        self.object_section.add(self.annotation_list)
        self.selection_info=label('Select an object to edit it.'); self.selection_info.setWordWrap(True)
        self.object_section.add(self.selection_info)
        self.geometry_widget=QWidget(); grid=QGridLayout(self.geometry_widget); grid.setContentsMargins(0,0,0,0); self.coordinates=[]
        for i,name in enumerate(['Left %','Top %','Right %','Bottom %']):
            box=QDoubleSpinBox(); box.setRange(0,100); box.setDecimals(3); box.setSingleStep(.1)
            grid.addWidget(label(name),i//2*2,i%2); grid.addWidget(box,i//2*2+1,i%2)
            box.editingFinished.connect(self.geometry_changed); self.coordinates.append(box)
        self.object_section.add(self.geometry_widget); self.geometry_widget.hide()
        editrow=QHBoxLayout(); self.duplicate_button=button('Duplicate',self.duplicate); editrow.addWidget(self.duplicate_button)
        self.redraw_button=button('Redraw',lambda:self.canvas.redraw()); editrow.addWidget(self.redraw_button)
        self.object_section.add(editrow)
        self.delete_button=button('Delete selected',self.delete_selected); self.delete_button.setObjectName('danger')
        self.object_section.add(self.delete_button)
        self.clear_button=button('Clear image annotations',self.clear_annotations); self.object_section.add(self.clear_button)

        # Display settings live in the same column, folded away, rather than in a tab that
        # repeats its own title and hides whatever is not in front.
        self.view_section=Section('Display'); self.view_section.set_open(False); form.addWidget(self.view_section)
        self.view_panel=QWidget(); vp=QVBoxLayout(self.view_panel); vp.setContentsMargins(0,0,0,0); vp.setSpacing(4)
        self.view_section.add(self.view_panel)
        form.addStretch()
        self.right.setWidget(inspector)
        vp.addWidget(label('Annotation overlay','section')); self.opacity=QSlider(Qt.Horizontal); self.opacity.setRange(0,70)
        self.opacity.setValue(self.settings.value('opacity',15,type=int)); self.canvas.opacity=self.opacity.value()/100
        self.opacity.setAccessibleName('Overlay opacity'); self.opacity.setToolTip('How solid annotation fills look')
        self.opacity.valueChanged.connect(self.opacity_changed); vp.addWidget(self.opacity); vp.addSpacing(10)
        vp.addWidget(label('Image adjustments','section'))
        self.adjust_sliders={}
        for key,title,low,high,default in [('brightness','Brightness',-100,100,0),('contrast','Contrast',-100,100,0),('gamma','Gamma',20,300,100)]:
            row=QHBoxLayout(); row.addWidget(label(title)); row.addStretch(); value=label(''); row.addWidget(value); vp.addLayout(row)
            slider=QSlider(Qt.Horizontal); slider.setRange(low,high); slider.setValue(default); slider.setAccessibleName(title)
            slider.valueChanged.connect(self.adjustments_changed); vp.addWidget(slider); self.adjust_sliders[key]=(slider,value,default)
        vp.addWidget(button('Reset adjustments',self.reset_adjustments)); vp.addSpacing(8)
        self.minimap_check=QCheckBox('Minimap when zoomed in'); self.minimap_check.setChecked(self.canvas.show_minimap)
        self.minimap_check.toggled.connect(self.minimap_checked); vp.addWidget(self.minimap_check)
        self.grid_check=QCheckBox('Pixel grid from 1200%'); self.grid_check.setChecked(self.canvas.show_grid)
        self.grid_check.toggled.connect(self.grid_checked); vp.addWidget(self.grid_check)
        vp.addStretch(); self.adjustments_changed()
        self.docks={}
        for key,title,widget,area in [('dataset','Dataset',self.left,Qt.LeftDockWidgetArea),
                                      ('inspector','Inspector',self.right,Qt.RightDockWidgetArea)]:
            dock=QDockWidget(title,self.dock_host); dock.setObjectName(f'dock-{key}'); dock.setWidget(widget)
            dock.setFeatures(QDockWidget.DockWidgetMovable|QDockWidget.DockWidgetFloatable|QDockWidget.DockWidgetClosable)
            self.dock_host.addDockWidget(area,dock); self.docks[key]=dock
        self.dock_host.resizeDocks([self.docks['dataset'],self.docks['inspector']],[280,320],Qt.Horizontal)
        self.default_layout=self.dock_host.saveState()
        wrap=QWidget(); layout=QVBoxLayout(wrap); layout.setContentsMargins(8,8,8,8); layout.addWidget(self.dock_host)
        outer.addWidget(wrap,1); self.setCentralWidget(root)
        self.status=label('Ready · local-only workspace'); self.statusBar().addWidget(self.status,1)
        self.progress=QProgressBar(); self.progress.setMaximumWidth(180); self.progress.hide(); self.statusBar().addPermanentWidget(self.progress)
        self.cancel_button=button('Cancel job',self.cancel_job); self.cancel_button.hide(); self.statusBar().addPermanentWidget(self.cancel_button)

    def _build_menus(self):
        def add(menu,text,slot,key=None):
            action=QAction(text,self); action.triggered.connect(slot); menu.addAction(action)
            if key: self.actions[key]=(action,text,slot)
            return action
        file=self.menuBar().addMenu('Project')
        add(file,'New project…',self.new_project); add(file,'Open project…',self.open_project,'open')
        add(file,'Import image folder…',self.import_folder,'import'); add(file,'Import image files…',self.import_files)
        add(file,'Import annotations…',self.import_annotation_dialog)
        add(file,'Import dataset folder…',lambda:self.import_annotation_dialog(folder=True)); file.addSeparator()
        add(file,'Save',self.save_now,'save'); add(file,'Save && next',self.save_next,'save_next')
        add(file,'Export…',self.export_dialog); add(file,'Backup project…',self.backup_dialog)
        add(file,'Restore backup…',self.restore_dialog); add(file,'Relink current image…',self.relink_dialog)
        add(file,'Project tasks…',self.task_settings)
        edit=self.menuBar().addMenu('Edit')
        for key,text,slot in [('undo','Undo',self.undo),('redo','Redo',self.redo),('duplicate','Duplicate',self.duplicate),
                              ('delete','Delete annotation',self.delete_selected),('redraw','Redraw',self.canvas.redraw),
                              ('vertex','Delete polygon vertex',self.canvas.delete_vertex),('cancel','Cancel drawing',self.canvas.cancel),
                              ('finish','Finish polygon',self.canvas.finish_polygon)]: add(edit,text,slot,key)
        view=self.menuBar().addMenu('View')
        add(view,'Command palette…',self.open_palette,'palette'); view.addSeparator()
        add(view,'Fit image',self.canvas.fit,'fit'); add(view,'Actual pixels (100%)',self.canvas.actual_pixels,'actual')
        add(view,'Zoom in',lambda:self.canvas.zoom_by(1.25),'zoom_in'); add(view,'Zoom out',lambda:self.canvas.zoom_by(1/1.25),'zoom_out')
        add(view,'Show minimap',self.toggle_minimap,'minimap'); add(view,'Show pixel grid',self.toggle_grid,'grid')
        add(view,'Reset image adjustments',self.reset_adjustments)
        add(view,'Show thumbnails in image list',self.toggle_thumbnails); view.addSeparator()
        panels=view.addMenu('Panels')
        for dock in self.docks.values(): panels.addAction(dock.toggleViewAction())
        panels.addSeparator()
        add(panels,'Default layout',lambda:self.apply_layout('default'))
        add(panels,'All panels on the right',lambda:self.apply_layout('right'))
        add(view,'Focus mode',self.toggle_focus,'focus')
        add(view,'Toggle light / dark',self.toggle_theme); add(view,'Analysis',self.show_analysis)
        add(view,'Previous image',lambda:self.navigate(-1),'previous'); add(view,'Next image',lambda:self.navigate(1),'next')
        for mode in ('select','box','polygon'): add(view,mode.title()+' tool',lambda checked=False,m=mode:self.set_tool(m),mode)
        helpmenu=self.menuBar().addMenu('Help'); add(helpmenu,'Keyboard && preferences',self.preferences)
        add(helpmenu,'About Lannotex',self.about)
        self.update_action_labels()

    def about(self):
        QMessageBox.information(self,'Lannotex Desktop',f'Lannotex Desktop {__version__}\nLocal image annotation. No login, telemetry or uploads.\n\nDisplay previews are capped at 2560 px. Geometry uses original dimensions.')

    def update_action_labels(self):
        for key,(action,text,_) in self.actions.items(): action.setText(text+'\t'+self.bindings.get(key,''))
        # Buttons repeat their shortcut, so a remapped key has to reach them as well.
        for mode,tool in self.tool_buttons.items():
            caption=tool.property('caption'); key=self.bindings.get(mode,'')
            tool.setText(f'{caption}  {key}' if key else caption); tool.setToolTip(f'{caption} tool ({key})' if key else f'{caption} tool')
        for name,key,text in KEYED_TOOLTIPS:
            binding=self.bindings.get(key,''); getattr(self,name).setToolTip(f'{text} ({binding})' if binding else text)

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
        self.left_hint.setText('Local cache, shared with your chosen team host.' if remote else 'Images stay on your disk. Nothing is uploaded.')
        self.team_button.setEnabled(opened); self.sync_button.setVisible(remote)
        for b in (self.import_button,self.files_button,self.add_label_button,self.rename_button,self.remove_label_button):
            b.setEnabled(opened and self.job is None and not remote)
        self.label_combo.setEnabled(not remote or ready)
        for b in (self.save_button,self.next_button,self.negative,self.classes,self.annotation_list): b.setEnabled(ready)
        tasks=self.project.setting('tasks',['box','polygon','classification']) if opened else []
        objects=bool(set(tasks)&{'box','polygon'})
        for mode,b in self.tool_buttons.items():
            b.setEnabled(ready and (mode=='select' or mode in tasks)); b.setVisible(objects if mode=='select' else mode in tasks)
        self.pipeline_title.setText(' / '.join(TASK_TITLES[t] for t in tasks if t in TASK_TITLES) if opened else 'ANNOTATION WORKSPACE')
        self.class_section.setVisible('classification' in tasks)
        self.object_section.setVisible(objects)
        classification_only=tasks==['classification']
        # A classification project has no drawing label, but still needs to add, rename and remove classes.
        self.label_section.setVisible(objects or classification_only)
        self.label_section.set_title('Edit classes' if classification_only else 'Labels')
        self.class_section.set_title('Classes' if classification_only else 'Image classes')
        noun='class' if classification_only else 'label'
        self.add_label_button.setToolTip(f'Add a {noun}')
        self.label_menu_button.setToolTip('Rename or remove the highlighted class' if classification_only else 'Rename or remove this label')
        self.rename_button.setText(f'Rename {noun}…'); self.remove_label_button.setText(f'Remove {noun}')
        # No drawing label to choose here; Rename and Remove follow the class highlighted in the list.
        self.label_combo.setVisible(not classification_only)
        self.negative.setVisible(opened)
        self.negative.setText('None of these classes apply' if classification_only else 'No target objects in this image')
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
        except Exception as error: self.fail('Could not create project',error); return
        if self.load_project(dialog.folder) and dialog.mode.currentData()=='team': self.team_dialog()

    def open_project(self):
        folder=QFileDialog.getExistingDirectory(self,'Open project folder',self.settings.value('last_project',''))
        if folder: self.load_project(folder)

    def open_recent(self, folder):
        self.load_project(folder)

    def load_project(self, folder, create=False, client=None):
        if self.sync_job: self.notice('Wait for the current team sync before switching.'); return False
        if self.host and Path(folder).resolve()!=self.project.root:
            self.notice('Stop hosting from Team before switching projects.'); return False
        if self.job: self.notice('Finish or cancel the background job before switching projects.'); return False
        if not self.save(): return False
        try: next_project=Project(folder,create=create)
        except Exception as error: self.fail('Cannot open project',error); return False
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
        self.image_title.setText('Annotation studio'); self.image_title.setToolTip(''); self.position.setText('— / —')
        self.project_title.setText(self.project.root.name); self.project_title.setToolTip(str(self.project.root))
        self.settings.setValue('last_project',str(self.project.root))
        recent=self.settings.value('recent_projects',[],type=list)
        recent=[str(self.project.root)]+[p for p in recent if p!=str(self.project.root)]
        self.settings.setValue('recent_projects',recent[:12]); self.home.refresh(recent[:12])
        self.pages.setCurrentWidget(self.workspace)
        self.search.blockSignals(True); self.search.clear(); self.search.blockSignals(False)
        self.filter.blockSignals(True); self.filter.setCurrentIndex(0); self.filter.blockSignals(False)
        # Set the badge first: opening the first image may replace it with "Recovered draft".
        self.set_save_state('Saved'); self.refresh_labels(); self.refresh_images(); self.refresh_controls()
        self.notice(f'Project open. Corrected the stored size of {repaired:,} rotated TIFF images.' if repaired
                    else 'Project open. Add labels, import images, and start annotating.')
        if self.team_client: self.sync_timer.start()
        return True

    def go_home(self):
        if not self.save(): return
        self.canvas.cancel(); self.home.refresh(self.settings.value('recent_projects',[],type=list)); self.pages.setCurrentWidget(self.home)

    def refresh_images(self):
        self.model.refresh(self.project,self.search.text(),self.filter.currentData())
        total=self.project.query(count=True) if self.project else 0
        self.dataset_count.setText(f'{total:,} images · {self.model.total:,} shown')
        if self.current is not None: self.show_row(self.model.row_of(self.current['id']))
        elif self.model.total: self.images.setCurrentIndex(self.model.index(0))
        else:
            self.canvas.empty_title='Ready for your images'
            self.canvas.empty_detail='Import a folder or select image files using the dataset panel.'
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
        self.canvas.empty_title='Loading image…'; self.canvas.empty_detail=Path(record['path']).name
        self.canvas.set_image(None); self.canvas.set_annotations(annotations)
        self.image_title.setText(Path(record['path']).name); self.image_title.setToolTip(str(self.project.resolve(record['path'])))
        self.position.setText(f'{row+1:,} / {self.model.total:,}' if row>=0 else f'— / {self.model.total:,}')
        self.set_save_state('Recovered draft' if recovered else 'Saved'); self.sync_inspector(); self.refresh_controls()
        path=self.project.resolve(record['path'])
        if self.team_client and not path.is_file():
            if self.job: self.notice('Wait for the current operation, then select the image again.'); self.loading=False; return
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
        self.notice(f"{self.current['width']} × {self.current['height']} px · full-resolution coordinates · local project")
        if self.dirty and self.settings.value('autosave',True,type=bool): self.timer.start(700)
        self.prefetch_neighbors()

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
            self.notice(f'Showing the preview at this zoom: {error}'); return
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
        self.notice(f'Showing the preview at this zoom: {error}')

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
        self.loading=False; self.canvas.empty_title='Image unavailable'
        self.canvas.empty_detail='Project → Relink current image to locate the original file.\n'+error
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
            self.notice('Finish or cancel the current drawing before saving or leaving this image.'); return False
        if not self.project or not self.current or not self.dirty: return True
        self.timer.stop(); self.draft_timer.stop(); self.set_save_state('Saving…')
        try:
            self.project.save_annotations(self.current['id'],self.document.annotations,self.document.negative,
                                          expected_revision=self.current_revision)
            self.current_revision=self.project.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(self.current['id'],)).fetchone()[0]
        except Exception as error:
            # The pending draft write was cancelled above; without it a crash now would lose the edit.
            self.flush_draft()
            self.set_save_state('Save failed · retry'); self.notice(f'Save failed: {error}. Your edits are still open.')
            if isinstance(error,ConflictError):
                if self.project.setting('team_remote'):
                    with self.project.conn: self.project.conn.execute('UPDATE team_links SET conflict=1 WHERE image_id=?',(self.current['id'],))
                # Without a way to choose a version here, the image could never be saved or left.
                elif not self.resolving: return self.resolve_owner_conflict()
            return False
        self.dirty=False; self.set_save_state('Saved locally · queued' if self.project.setting('team_remote') else 'Saved')
        # Under a status filter the saved image may leave the list, which shifts every row after it.
        if self.model.status!='all': self.refresh_images()
        else: self.model.invalidate()
        return True

    def commit(self,annotations,negative=False):
        if not self.current or self.loading or self.canvas.image is None: return
        errors=validate_all(annotations,set(self.canvas.colors),negative)
        allowed=set(self.project.setting('tasks',['box','polygon','classification']))
        old_ids={a.id for a in self.document.annotations}
        if any(a.kind not in allowed and a.id not in old_ids for a in annotations): errors.append('This annotation type is not enabled in the project pipeline')
        if errors: self.notice(errors[0]); return
        if self.document.change(annotations,negative): self.document_changed()

    def document_changed(self):
        self.dirty=True
        self.canvas.set_annotations(self.document.annotations)
        self.sync_inspector(); self.refresh_controls(); self.set_save_state('Unsaved')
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
            self.set_save_state('Draft write failed'); self.notice(f'Keep this window open: {error}')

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
        if mode!='select' and mode not in self.project.setting('tasks',['box','polygon','classification']): return
        self.canvas.set_mode(mode)
        for m,b in self.tool_buttons.items(): b.setChecked(m==mode)
        hints={'select':'Drag to move · corner handles resize · arrow keys nudge · double-click an edge to add a vertex',
               'box':'Drag across an object to draw a box · Escape cancels',
               'polygon':'Click each vertex · Enter finishes · Escape cancels'}
        self.notice(hints[mode])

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
        name,ok=QInputDialog.getText(self,'Add label','Label name')
        if ok and name.strip():
            try: self.project.add_label(name,COLORS[len(self.canvas.colors)%len(COLORS)])
            except Exception as e: self.fail('Cannot add label',e); return
            # Choosing the new label must not relabel the shape that happens to be selected.
            self.refresh_labels(); self.guard=True; self.label_combo.setCurrentText(name.strip()); self.guard=False
            self.canvas.label=self.label_combo.currentText()

    def target_label(self):
        """The label Rename and Remove act on: the drawing label, or the highlighted class when there is none."""
        if self.project.setting('tasks',['box','polygon','classification'])!=['classification']: return self.label_combo.currentText()
        item=self.classes.currentItem()
        if item is None: self.notice('Highlight a class in the list first.'); return ''
        return item.text()

    def rename_label(self):
        if not self.project or self.job or self.project.setting('team_remote'): return
        old=self.target_label()
        if not old: return
        if self.host: self.fail('Stop hosting first','Taxonomy changes require stopping team hosting so no review changes during the rename.'); return
        new,ok=QInputDialog.getText(self,'Rename label','New name · updates every annotation',text=old)
        if not ok or new.strip()==old: return
        if not self.save(): return
        try: self.project.rename_label(old,new)
        except Exception as e: self.fail('Cannot rename label',e); return
        if self.current:
            anns,negative,_,self.current_revision=self.project.load_document(self.current['id']); self.document=Document(anns,negative); self.canvas.set_annotations(anns)
        self.refresh_labels(); self.refresh_controls()

    def remove_label(self):
        if not self.project or self.job or self.project.setting('team_remote') or not self.save(): return
        if self.host: self.fail('Stop hosting first','Stop team hosting before removing a label.'); return
        name=self.target_label()
        if not name: return
        try: self.project.remove_label(name)
        except Exception as e: self.fail('Cannot remove label',e); return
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
            item=QListWidgetItem(f'{i:02d}   {a.label}\n{a.kind.title()}'+(f' · {len(a.geometry)} vertices' if a.kind=='polygon' else ''))
            item.setData(Qt.UserRole,a.id); self.annotation_list.addItem(item)
            if a.id==selected: self.annotation_list.setCurrentItem(item)
        self.guard=False; self.selection_changed(selected)
        count=self.annotation_list.count()
        fit_list(self.annotation_list,visible_rows=6)
        self.annotation_list.setVisible(bool(count))  # an empty list is just an empty box
        self.object_section.set_title(f'Objects · {count}' if count else 'Objects')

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
            if QMessageBox.question(self,'Mark no targets','Clear annotations and mark this image as containing no targets? This can be undone.')!=QMessageBox.Yes:
                self.sync_inspector(); return
        self.commit([] if checked else self.document.annotations,checked)

    def describe(self,a):
        """Size in real pixels is what a labeller checks; the internal id is not."""
        if not self.current: return a.kind.title()
        width,height=self.current['width'],self.current['height']
        if a.kind=='box':
            x0,y0,x1,y1=a.geometry
            return f'Box · {round((x1-x0)*width)} × {round((y1-y0)*height)} px'
        if a.kind=='polygon':
            xs=[p[0] for p in a.geometry]; ys=[p[1] for p in a.geometry]
            span=f'{round((max(xs)-min(xs))*width)} × {round((max(ys)-min(ys))*height)} px'
            return f'Polygon · {len(a.geometry)} vertices · {span}'
        return a.kind.title()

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
        else: self.selection_info.setText('Select an object to edit it.')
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
        if QMessageBox.question(self,'Clear annotations','Clear this image and return it to unlabeled? You can undo this action.')==QMessageBox.Yes:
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
        path=QFileDialog.getExistingDirectory(self,'Import image folder')
        if path: self.start_import([path])

    def import_files(self):
        if not self.project or self.job: return
        paths,_=QFileDialog.getOpenFileNames(self,'Import images','',IMAGE_FILTER)
        if paths: self.start_import(paths)

    def start_import(self,paths):
        if self.project.setting('team_remote'): self.notice('Import images on the project host.'); return
        root=self.project.root
        self.start_job('import',lambda cancel,progress:import_images(root,paths,cancel,progress))

    def import_annotation_dialog(self,folder=False):
        if not self.project or self.job or self.project.setting('team_remote'): return
        if folder: path=QFileDialog.getExistingDirectory(self,'Import a LabelMe, COCO, YOLO or Pascal VOC folder (subfolders included)')
        else: path,_=QFileDialog.getOpenFileName(self,'Import LabelMe or COCO JSON, Pascal VOC XML, YOLO data.yaml or native annotations.jsonl','','Annotations (*.json *.jsonl *.xml *.yaml *.yml *.JSON *.JSONL *.XML *.YAML *.YML);;All files (*)')
        if path and self.save():
            root=self.project.root; self.start_job('annotations',lambda cancel,progress:import_annotations(root,path,cancel,progress))

    def start_job(self,kind,function):
        if self.job: return
        self.job_kind=kind; self.job=Job(function)
        self.job.events.progress.connect(self.job_progress); self.job.events.result.connect(self.job_result)
        self.job.events.error.connect(self.job_error); self.job.events.finished.connect(self.job_finished)
        self.progress.setRange(0,0); self.progress.show(); self.cancel_button.show(); self.refresh_controls()
        self.notice(f'{kind.title()} running…'); self.pool.start(self.job)

    @Slot(int,str)
    def job_progress(self,value,message):
        if self.job_kind=='export': self.progress.setRange(0,100); self.progress.setValue(value)
        self.notice(message)

    @Slot(object)
    def job_result(self,result):
        if self.job_kind in ('import','annotations'):
            self.refresh_images(); self.refresh_labels(); self.adopt_external_change()
            text=f"Imported {result['added']:,} images"+(' · cancelled' if result.get('cancelled') else '')
            shapes=result.get('skipped_shapes') or {}
            adjusted=result.get('adjusted_shapes') or {}
            details=[]
            for title,counts in (('Shapes adjusted',adjusted),('Shapes skipped',shapes)):
                if counts: details.append(title+':\n'+'\n'.join(f'  {n:,} × {reason}' for reason,n in sorted(counts.items())))
            if result.get('errors'): details.append('\n'.join(result['errors']))
            if details: self.show_report('Import summary',text+'\n\n'+'\n\n'.join(details))
            self.notice(text)
        elif self.job_kind=='export':
            parts=[f"Included: {result['included']}",f"Skipped images: {result['skipped']}"]
            for key,text in (('unlabeled_included','Unlabeled images included'),
                             ('unlabeled','Unlabeled images left out'),
                             ('excluded','Images left out, nothing this format can hold'),
                             ('unsupported_annotations','Annotations unsupported by this format')):
                if result.get(key): parts.append(f'{text}: {result[key]}')
            if result.get('split'): parts.append('Split: '+', '.join(f'{k} {v}' for k,v in result['split'].items()))
            parts.append(f"Cancelled: {result.get('cancelled',False)}")
            self.show_report('Export summary','\n'.join(parts)+f"\n\n{result['path']}\n\n"+'\n'.join(result['errors']+result.get('warnings',[])))
        elif self.job_kind=='analysis': self.analysis_result(result)
        elif self.job_kind=='backup': self.notice(f'Backup saved: {result}')
        elif self.job_kind=='join': self.pending_team=result
        elif self.job_kind=='download':
            token,path=result
            if token==self.token: self.loader.request(token,path)
            elif self.current and self.canvas.image is None: self.pending_image_retry=True
        elif self.job_kind=='resolve':
            self.reload_current(); self.notice('Conflict resolved; project history retains the save.')

    @Slot(str)
    def job_error(self,error):
        if self.job_kind=='download': self.image_failed(self.token,error)
        else: self.fail('Background operation failed',error)

    @Slot()
    def job_finished(self):
        self.job=None; self.job_kind=''; self.progress.hide(); self.cancel_button.hide(); self.refresh_controls()
        if self.pending_team:
            root,client=self.pending_team; self.pending_team=None; self.load_project(root,client=client)
        elif getattr(self,'pending_image_retry',False):
            self.pending_image_retry=False; self.select_index(self.images.currentIndex())

    def cancel_job(self):
        if self.job: self.job.cancel.set(); self.notice('Cancelling after the current file…')

    def export_dialog(self):
        if not self.project or self.job or not self.save(): return
        format_name,ok=QInputDialog.getItem(self,'Export annotations','Editable local export format',
                                          EXPORT_FORMATS,0,False)
        if not ok: return
        split=False
        if format_name.startswith('YOLO'):
            answer=QMessageBox.question(self,'Split the dataset?',
                                        'Divide the export into train, val and test (80/10/10)?\n\n'
                                        'Choose No to put every image in one set.',
                                        QMessageBox.Yes|QMessageBox.No,QMessageBox.Yes)
            split=answer==QMessageBox.Yes
        path=QFileDialog.getExistingDirectory(self,'Choose export destination')
        if path:
            root=self.project.root
            self.start_job('export',lambda cancel,progress:export_project(root,path,format_name,cancel,progress,split=split))

    def show_analysis(self):
        if self.project and not self.job and self.save():
            root=self.project.root; self.start_job('analysis',lambda cancel,progress:analyze(root,cancel,progress))

    def analysis_result(self,result):
        dialog=QDialog(self); dialog.setWindowTitle('Dataset analysis'); dialog.resize(760,620)
        layout=QVBoxLayout(dialog); layout.addWidget(label('Dataset overview','brand'))
        layout.addWidget(label(f"{result['total']:,} images   ·   {result['labeled']:,} labeled   ·   {result['unlabeled']:,} unlabeled   ·   {result['negative']:,} no targets"))
        bar=QProgressBar(); bar.setRange(0,max(1,result['total'])); bar.setValue(result['labeled']+result['negative']); layout.addWidget(bar)
        layout.addWidget(label(f"{result['boxes']} boxes   ·   {result['polygons']} polygons   ·   {result['classes']} classes   ·   {result['drafts']} recovery drafts"))
        table=QTableWidget(len(result['distribution']),2); table.setHorizontalHeaderLabels(['Label','Annotation count']); table.horizontalHeader().setStretchLastSection(True)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        for i,(name,count) in enumerate(sorted(result['distribution'].items(),key=lambda x:-x[1])):
            table.setItem(i,0,QTableWidgetItem(name)); table.setItem(i,1,QTableWidgetItem(str(count)))
        layout.addWidget(table); issues=QTextEdit(); issues.setReadOnly(True); issues.setPlainText('\n'.join(result['problems']) or 'No annotation-validation problems or missing images found.'); layout.addWidget(issues)
        layout.addWidget(button('Close',dialog.accept)); dialog.exec()

    def show_report(self,title,text):
        dialog=QDialog(self); dialog.setWindowTitle(title); dialog.resize(720,460); layout=QVBoxLayout(dialog)
        report=QTextEdit(); report.setReadOnly(True); report.setPlainText(text); layout.addWidget(report)
        layout.addWidget(button('Close',dialog.accept)); dialog.exec()

    def backup_dialog(self):
        if not self.project or self.job or not self.save(): return
        path,_=QFileDialog.getSaveFileName(self,'Backup project database',str(self.project.root.parent/(self.project.root.name+'.sqlite3')),'Project backup (*.sqlite3)')
        if not path: return
        root=self.project.root
        def backup(cancel,progress):
            project=Project(root,create=False)
            try: project.backup(path); return path
            finally: project.close()
        self.start_job('backup',backup)

    def restore_dialog(self):
        if self.job or not self.save(): return
        path,_=QFileDialog.getOpenFileName(self,'Choose backup','','Project backup (*.sqlite3)')
        if not path: return
        folder=QFileDialog.getExistingDirectory(self,'Restore into a new project folder')
        if not folder: return
        try: restored=Project.restore(path,folder); restored.close()
        except Exception as e: self.fail('Restore failed',e); return
        self.load_project(folder)

    def relink_dialog(self):
        if not self.current or not self.save(): return
        path,_=QFileDialog.getOpenFileName(self,'Locate this image','',IMAGE_FILTER)
        if not path: return
        try:
            w,h=stored_size(path)
            self.project.relink(self.current['id'],path,w,h)
            self.current=dict(self.project.image(self.current['id'])); self.token+=1; self.loading=True
            self.loader.request(self.token,path); self.model.invalidate()
            self.image_title.setText(Path(self.current['path']).name); self.image_title.setToolTip(str(self.project.resolve(self.current['path'])))
        except Exception as e: self.fail('Relink failed',e)

    def task_settings(self):
        if not self.project or not self.save(): return
        if self.project.setting('team_remote') or self.host:
            self.notice('Pipeline settings are managed on the host while team hosting is stopped.'); return
        dialog=QDialog(self); dialog.setWindowTitle('Project tasks'); layout=QVBoxLayout(dialog)
        layout.addWidget(label('Enable any combination of tasks. Existing annotations are retained.'))
        tasks=self.project.setting('tasks',['box','polygon','classification']); boxes={}
        for key,title in [('box','Bounding-box detection'),('polygon','Polygon segmentation'),('classification','Multi-label classification')]:
            box=QCheckBox(title); box.setChecked(key in tasks); boxes[key]=box; layout.addWidget(box)
        buttons=QDialogButtonBox(QDialogButtonBox.Save|QDialogButtonBox.Cancel); buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
        if dialog.exec()==QDialog.Accepted:
            tasks=[key for key,box in boxes.items() if box.isChecked()]
            if not tasks: self.fail('Choose a pipeline','Enable at least one task.'); return
            used={row[0] for row in self.project.conn.execute("SELECT DISTINCT json_extract(data,'$.kind') FROM annotations")}
            if used-set(tasks): self.fail('Existing annotations use this task','Export or remove those annotations before disabling their task.'); return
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
        self.label_combo.setCurrentIndex(index); self.notice(f'Label {index+1}: {self.label_combo.currentText()}')
        return True

    def toggle_thumbnails(self):
        self.model.set_show_thumbnails(not self.model.show_thumbnails); self.settings.setValue('thumbnails',self.model.show_thumbnails)

    def open_palette(self):
        commands=[c for c in menu_commands(self.menuBar()) if not c[0].startswith('Command palette')]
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
        dialog=QDialog(self); dialog.setWindowTitle('Join a team project'); dialog.resize(580,420)
        layout=QVBoxLayout(dialog); layout.addWidget(label('Connect to your project host','cardTitle'))
        url=QLineEdit(); url.setPlaceholderText('http://192.168.1.20:8765 or https://your-host')
        token=QLineEdit(); token.setPlaceholderText('Your reviewer access token'); token.setEchoMode(QLineEdit.Password)
        folder=QLineEdit(); folder.setPlaceholderText('Local project cache folder')
        for title,widget in [('Host address',url),('Access token',token),('Local cache',folder)]: layout.addWidget(label(title)); layout.addWidget(widget)
        if self.project and self.project.setting('team_remote'):
            url.setText(self.project.setting('team_remote')); folder.setText(str(self.project.root))
        def browse():
            path=QFileDialog.getExistingDirectory(dialog,'Choose a private local project cache folder')
            if path: folder.setText(path)
        layout.addWidget(button('Choose local folder…',browse))
        info=label('Images are downloaded from your chosen host as you open them. Tokens stay in memory. Use HTTPS or a trusted LAN/VPN.'); info.setWordWrap(True); layout.addWidget(info)
        buttons=QDialogButtonBox(QDialogButtonBox.Cancel); buttons.addButton('Connect',QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
        if dialog.exec()!=QDialog.Accepted: return
        try:
            client=TeamClient(url.text().strip(),token.text().strip())
            if not token.text().strip() or not folder.text().strip(): raise ValueError('Enter your token and a local cache folder')
            root=Path(folder.text()).resolve()
            if (root/'project.sqlite3').exists():
                check=Project(root,create=False)
                try:
                    if check.setting('team_remote')!=client.url: raise ValueError('Choose a new cache folder or the cache for this host')
                finally: check.close()
            elif root.exists() and any(root.iterdir()): raise ValueError('Use an empty folder for a new team cache')
        except Exception as e: self.fail('Cannot connect',e); return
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
        self.sync_button.setText('Syncing…'); self.pool.start(self.sync_job)

    @Slot(object)
    def sync_result(self,result):
        current_id=self.current['id'] if self.current else None
        # Do not reset list selection on every timer tick.
        if self.model.total!=self.project.query(self.search.text(),self.filter.currentData(),count=True): self.refresh_images()
        else: self.model.invalidate()
        self.refresh_labels()
        if current_id in result['changed'] and not self.dirty: self.reload_current()
        if result['conflicts']:
            self.notice(f"{len(result['conflicts'])} image conflict(s). Open Team → resolve to choose a version.")
            self.sync_button.setText('Resolve conflicts')
        elif result.get('rejected'):
            # The host refused a save; it is not retried until edited, so say why and where to settle it.
            first=result['rejected'][0]
            self.notice(f"The host refused {len(result['rejected'])} save(s): {first['message']} Open Team to settle them.")
            self.sync_button.setText('Resolve conflicts')
        else:
            queued=self.project.conn.execute('SELECT COUNT(*) FROM team_links WHERE dirty=1').fetchone()[0]
            skipped=result.get('skipped') or []
            self.notice('Team synced · '+result['meta']['reviewer']+(f" · {len(skipped)} image(s) could not be fetched: {skipped[0]['message']}" if skipped else ''))
            if not self.dirty: self.set_save_state('Queued for sync' if queued else 'Synced to team')

    @Slot(str)
    def sync_error(self,error):
        self.notice(f'Team offline / sync failed: {error}. Local work is retained.')
        self.sync_button.setText('Retry sync')

    @Slot()
    def sync_finished(self):
        self.sync_job=None
        if self.sync_button.text()=='Syncing…': self.sync_button.setText('Sync')

    def adopt_external_change(self):
        """An import (or anything else in this project) saved the open image behind the window."""
        if not self.project or not self.current: return
        latest=self.project.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(self.current['id'],)).fetchone()
        if latest is None or latest[0]==self.current_revision: return
        if self.dirty: self.resolve_owner_conflict()
        else:
            self.reload_current(); self.set_save_state('Saved'); self.refresh_controls()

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
        dialog=QDialog(self); dialog.setWindowTitle('Team workspace'); dialog.resize(620,560)
        layout=QVBoxLayout(dialog); layout.addWidget(label('Work together, on your host.','cardTitle'))
        if self.current and self.dirty:
            latest=self.project.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(self.current['id'],)).fetchone()[0]
            if latest!=self.current_revision:
                layout.addWidget(label('The current image changed on the team while you were editing.'))
                def resolve_current():
                    dialog.accept(); self.resolve_owner_conflict()
                layout.addWidget(button('Resolve my current image…',resolve_current))
        info=label('This computer owns the project. Teammates connect with individual reviewer tokens. Stop hosting to disconnect access.'); info.setWordWrap(True); layout.addWidget(info)
        host=QLineEdit('0.0.0.0'); host.setPlaceholderText('Listen address'); port=QLineEdit('8765')
        row=QHBoxLayout(); row.addWidget(label('Listen')); row.addWidget(host); row.addWidget(label('Port')); row.addWidget(port); layout.addLayout(row)
        status=label('Hosting is stopped'); layout.addWidget(status)
        def toggle():
            if self.host:
                self.host.stop(); self.host=None; status.setText('Hosting stopped'); start.setText('Start hosting'); return
            if not self.save(): return
            try:
                self.host=TeamServer(self.project.root,host.text().strip(),int(port.text())).start()
                self.project.set_setting('mode','team')
                status.setText(f'Listening on port {self.host.server_address[1]}. Share your LAN IP with teammates.')
                start.setText('Stop hosting')
            except Exception as e: self.fail('Could not start host',e)
        start=button('Stop hosting' if self.host else 'Start hosting',toggle,True); layout.addWidget(start)
        if self.host: status.setText(f'Hosting on port {self.host.server_address[1]}')
        layout.addWidget(label('REVIEWERS','section')); members=QListWidget(); layout.addWidget(members)
        def refresh():
            members.clear()
            for member in self.project.conn.execute('SELECT id,name,active FROM team_members ORDER BY name'):
                item=QListWidgetItem(member['name']+('' if member['active'] else ' · revoked')); item.setData(Qt.UserRole,member['id']); members.addItem(item)
        def invite():
            name,ok=QInputDialog.getText(dialog,'Invite reviewer','Reviewer name')
            if not ok: return
            try: access=add_member(self.project.root,name)
            except Exception as e: self.fail('Cannot invite',e); return
            token_dialog=QDialog(dialog); token_dialog.setWindowTitle('Reviewer access token'); token_layout=QVBoxLayout(token_dialog)
            token_layout.addWidget(label('Share privately with this reviewer. It is displayed only now.'))
            field=QLineEdit(access); field.setReadOnly(True); field.setMinimumWidth(440); token_layout.addWidget(field)
            token_layout.addWidget(button('Close',token_dialog.accept)); token_dialog.exec(); refresh()
        def revoke():
            item=members.currentItem()
            if not item: return
            if QMessageBox.question(dialog,'Revoke access','Revoke this reviewer token? Their existing work remains in the project.')!=QMessageBox.Yes: return
            with self.project.conn: self.project.conn.execute('UPDATE team_members SET active=0 WHERE id=?',(item.data(Qt.UserRole),))
            refresh()
        row=QHBoxLayout(); row.addWidget(button('Invite reviewer',invite)); row.addWidget(button('Revoke selected',revoke)); layout.addLayout(row); refresh()
        note=label('Built-in desktop hosting uses HTTP on a trusted LAN/VPN. For TLS, use the CLI host command with a certificate.'); note.setWordWrap(True); layout.addWidget(note)
        layout.addWidget(button('Done',dialog.accept)); dialog.exec()

    def ask_version(self):
        """'mine', 'saved' or None. Kept apart from the resolution so tests can answer it."""
        team=bool(self.host) or self.project.setting('mode')=='team'
        box=QMessageBox(self); box.setWindowTitle('Resolve changed image')
        box.setText('The team saved a newer version. Choose which version to keep. Previous saved versions remain in project history.' if team else
                    'This image was saved again in the project after you started editing it, for example by an import. Choose which version to keep. Previous saved versions remain in project history.')
        mine=box.addButton('Publish my version' if team else 'Keep my version',QMessageBox.AcceptRole)
        theirs=box.addButton('Use team version' if team else 'Use the saved version',QMessageBox.DestructiveRole)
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
                self.reload_current(); self.set_save_state('Saved'); self.refresh_controls(); return True
            return False
        finally: self.resolving=False

    def team_client_dialog(self):
        dialog=QDialog(self); dialog.setWindowTitle('Team sync & conflicts'); dialog.resize(630,480); layout=QVBoxLayout(dialog)
        layout.addWidget(label(self.project.setting('name',self.project.root.name),'cardTitle'))
        layout.addWidget(label(self.project.setting('team_remote')))
        conflicts=QListWidget(); layout.addWidget(conflicts)
        for row in self.project.conn.execute('SELECT images.id,images.path FROM team_links JOIN images ON images.id=team_links.image_id WHERE conflict=1'):
            item=QListWidgetItem(Path(row['path']).name); item.setData(Qt.UserRole,row['id']); conflicts.addItem(item)
        for ident,entry in (self.project.setting('team_rejected',{}) or {}).items():
            row=self.project.image(int(ident))
            if row is None: continue
            item=QListWidgetItem(f"{Path(row['path']).name} — refused by the host: {entry.get('message','')}")
            item.setData(Qt.UserRole,row['id']); conflicts.addItem(item)
        if not conflicts.count(): layout.addWidget(label('No conflicts. Each saved image is synchronized in the background.'))
        def reconnect():
            dialog.accept(); self.join_team()
        layout.addWidget(button('Reconnect with reviewer token…',reconnect))
        def resolve(keep):
            if self.sync_job or self.job: self.notice('Wait for the current sync to finish.'); return
            if not self.team_client or not conflicts.currentItem(): return
            ident=conflicts.currentItem().data(Qt.UserRole)
            message='Publish your local version over the current team version?' if keep else 'Use the team version? Your local conflicting version will be replaced.'
            if QMessageBox.question(dialog,'Resolve conflict',message)!=QMessageBox.Yes: return
            root=self.project.root; client=self.team_client
            dialog.accept()
            self.start_job('resolve',lambda cancel,progress:resolve_conflict(root,ident,client,keep))
        row=QHBoxLayout(); row.addWidget(button('Use team version',lambda:resolve(False))); row.addWidget(button('Publish my version',lambda:resolve(True))); layout.addLayout(row)
        layout.addWidget(button('Close',dialog.accept)); dialog.exec()

    def toggle_theme(self):
        self.dark=not self.dark; self.settings.setValue('dark',self.dark); apply_theme(QApplication.instance(),self.dark); self.apply_icons()

    def preferences(self):
        dialog=QDialog(self); dialog.setWindowTitle('Keyboard & preferences'); dialog.resize(530,700); layout=QVBoxLayout(dialog)
        autosave=QCheckBox('Autosave after 700 ms · recovery drafts are always written'); autosave.setChecked(self.settings.value('autosave',True,type=bool)); layout.addWidget(autosave)
        layout.addWidget(label('Space + drag pans. Arrow keys nudge; Shift increases the step.'))
        table=QTableWidget(len(self.bindings),2); table.setHorizontalHeaderLabels(['Command','Shortcut']); table.horizontalHeader().setStretchLastSection(True); fields={}
        for i,(key,value) in enumerate(self.bindings.items()):
            item=QTableWidgetItem(key.replace('_',' ').title()); item.setFlags(item.flags() & ~Qt.ItemIsEditable); table.setItem(i,0,item)
            editor=QKeySequenceEdit(QKeySequence(value)); editor.setMaximumSequenceLength(1); table.setCellWidget(i,1,editor); fields[key]=editor
        layout.addWidget(table)
        layout.addWidget(button('Toggle light / dark',self.toggle_theme))
        buttons=QDialogButtonBox(QDialogButtonBox.Save|QDialogButtonBox.Cancel); layout.addWidget(buttons)
        def accept():
            bindings={k:v.keySequence().toString() for k,v in fields.items()}
            values=[v for v in bindings.values() if v]
            if len(values)!=len(set(values)): QMessageBox.warning(dialog,'Shortcut conflict','Choose unique shortcuts.'); return
            self.bindings=bindings; self.settings.setValue('keys',bindings); self.settings.setValue('autosave',autosave.isChecked()); self.update_action_labels(); dialog.accept()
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
        for pool,limit in ((self.thumbnails.pool,3000),(self.tile_pool,5000),(self.pool,8000)):
            pool.clear()
            if not pool.waitForDone(limit):
                self.closing=False
                self.notice('Still finishing a background operation. Close again to retry.')
                event.ignore(); return
        self.job=None; self.job_kind=''; self.sync_job=None
        # An unfinished polygon is scratch work, never part of the document, so it is dropped
        # rather than blocking the save the way it blocks navigation.
        self.canvas.cancel()
        if not self.save():
            self.closing=False
            self.fail('Cannot close safely','Saving failed. Your edits remain in this window. Resolve disk space or permissions and try Save again.'); event.ignore(); return
        self.settings.setValue('geometry',self.saveGeometry()); self.settings.setValue('layout',self.pre_focus if self.focus_mode else self.dock_host.saveState())
        if self.host: self.host.stop(); self.host=None
        self.model.detach()
        if self.project: self.project.close(); self.project=None
        QApplication.instance().removeEventFilter(self); event.accept()


def main():
    app=QApplication(sys.argv); app.setOrganizationName('Lannotex'); app.setApplicationName('Lannotex Desktop')
    app.setStyle('Fusion'); app.setWindowIcon(logo())
    window=Main(); window.show()
    # A bounded test must actually enter the Qt event loop and report completion.
    if '--smoke-test' in sys.argv:
        def done():
            target=os.environ.get('LANNOTEX_SMOKE_RESULT')
            if target: atomic_text(target,json.dumps({'version':__version__,'window_visible':window.isVisible(),'qt_event_loop':True}))
            window.close()
        QTimer.singleShot(300,done)
    raise SystemExit(app.exec())
