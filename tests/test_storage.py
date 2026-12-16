import pytest

from lannotex.domain import Annotation
from lannotex.storage import Project


def test_persists_annotations(tmp_path):
    p=Project(tmp_path);p.add_label("cat"); image=p.add_image("images/a.png",100,50)
    saved=Annotation("cat","box",[0,0,.5,.5]);p.save_annotations(image,[saved]);p.close()
    p=Project(tmp_path);loaded=p.load_annotations(image)
    assert loaded[0].id == saved.id and loaded[0].geometry == [0,0,.5,.5]

def test_rename_label_cascades_to_annotations(tmp_path):
    p=Project(tmp_path); p.add_label("cat"); p.add_label("dog")
    image=p.add_image("images/a.png",100,50)
    p.save_annotations(image,[Annotation("cat","box",[0,0,.5,.5])])
    p.rename_label("cat","feline")
    assert [r['name'] for r in p.labels()]==["dog","feline"]
    assert p.load_annotations(image)[0].label=="feline"
    p.close()

def test_draft_is_recovered_then_cleared_on_save(tmp_path):
    p=Project(tmp_path); p.add_label("cat"); image=p.add_image("images/a.png",100,50)
    p.save_draft(image,[Annotation("cat","box",[0,0,.5,.5])])
    anns,negative,recovered=p.load_state(image)
    assert recovered and not negative and len(anns)==1
    p.save_annotations(image,anns)
    _,_,recovered_after=p.load_state(image)
    assert not recovered_after
    p.close()

def test_settings_round_trip(tmp_path):
    p=Project(tmp_path)
    p.set_setting("tasks",["box","polygon"])
    assert p.setting("tasks")==["box","polygon"]
    assert p.setting("missing","fallback")=="fallback"
    p.close()

def test_backup_and_restore(tmp_path):
    source=tmp_path/"src"; dest=tmp_path/"restore"; backup=tmp_path/"backup.sqlite3"
    p=Project(source); p.add_label("cat"); p.close()
    p=Project(source,create=False); p.backup(backup); p.close()
    Project.restore(backup,dest)
    restored=Project(dest,create=False)
    assert [r['name'] for r in restored.labels()]==["cat"]
    restored.close()

def test_newer_project_is_rejected(tmp_path):
    p=Project(tmp_path); p.close()
    p=Project(tmp_path,create=False)
    p.conn.execute("UPDATE migrations SET version=99 WHERE version=2"); p.conn.commit(); p.close()
    with pytest.raises(ValueError):
        Project(tmp_path,create=False)

def test_save_annotations_validates_against_labels(tmp_path):
    p=Project(tmp_path); p.add_label("cat"); image=p.add_image("images/a.png",100,50)
    with pytest.raises(ValueError):
        p.save_annotations(image,[Annotation("dog","box",[0,0,.5,.5])])
    p.close()

def test_recovered_draft_keeps_original_base_revision(tmp_path):
    from lannotex.storage import ConflictError
    p=Project(tmp_path); p.add_label('cat'); ident=p.add_image(tmp_path/'a.png',100,100)
    draft=Annotation('cat','box',[0,0,.5,.5]); p.save_draft(ident,[draft],base_revision=0)
    p.save_annotations(ident,[Annotation('cat','classification')],actor='Other reviewer',clear_draft=False)
    p.close()
    p=Project(tmp_path,create=False); anns,negative,recovered,base=p.load_document(ident)
    assert recovered and base==0 and anns[0].id==draft.id
    with pytest.raises(ConflictError): p.save_annotations(ident,anns,negative,expected_revision=base)
    assert p.load_annotations(ident)[0].kind=='classification'
    p.close()


def _history(document): return document.history_json()

def test_rename_keeps_a_recovery_draft_saveable(tmp_path):
    from lannotex.domain import Document
    p=Project(tmp_path); p.add_label("cat"); image=p.add_image("images/a.png",100,50)
    first=Annotation("cat","box",[0,0,.5,.5]); p.save_annotations(image,[first])
    _,_,_,revision=p.load_document(image)
    document=Document([first]); document.change([first,Annotation("cat","box",[.5,.5,1,1])])
    p.save_draft(image,document.annotations,False,revision,_history(document))
    p.rename_label("cat","feline")
    annotations,negative,recovered,base=p.load_document(image)
    assert recovered and {a.label for a in annotations}=={"feline"}
    restored=Document(annotations,negative); restored.restore_history(p.load_history(image))
    restored.undo()
    assert {a.label for a in restored.annotations}=={"feline"}  # undo must not bring "cat" back
    p.save_annotations(image,annotations,negative,expected_revision=base)  # not a conflict
    p.close()

def test_remove_label_drops_history_that_mentions_it(tmp_path):
    from lannotex.domain import Document
    p=Project(tmp_path); p.add_label("cat"); p.add_label("tmp"); image=p.add_image("images/a.png",100,50)
    document=Document(); document.change([Annotation("tmp","box",[0,0,.5,.5])]); document.change([Annotation("cat","box",[0,0,.5,.5])])
    p.save_draft(image,document.annotations,False,None,_history(document))
    p.remove_label("tmp")
    assert p.load_history(image) is None and [r["name"] for r in p.labels()]==["cat"]
    p.close()

def test_label_names_are_validated_with_readable_errors(tmp_path):
    p=Project(tmp_path); p.add_label("cat"); p.add_label("dog")
    with pytest.raises(ValueError,match="already exists"): p.add_label("cat")
    with pytest.raises(ValueError,match="already exists"): p.rename_label("cat","dog")
    with pytest.raises(ValueError,match="control characters"): p.add_label("bad\x01name")
    with pytest.raises(ValueError,match="control characters"): p.rename_label("cat","two\nlines")
    p.rename_label("cat","cat")
    assert [r["name"] for r in p.labels()]==["cat","dog"]
    p.close()

def test_annotation_id_reused_on_another_image_is_a_clean_error(tmp_path):
    p=Project(tmp_path); p.add_label("cat"); a=p.add_image("a.png",10,10); b=p.add_image("b.png",10,10)
    shape=Annotation("cat","box",[0,0,.5,.5]); p.save_annotations(a,[shape])
    with pytest.raises(ValueError,match="already used"): p.save_annotations(b,[shape.copy()])
    assert len(p.load_annotations(a))==1 and p.load_annotations(b)==[]
    p.close()

def test_missing_image_and_duplicate_relink_are_clean_errors(tmp_path):
    p=Project(tmp_path); a=p.add_image(tmp_path/"a.png",10,10); p.add_image(tmp_path/"b.png",10,10)
    with pytest.raises(ValueError,match="does not exist"): p.relink(999,"c.png",10,10)
    with pytest.raises(ValueError,match="does not exist"): p.save_draft(999,[])
    with pytest.raises(ValueError,match="does not exist"): p.load_document(999)
    with pytest.raises(ValueError,match="already another image"): p.relink(a,tmp_path/"b.png",10,10)
    p.close()

def test_backup_is_a_single_file_and_ignores_a_stale_wal(tmp_path):
    import sqlite3
    source=tmp_path/"src"; backup=tmp_path/"b.sqlite3"
    p=Project(source); p.add_label("v1"); p.backup(backup)
    check=sqlite3.connect(backup)  # closed explicitly: Windows cannot replace a file that is still open
    try: assert check.execute("PRAGMA journal_mode").fetchone()[0]=="delete"
    finally: check.close()
    (tmp_path/"b.sqlite3-wal").write_bytes(b"stale"); (tmp_path/"b.sqlite3-shm").write_bytes(b"stale")
    p.add_label("v2"); p.backup(backup); p.close()
    assert not (tmp_path/"b.sqlite3-wal").exists()
    restored=Project.restore(backup,tmp_path/"out")
    assert [r["name"] for r in restored.labels()]==["v1","v2"]; restored.close()
    assert sorted(x.name for x in tmp_path.iterdir() if x.is_file())==["b.sqlite3"]

def test_restore_of_a_newer_backup_leaves_the_folder_retryable(tmp_path):
    import sqlite3
    p=Project(tmp_path/"src"); p.backup(tmp_path/"b.sqlite3"); p.close()
    con=sqlite3.connect(tmp_path/"b.sqlite3"); con.execute("INSERT INTO migrations VALUES(999)"); con.commit(); con.close()
    for _ in range(2):
        with pytest.raises(ValueError,match="newer Lannotex"): Project.restore(tmp_path/"b.sqlite3",tmp_path/"out")
    assert not (tmp_path/"out"/"project.sqlite3").exists()

def test_newer_project_is_refused_untouched_even_without_migrating(tmp_path):
    import sqlite3
    Project(tmp_path).close()
    con=sqlite3.connect(tmp_path/"project.sqlite3"); con.execute("PRAGMA journal_mode=DELETE")
    con.execute("INSERT INTO migrations VALUES(999)"); con.commit(); con.close()
    for migrate in (True,False):
        with pytest.raises(ValueError,match="newer Lannotex"): Project(tmp_path,create=False,migrate=migrate)
    con=sqlite3.connect(tmp_path/"project.sqlite3")
    assert con.execute("PRAGMA journal_mode").fetchone()[0]=="delete"; con.close()

def test_damaged_draft_history_does_not_block_loading(tmp_path):
    p=Project(tmp_path); image=p.add_image("a.png",10,10); p.save_draft(image,[])
    with p.conn: p.conn.execute("UPDATE drafts SET history='{not json'")
    assert p.load_history(image) is None
    p.close()

def test_one_damaged_row_does_not_block_upgrading_an_old_project(tmp_path):
    import sqlite3

    from lannotex.storage import MIGRATIONS
    c=sqlite3.connect(tmp_path/"project.sqlite3"); c.execute("CREATE TABLE migrations(version INTEGER PRIMARY KEY)")
    for version,statements in enumerate(MIGRATIONS[:5],1):
        for sql in statements: c.execute(sql)
        c.execute("INSERT INTO migrations VALUES(?)",(version,))
    c.execute("INSERT INTO images(path,width,height) VALUES('a.png',10,10)"); c.execute("INSERT INTO images(path,width,height) VALUES('b.png',10,10)")
    c.execute("INSERT INTO labels VALUES('cat','#fff')")
    c.execute("""INSERT INTO annotations VALUES('good',1,'{"id":"good","label":"cat","kind":"box","geometry":[0,0,0.5,0.5]}')""")
    c.execute("INSERT INTO annotations VALUES('bad',2,'{not json')"); c.commit(); c.close()
    p=Project(tmp_path,create=False)
    assert [tuple(r) for r in p.conn.execute("SELECT id,label,kind FROM annotations ORDER BY id DESC")]==[("good","cat","box"),("bad",None,None)]
    assert p.load_annotations(1)[0].label=="cat"
    p.close()

def test_draft_follows_the_revision_the_editor_names_but_never_an_implied_one(tmp_path):
    p=Project(tmp_path); p.add_label("cat"); image=p.add_image(tmp_path/"a.png",10,10)
    a=Annotation("cat","box",[0,0,.5,.5]); b=Annotation("cat","box",[.2,.2,.6,.6])
    first=p.save_annotations(image,[a])
    p.save_draft(image,[a,b],False,first)
    second=p.save_annotations(image,[a],expected_revision=first,clear_draft=False)  # a reviewer saved through the host
    p.save_draft(image,[a,b])  # no revision named: the draft is still based on the old one
    assert p.load_document(image)[3]==first
    p.save_draft(image,[a,b],False,second)  # the owner chose to keep their version and went on editing
    assert p.load_document(image)[3]==second
    p.save_annotations(image,[a,b],expected_revision=second)
    assert len(p.load_annotations(image))==2
    p.close()
