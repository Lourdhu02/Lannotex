"""Real Qt interactions. All images and settings are isolated test fixtures."""
import os
import tempfile

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
os.environ.setdefault('LANNOTEX_CACHE_DIR',tempfile.mkdtemp(prefix='lannotex-cache-'))
import time
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from lannotex.app import Main
from lannotex.domain import Annotation
from lannotex.storage import Project


@pytest.fixture(scope='module')
def qt(tmp_path_factory):
    app=QApplication.instance() or QApplication([])
    if Path('C:/Windows/Fonts/segoeui.ttf').is_file(): QFontDatabase.addApplicationFont('C:/Windows/Fonts/segoeui.ttf')
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat,QSettings.UserScope,str(tmp_path_factory.mktemp('settings')))
    yield app


def wait_for(qt,predicate,timeout=8):
    deadline=time.monotonic()+timeout
    while not predicate() and time.monotonic()<deadline: qt.processEvents(); QTest.qWait(10)
    assert predicate()


@pytest.fixture
def window(qt):
    w=Main(); w.show(); qt.processEvents()
    yield w
    if w.job: w.job.cancel.set()
    if w.sync_job: w.sync_job.cancel.set()
    w.cancel_tiles()
    wait_for(qt,lambda:not w.job and not w.loader.active and not w.sync_job and not w.tile_job,timeout=30)
    w.canvas.cancel(); w.dirty=False; w.close(); qt.processEvents()


def project(tmp_path,tasks=('box','polygon','classification')):
    root=tmp_path/'project'; p=Project(root); p.add_label('cat'); p.add_label('dog'); p.set_setting('tasks',list(tasks))
    for i in range(2):
        path=root/f'image-{i}.png'; Image.new('RGB',(640,360),'#e0e0e0').save(path); p.add_image(path,640,360)
    p.close(); return root


def open_ready(w,qt,root):
    assert w.load_project(root)
    wait_for(qt,lambda:w.canvas.image is not None and not w.loader.active)


def test_home_first_monochrome_and_classification_only(window,qt,tmp_path):
    w=window
    assert w.pages.currentWidget()==w.home
    root=project(tmp_path,('classification',)); open_ready(w,qt,root)
    assert w.classes.isVisible()
    assert not w.annotation_list.isVisible() and not w.tool_buttons['box'].isVisible() and not w.label_combo.isVisible()
    w.classes.item(0).setCheckState(Qt.Checked); assert w.save()
    assert w.project.load_annotations(w.current['id'])[0].kind=='classification'
    for dark in (True,False):
        if w.dark!=dark: w.toggle_theme()
        color=QApplication.palette().window().color()
        assert color.red()==color.green()==color.blue()
    w.go_home(); assert w.pages.currentWidget()==w.home


def test_draw_move_undo_immediate_save_and_restart(window,qt,tmp_path):
    w=window; root=project(tmp_path); open_ready(w,qt,root)
    w.set_tool('box'); a=w.canvas.screen([.1,.1]).toPoint(); b=w.canvas.screen([.5,.6]).toPoint()
    QTest.mousePress(w.canvas,Qt.LeftButton,pos=a); QTest.mouseMove(w.canvas,b); QTest.mouseRelease(w.canvas,Qt.LeftButton,pos=b)
    assert len(w.document.annotations)==1
    original=w.document.annotations[0].geometry[:]; ident=w.document.annotations[0].id
    w.set_tool('select')
    start=w.canvas.screen([.3,.3]).toPoint(); end=w.canvas.screen([.4,.4]).toPoint()
    QTest.mousePress(w.canvas,Qt.LeftButton,pos=start); QTest.mouseMove(w.canvas,end); QTest.mouseRelease(w.canvas,Qt.LeftButton,pos=end)
    assert w.document.annotations[0].geometry!=original
    w.undo(); assert w.save()
    assert w.project.load_annotations(w.current['id'])[0].geometry==original
    w.navigate(1); wait_for(qt,lambda:not w.loader.active and not w.loading)
    w.navigate(-1); wait_for(qt,lambda:not w.loader.active and not w.loading)
    assert w.document.annotations[0].id==ident
    assert w.document.annotations[0].geometry==original


def test_polygon_reopens_and_redraw_cancel_preserves_original(window,qt,tmp_path):
    w=window; root=project(tmp_path); open_ready(w,qt,root)
    ann=Annotation('cat','polygon',[[.1,.1],[.8,.1],[.6,.8]])
    w.commit([ann]); assert w.save()
    w.canvas.select(ann.id); w.canvas.redraw(); w.canvas.points=[[.2,.2],[.3,.3]]; w.canvas.cancel()
    assert w.document.annotations[0].geometry==ann.geometry
    w.navigate(1); wait_for(qt,lambda:not w.loader.active and not w.loading)
    w.navigate(-1); wait_for(qt,lambda:not w.loader.active and not w.loading)
    assert w.canvas.annotations[0].kind=='polygon'
    w.canvas.select(ann.id); w.canvas.vertex=0; w.canvas.delete_vertex()
    assert len(w.document.annotations[0].geometry)==3


def test_failed_save_blocks_navigation_and_retains_edits(window,qt,tmp_path,monkeypatch):
    w=window; open_ready(w,qt,project(tmp_path)); before=w.current['id']
    w.commit([Annotation('cat','box',[.1,.1,.4,.5])])
    def full(*args,**kwargs): raise OSError('Disk full')
    monkeypatch.setattr(w.project,'save_annotations',full)
    w.navigate(1)
    assert w.current['id']==before and w.dirty and len(w.document.annotations)==1
    assert 'failed' in w.save_badge.text().lower()


def test_keyboard_text_entry_and_pending_drawing(window,qt,tmp_path):
    w=window; open_ready(w,qt,project(tmp_path)); w.activateWindow(); qt.processEvents()
    w.search.setFocus(); QTest.keyClicks(w.search,'bfp'); assert w.search.text()=='bfp'
    assert w.canvas.mode=='select'
    w.search.clear(); w.filter_timer.stop()
    w.set_tool('polygon'); w.canvas.points=[[.1,.1],[.2,.2]]
    assert not w.save(); before=w.current['id']; w.navigate(1); assert w.current['id']==before


def test_window_resizes_and_screenshot(window,qt,tmp_path):
    w=window
    artifact=Path(os.environ.get('LANNOTEX_QA_DIR',tmp_path))
    artifact.mkdir(parents=True,exist_ok=True)
    w.resize(1280,850); qt.processEvents(); w.grab().save(str(artifact/'home-light.png'))
    w.toggle_theme(); qt.processEvents(); w.grab().save(str(artifact/'home-dark.png'))
    open_ready(w,qt,project(tmp_path))
    w.commit([Annotation('cat','box',[.15,.15,.7,.8])]); w.resize(1000,720); qt.processEvents()
    assert w.canvas.width()>200 and w.canvas.height()>150
    w.grab().save(str(artifact/'workspace-dark.png'))


def large_project(tmp_path):
    root=tmp_path/'large'; p=Project(root); p.add_label('cat'); p.set_setting('tasks',['box'])
    for i,size in enumerate([(5000,1200),(800,600)]):
        path=root/f'large-{i}.png'; Image.new('RGB',size,'#808080').save(path); p.add_image(path,*size)
    p.close(); return root


def test_full_resolution_tiles_prefetch_minimap_and_grid(window,qt,tmp_path):
    w=window; root=large_project(tmp_path); open_ready(w,qt,root)
    c=w.canvas
    assert c.image.width()==2560 and c.source==(5000,1200)
    wait_for(qt,lambda:not w.loader.active)
    neighbour=str(root/'large-1.png')
    assert any(key[0]==neighbour for key in w.loader.cache), 'next image should be prefetched'

    c.actual_pixels(); c.repaint()
    assert abs(c.source_scale()-1)<0.01 and w.zoom_button.text()=='100%'
    # Building tiles writes to disk, so allow for a slow shared runner.
    wait_for(qt,lambda:c.pyramid is not None and c.pyramid.complete() and w.tile_job is None,timeout=60)
    assert c.pyramid.level_size(0)==(5000,1200)
    assert c.pyramid.tile_path(0,0,0).is_file()
    c.repaint()
    assert c.draw_tiles_count>0, 'zoomed-in painting must come from tiles'

    c.repaint(); assert not c.minimap_rect.isEmpty()
    QTest.mouseClick(c,Qt.LeftButton,pos=c.minimap_rect.center().toPoint())
    r=c.image_rect(); assert abs(r.center().x()-c.width()/2)<3
    c.set_zoom(10_000); assert c.source_scale()<=64.01
    c.repaint()  # pixel grid path at maximum zoom
    w.toggle_minimap(); c.repaint(); assert c.minimap_rect.isEmpty()
    w.toggle_minimap()


def test_image_adjustments_change_only_the_display(window,qt,tmp_path):
    w=window; open_ready(w,qt,project(tmp_path)); c=w.canvas
    def center_gray(): c.repaint(); return c.grab().toImage().pixelColor(c.width()//2,c.height()//2).red()
    original=center_gray()
    w.adjust_sliders['brightness'][0].setValue(-50)
    assert w.adjust_sliders['brightness'][1].text()=='-50'
    darker=center_gray(); assert darker<original-40
    w.adjust_sliders['gamma'][0].setValue(200); assert center_gray()>darker
    w.reset_adjustments(); assert c.lut is None and center_gray()==original
    path=w.project.resolve(w.current['path']); assert Image.open(path).getpixel((5,5))==(224,224,224)


def test_dockable_panels_focus_and_layout_presets(window,qt,tmp_path):
    w=window; open_ready(w,qt,project(tmp_path))
    assert set(w.docks)=={'dataset','inspector'}
    shown=lambda d:d.toggleViewAction().isChecked()  # true for a panel behind another tab too
    assert all(shown(d) for d in w.docks.values()) and w.docks['inspector'].isVisible()
    # Display settings share the inspector column instead of a tab that repeats its own title.
    assert w.view_section.isVisible() and not w.view_section.header.isChecked()
    w.toggle_focus(); qt.processEvents(); assert not any(shown(d) for d in w.docks.values())
    w.toggle_focus(); qt.processEvents(); assert all(shown(d) for d in w.docks.values())
    w.apply_layout('right'); qt.processEvents()
    assert w.dock_host.dockWidgetArea(w.docks['dataset'])==Qt.RightDockWidgetArea
    assert w.docks['dataset'] in w.dock_host.tabifiedDockWidgets(w.docks['inspector'])
    w.docks['dataset'].hide(); w.apply_layout('default'); qt.processEvents()
    assert w.dock_host.dockWidgetArea(w.docks['dataset'])==Qt.LeftDockWidgetArea and shown(w.docks['dataset'])
    w.toggle_minimap(); assert w.minimap_check.isChecked()==w.canvas.show_minimap
    w.minimap_check.setChecked(not w.minimap_check.isChecked()); assert w.minimap_check.isChecked()==w.canvas.show_minimap


def test_command_palette_finds_and_runs_commands(window,qt,tmp_path):
    from lannotex.palette import score
    assert score('zoom','Zoom in','View')==0 and score('pix','Actual pixels (100%)','View')==1
    assert score('layout default','Default layout','View › Panels')==3 and score('xyz','Zoom in','View') is None
    w=window; open_ready(w,qt,large_project(tmp_path))
    w.open_palette(); p=w.command_palette; qt.processEvents()
    titles=[p.results.item(i).text().split('\n')[0] for i in range(p.results.count())]
    assert 'Save & next' in titles and 'Default layout' in titles and not any(t.startswith('Command palette') for t in titles)
    QTest.keyClicks(p.query,'actual'); assert p.results.currentItem().text().startswith('Actual pixels')
    QTest.keyClick(p.query,Qt.Key_Return); qt.processEvents()
    assert not p.isVisible() and w.zoom_button.text()=='100%'


def test_thumbnails_load_in_background_and_cache_on_disk(window,qt,tmp_path):
    from lannotex.thumbnails import thumbnail_file
    w=window; open_ready(w,qt,project(tmp_path))
    index=w.model.index(0)
    w.model.data(index,Qt.DecorationRole)
    wait_for(qt,lambda:w.model.data(index,Qt.DecorationRole) is not None)
    icon=w.model.data(index,Qt.DecorationRole); assert not icon.isNull() and icon.availableSizes()[0].width()==128
    path=w.project.resolve(w.model.record(0)['path'])
    assert thumbnail_file(w.thumbnails.folder,path).is_file()
    w.toggle_thumbnails(); assert w.model.data(index,Qt.DecorationRole) is None
    w.toggle_thumbnails(); assert w.model.data(index,Qt.DecorationRole) is not None


def test_thumbnail_cache_key_and_prune(tmp_path):
    from lannotex.thumbnails import make_thumbnail, prune, thumbnail_file
    image=tmp_path/'a.png'; Image.new('RGB',(400,200),'red').save(image)
    folder=tmp_path/'cache'
    thumb=make_thumbnail(folder,image); assert (thumb.width(),thumb.height())==(128,64)
    first=thumbnail_file(folder,image); assert first.is_file()
    assert make_thumbnail(folder,image).width()==128  # served from disk
    os.utime(image,ns=(1_000_000_000,1_000_000_000)); assert thumbnail_file(folder,image)!=first
    with pytest.raises(Exception): make_thumbnail(folder,tmp_path/'missing.png')  # noqa: B017  the point is only that a missing image makes it fail
    assert prune(folder,budget=0)==0 and not list(folder.glob('*/*.jpg'))


def test_icons_render_and_follow_the_theme(window,qt):
    from lannotex.icons import PATHS, icon, logo
    for name in PATHS: assert not icon(name,'#000000').isNull()
    assert not logo().isNull()
    w=window
    def ink(button):
        image=button.icon().pixmap(32,32).toImage()
        return max((image.pixelColor(x,y) for x in range(32) for y in range(32)),key=lambda c:c.alpha()).lightness()
    before=ink(w.undo_button); w.toggle_theme(); after=ink(w.undo_button); w.toggle_theme()
    assert abs(before-after)>100
    assert w.undo_button.text()=='' and w.undo_button.accessibleName()=='Undo'


def test_number_keys_pick_labels_and_toggle_classes(window,qt,tmp_path):
    w=window; open_ready(w,qt,project(tmp_path)); w.activateWindow(); w.canvas.setFocus(); qt.processEvents()
    QTest.keyClick(w.canvas,Qt.Key_2); assert w.label_combo.currentText()=='dog'
    QTest.keyClick(w.canvas,Qt.Key_1); assert w.label_combo.currentText()=='cat'
    QTest.keyClick(w.canvas,Qt.Key_9); assert w.label_combo.currentText()=='cat'  # no 9th label: ignored
    w.search.setFocus(); QTest.keyClick(w.search,Qt.Key_2); assert w.search.text()=='2' and w.label_combo.currentText()=='cat'
    w.search.clear(); w.filter_timer.stop()


def test_number_keys_toggle_classes_in_classification_projects(window,qt,tmp_path):
    w=window; open_ready(w,qt,project(tmp_path,('classification',))); w.activateWindow(); w.canvas.setFocus(); qt.processEvents()
    QTest.keyClick(w.canvas,Qt.Key_2); assert w.classes.item(1).checkState()==Qt.Checked
    assert [a.label for a in w.document.annotations]==['dog']
    QTest.keyClick(w.canvas,Qt.Key_2); assert w.document.annotations==[]


def test_draft_writes_are_debounced(window,qt,tmp_path):
    w=window; open_ready(w,qt,project(tmp_path)); w.timer.stop()
    drafts=lambda:w.project.conn.execute('SELECT COUNT(*) FROM drafts').fetchone()[0]
    w.commit([Annotation('cat','box',[.1,.1,.4,.4])])
    assert w.draft_timer.isActive() and drafts()==0, 'an edit must not write the draft synchronously'
    w.commit([Annotation('cat','box',[.2,.2,.5,.5])])
    assert drafts()==0
    w.flush_draft()
    assert not w.draft_timer.isActive() and drafts()==1
    assert w.project.load_history(w.current['id'])['undo']
    w.timer.stop(); assert w.save() and drafts()==0


def test_closing_cancels_work_and_accepts_the_first_time(window,qt,tmp_path):
    import threading

    from PySide6.QtGui import QCloseEvent
    w=window; open_ready(w,qt,project(tmp_path)); w.timer.stop()

    running=threading.Event()
    def slow(cancel,progress):
        running.set()
        for _ in range(200):
            if cancel.is_set(): return 'cancelled'
            time.sleep(.01)
        return 'finished'
    w.start_job('backup',slow)
    wait_for(qt,running.is_set)

    w.commit([Annotation('cat','box',[.1,.1,.4,.4])])
    w.set_tool('polygon'); w.canvas.points=[[.1,.1],[.2,.2]]   # an unfinished drawing used to block closing
    assert not w.save(), 'an in-progress drawing still blocks an ordinary save'

    event=QCloseEvent(); w.closeEvent(event)
    assert event.isAccepted(), 'closing must not require a second attempt'
    assert w.job is None and w.project is None

    again=QCloseEvent(); w.closeEvent(again)
    assert not again.isAccepted(), 'a second close while shutting down is ignored'


def test_preview_decode_is_capped(tmp_path):
    from lannotex.workers import decode
    path=tmp_path/'big.png'; Image.new('RGB',(3000,2000)).save(path)
    assert decode(path).width()==2560


def test_team_client_download_edit_save_sync(window,qt,tmp_path):
    import threading

    from lannotex.team import TeamClient, TeamServer, add_member, sync_replica
    root=project(tmp_path,('classification',)); access=add_member(root,'Test reviewer')
    server=TeamServer(root,port=0).start()
    try:
        client=TeamClient(f'http://127.0.0.1:{server.server_address[1]}',access)
        cache=tmp_path/'client'; Project(cache).close()
        sync_replica(cache,client,threading.Event(),lambda *a:None)
        assert window.load_project(cache,client=client)
        wait_for(qt,lambda:not window.job and not window.loader.active and window.canvas.image is not None)
        window.classes.item(0).setCheckState(Qt.Checked); assert window.save()
        window.sync_team(); wait_for(qt,lambda:window.sync_job is None)
        host=Project(root,create=False)
        assert host.load_annotations(window.current['id'])[0].kind=='classification'
        assert host.conn.execute('SELECT member FROM team_audit ORDER BY id DESC LIMIT 1').fetchone()[0]=='Test reviewer'
        host.close(); window.sync_timer.stop()
    finally: server.stop()


def many(tmp_path,count,tasks=('box','polygon','classification')):
    root=tmp_path/'project'; p=Project(root); p.add_label('cat'); p.add_label('dog'); p.set_setting('tasks',list(tasks))
    for i in range(count):
        path=root/f'image-{i}.png'; Image.new('RGB',(64,36),'#e0e0e0').save(path); p.add_image(path,64,36)
    p.close(); return root


def settle(w,qt): wait_for(qt,lambda:not w.loader.active and not w.loading and not w.job)


def test_save_and_next_under_a_filter_visits_every_image(window,qt,tmp_path):
    w=window; open_ready(w,qt,many(tmp_path,6,('classification',)))
    w.filter.setCurrentIndex(w.filter.findData('new')); qt.processEvents()
    assert w.images.currentIndex().row()==0 and w.position.text()=='1 / 6'
    visited=[]
    for _ in range(6):
        settle(w,qt); visited.append(Path(w.current['path']).name)
        w.classes.item(0).setCheckState(Qt.Checked); w.save_next(); qt.processEvents()
    assert visited==[f'image-{i}.png' for i in range(6)]
    assert w.model.total==0 and w.model.record(0) is None and w.model.record(3) is None
    assert {row['status'] for row in w.project.images()}=={'done'}


def test_list_follows_the_open_image_after_a_reset(window,qt,tmp_path):
    w=window; root=many(tmp_path,4); open_ready(w,qt,root)
    w.navigate(2); settle(w,qt); assert Path(w.current['path']).name=='image-2.png'
    w.refresh_images()  # what an import job, a filter or a search does to the list
    assert w.images.currentIndex().row()==2 and w.position.text()=='3 / 4'
    w.navigate(1); settle(w,qt); assert Path(w.current['path']).name=='image-3.png'
    # A filter that hides the open image keeps it open, and Next steps to its neighbour.
    w.navigate(-2); settle(w,qt); w.commit([Annotation('cat','box',[.1,.1,.4,.5])]); assert w.save()
    w.filter.setCurrentIndex(w.filter.findData('new')); qt.processEvents()
    assert Path(w.current['path']).name=='image-1.png' and w.images.currentIndex().row()==-1 and w.position.text()=='— / 3'
    w.navigate(1); settle(w,qt); assert Path(w.current['path']).name=='image-2.png'


def test_filter_applies_while_a_drawing_is_in_progress(window,qt,tmp_path):
    w=window; open_ready(w,qt,many(tmp_path,3))
    w.set_tool('polygon'); w.canvas.points=[[.2,.2],[.3,.3]]
    w.filter.setCurrentIndex(w.filter.findData('done')); qt.processEvents()
    assert w.model.status=='done' and w.model.total==0 and w.canvas.points  # the list matches the combo
    w.canvas.cancel()


def test_every_pipeline_can_manage_classes_and_mark_no_targets(window,qt,tmp_path,monkeypatch):
    from PySide6.QtWidgets import QInputDialog
    w=window
    for number,tasks in enumerate([('classification',),('box',),('polygon',)]):
        open_ready(w,qt,many(tmp_path/str(number),1,tasks))
        assert w.negative.isVisible() and w.negative.isEnabled()
        assert w.add_label_button.isVisible() and w.label_menu_button.isVisible()
        w.negative.setChecked(True); assert w.save() and w.project.image(w.current['id'])['status']=='empty'
    open_ready(w,qt,many(tmp_path/'classes',1,('classification',)))
    assert not w.label_combo.isVisible()
    monkeypatch.setattr(QInputDialog,'getText',lambda *a,**k:('bird',True)); w.add_label()
    assert [w.classes.item(i).text() for i in range(w.classes.count())]==['bird','cat','dog']
    w.classes.setCurrentItem(None); w.rename_label(); assert 'Highlight' in w.status.text()  # nothing highlighted, nothing renamed
    w.classes.setCurrentRow(1); monkeypatch.setattr(QInputDialog,'getText',lambda *a,**k:('feline',True)); w.rename_label()
    w.classes.setCurrentRow(1); w.remove_label()
    assert [r['name'] for r in w.project.labels()]==['bird','feline']


def test_import_behind_the_open_image_reloads_it(window,qt,tmp_path):
    import json

    from lannotex.importers import import_annotations
    w=window; root=many(tmp_path,2); open_ready(w,qt,root)
    source=tmp_path/'labels'; source.mkdir()
    (source/'image-0.json').write_text(json.dumps({'imagePath':str(root/'image-0.png'),'imageWidth':64,'imageHeight':36,'flags':{},
        'shapes':[{'label':'cat','shape_type':'rectangle','points':[[4,4],[30,20]]}]}))
    w.start_job('annotations',lambda cancel,progress:import_annotations(root,source,cancel,progress)); settle(w,qt)
    assert len(w.document.annotations)==1 and not w.dirty and len(w.canvas.annotations)==1
    w.commit(w.document.annotations+[Annotation('cat','box',[.5,.5,.9,.9])]); assert w.save()
    w.navigate(1); settle(w,qt); assert Path(w.current['path']).name=='image-1.png'


def test_conflict_without_a_team_offers_a_way_out(window,qt,tmp_path,monkeypatch):
    w=window; root=many(tmp_path,2); open_ready(w,qt,root)
    other=Project(root,create=False)
    def behind(): other.save_annotations(w.current['id'],[Annotation('dog','box',[0,0,.5,.5])])
    behind(); mine=Annotation('cat','box',[.1,.1,.4,.5]); w.commit([mine])
    monkeypatch.setattr(w,'ask_version',lambda:None)
    assert not w.save() and w.dirty and 'failed' in w.save_badge.text().lower()
    monkeypatch.setattr(w,'ask_version',lambda:'mine')
    assert w.save() and not w.dirty
    assert [a.label for a in other.load_annotations(w.current['id'])]==['cat']
    behind(); w.commit([mine,Annotation('cat','box',[.5,.5,.9,.9])])
    monkeypatch.setattr(w,'ask_version',lambda:'saved')
    assert w.save() and not w.dirty and [a.label for a in w.document.annotations]==['dog']
    assert w.project.conn.execute('SELECT COUNT(*) FROM drafts').fetchone()[0]==0
    w.navigate(1); settle(w,qt); assert Path(w.current['path']).name=='image-1.png'
    other.close()


def test_autosave_conflict_opens_the_real_version_dialog(window,qt,tmp_path,monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    w=window; root=many(tmp_path,2); open_ready(w,qt,root)
    other=Project(root,create=False)
    other.save_annotations(w.current['id'],[Annotation('dog','box',[0,0,.5,.5])])
    shown=[]
    def answer(box):
        shown.append([b.text() for b in box.buttons()]); next(b for b in box.buttons() if b.text()=='Keep my version').click()
    monkeypatch.setattr(QMessageBox,'exec',answer)
    w.commit([Annotation('cat','box',[.1,.1,.4,.5])]); w.autosave()
    assert len(shown)==1 and 'Use the saved version' in shown[0]
    assert not w.dirty and [a.label for a in other.load_annotations(w.current['id'])]==['cat']
    other.close()


def test_team_dialog_lists_saves_the_host_refused(window,qt,tmp_path,monkeypatch):
    from PySide6.QtWidgets import QDialog, QListWidget
    w=window; root=many(tmp_path,2); open_ready(w,qt,root)
    w.project.set_setting('team_remote','http://127.0.0.1:1')
    w.project.set_setting('team_rejected',{str(w.current['id']):{'fingerprint':'x','message':'Too many points'},'99999':{'message':'gone'}})
    seen=[]
    def capture(dialog):
        lists=dialog.findChildren(QListWidget); seen.extend(lists[0].item(i).text() for i in range(lists[0].count()))
    monkeypatch.setattr(QDialog,'exec',capture)
    w.team_client_dialog()
    assert seen==['image-0.png — refused by the host: Too many points']


def test_failed_save_still_writes_the_recovery_draft(window,qt,tmp_path,monkeypatch):
    w=window; open_ready(w,qt,many(tmp_path,1))
    w.commit([Annotation('cat','box',[.1,.1,.4,.5])])
    def full(*args,**kwargs): raise OSError('Disk full')
    monkeypatch.setattr(w.project,'save_annotations',full)
    assert not w.save() and not w.draft_timer.isActive()
    assert w.project.conn.execute('SELECT COUNT(*) FROM drafts').fetchone()[0]==1
    monkeypatch.undo(); assert w.save()


def test_undo_cannot_restore_a_removed_label(window,qt,tmp_path):
    w=window; open_ready(w,qt,many(tmp_path,2))
    shape=Annotation('cat','box',[.1,.1,.4,.5]); w.commit([shape]); w.commit([])
    w.label_combo.setCurrentText('cat'); w.remove_label()
    assert [r['name'] for r in w.project.labels()]==['dog']
    w.undo(); assert w.document.annotations==[] and w.save()
    w.navigate(1); settle(w,qt); assert Path(w.current['path']).name=='image-1.png'


def test_switching_projects_resets_tool_title_and_position(window,qt,tmp_path):
    w=window; open_ready(w,qt,many(tmp_path/'a',1)); w.set_tool('polygon'); assert w.canvas.mode=='polygon'
    open_ready(w,qt,many(tmp_path/'b',1,('box',)))
    assert w.canvas.mode=='select' and [m for m,b in w.tool_buttons.items() if b.isChecked()]==['select']
    assert w.pipeline_title.text()=='DETECTION'
    empty=tmp_path/'empty'; Project(empty).close(); assert w.load_project(empty)
    assert w.image_title.text()=='Annotation studio' and w.image_title.toolTip()=='' and w.position.text()=='— / —'


def test_relink_updates_the_title_and_offers_every_format(window,qt,tmp_path,monkeypatch):
    from PySide6.QtWidgets import QFileDialog
    w=window; root=many(tmp_path,1); open_ready(w,qt,root)
    moved=tmp_path/'moved.png'; Image.new('RGB',(64,36)).save(moved)
    seen={}
    def choose(parent,title,folder,pattern): seen['filter']=pattern; return str(moved),pattern
    monkeypatch.setattr(QFileDialog,'getOpenFileName',choose); w.relink_dialog(); settle(w,qt)
    assert w.image_title.text()=='moved.png' and 'moved.png' in w.image_title.toolTip()
    assert all('*'+suffix in seen['filter'] for suffix in ('.tif','.tiff','.bmp','.jpg','.jpeg','.png','.webp'))


def test_autosave_waits_for_a_drawing_instead_of_giving_up(window,qt,tmp_path):
    w=window; open_ready(w,qt,many(tmp_path,1)); w.settings.setValue('autosave',True)
    w.commit([Annotation('cat','box',[.1,.1,.4,.5])]); w.set_tool('polygon'); w.canvas.points=[[.2,.2],[.3,.3]]
    hint=w.status.text(); w.timer.stop(); w.autosave()
    assert w.dirty and w.timer.isActive() and w.status.text()==hint  # re-armed quietly
    w.canvas.cancel(); wait_for(qt,lambda:not w.dirty)


def test_recovered_draft_is_not_shown_as_saved(window,qt,tmp_path):
    root=many(tmp_path,1); p=Project(root); p.save_draft(p.images()[0]['id'],[Annotation('cat','box',[.1,.1,.4,.5])]); p.close()
    w=window; w.settings.setValue('autosave',False)
    try:
        open_ready(w,qt,root)
        assert w.dirty and w.save_badge.text()=='Recovered draft'
    finally: w.settings.setValue('autosave',True)


def test_late_decode_after_close_is_ignored(qt,tmp_path):
    w=Main(); w.show(); open_ready(w,qt,many(tmp_path,2))
    token=w.token; w.close(); qt.processEvents()
    w.image_ready(token,None); w.image_ready(w.token,None); w.prefetch_neighbors()  # must not raise
    assert w.project is None and w.model.total==0


def test_arrow_keys_reach_lists_and_sliders(window,qt,tmp_path):
    w=window; open_ready(w,qt,many(tmp_path,3)); w.activateWindow(); qt.processEvents()
    if QApplication.activeWindow() is not w: pytest.skip('the platform did not activate the window')
    slider=w.adjust_sliders['brightness'][0]; w.view_section.set_open(True); slider.setFocus(); qt.processEvents()
    QTest.keyClick(slider,Qt.Key_Right); assert slider.value()==1
    w.images.setFocus(); QTest.keyClick(w.images,Qt.Key_Down); settle(w,qt)
    assert w.images.currentIndex().row()==1
    shape=Annotation('cat','box',[.1,.1,.4,.5]); w.commit([shape]); w.canvas.select(shape.id); w.canvas.setFocus()
    QTest.keyClick(w.canvas,Qt.Key_Right); assert w.document.annotations[0].geometry[0]>.1  # still nudges a selection


def test_slots_return_nothing(window,qt,tmp_path):
    w=window; root=many(tmp_path,1)
    assert w.open_recent(root) is None; settle(w,qt)
    assert w.save_now() is None and w.autosave() is None and w.about.__name__=='about'
    requested=[]; w.home.create_requested.connect(requested.append)
    w.home.create_requested.disconnect(w.new_project)
    assert w.home.creator('detection')() is None and w.home.create_default() is None
    assert requested==['detection','classification']
    w.home.create_requested.connect(w.new_project)
    w.home.continue_requested.disconnect(w.open_recent)
    assert w.home.resume_item(w.home.recents.item(0)) is None
    w.home.continue_requested.connect(w.open_recent)


def test_adding_a_label_does_not_relabel_the_selection(window,qt,tmp_path,monkeypatch):
    from PySide6.QtWidgets import QInputDialog
    w=window; open_ready(w,qt,many(tmp_path,1))
    shape=Annotation('cat','box',[.1,.1,.4,.5]); w.commit([shape]); w.canvas.select(shape.id)
    monkeypatch.setattr(QInputDialog,'getText',lambda *a,**k:('bird',True)); w.add_label()
    assert w.document.annotations[0].label=='cat' and w.canvas.label=='bird'


def test_remapped_shortcuts_reach_buttons(window,qt):
    w=window; before=dict(w.bindings)
    try:
        w.bindings['box']='X'; w.bindings['undo']='Ctrl+U'; w.update_action_labels()
        assert w.tool_buttons['box'].text()=='Box  X' and '(X)' in w.tool_buttons['box'].toolTip()
        assert w.undo_button.toolTip()=='Undo (Ctrl+U)'
    finally: w.bindings=before; w.update_action_labels()


def test_new_project_classes_are_cleaned_and_deduplicated():
    from lannotex.home import label_lines
    assert label_lines('cat\n  dog \ncat\n\nbig\tcat\n')==['cat','dog','big cat']
