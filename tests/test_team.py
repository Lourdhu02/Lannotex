import json
import socket
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PIL import Image

from lannotex import team as team_module
from lannotex.domain import Annotation
from lannotex.storage import ConflictError, Project
from lannotex.team import RejectedError, TeamClient, TeamServer, add_member, resolve_conflict, sync_replica


@pytest.fixture
def team(tmp_path):
    root=tmp_path/'host'; project=Project(root)
    image=root/'source.png'; Image.new('RGB',(160,90),'white').save(image)
    ident=project.add_image(image,160,90); project.add_label('cat'); project.set_setting('tasks',['box']); project.close()
    one=add_member(root,'Alice'); two=add_member(root,'Bob')
    server=TeamServer(root,port=0).start(); url=f'http://127.0.0.1:{server.server_address[1]}'
    yield root,ident,TeamClient(url,one),TeamClient(url,two)
    server.stop()


def payload(revision=0):
    return {'revision':revision,'negative':False,'annotations':[Annotation('cat','box',[.1,.1,.6,.6]).to_dict()]}


def test_two_simultaneous_saves_never_overwrite_silently(team):
    root,ident,a,b=team
    gate=threading.Barrier(2)
    def save(client):
        gate.wait()
        try: return client.request(f'/state/{ident}',payload())['revision']
        except ConflictError: return 'conflict'
    with ThreadPoolExecutor(2) as pool: result=list(pool.map(save,[a,b]))
    assert sorted(result,key=str)==[1,'conflict']
    p=Project(root,create=False)
    audit=p.conn.execute('SELECT * FROM team_audit').fetchall()
    assert len(audit)==1 and audit[0]['member'] in ('Alice','Bob')
    assert len(json.loads(audit[0]['data']))==1
    p.close()


def test_token_revocation_validation_and_no_path_traversal(team):
    root,ident,a,b=team
    assert a.request('/meta')['reviewer']=='Alice'
    with pytest.raises(ValueError): TeamClient(a.url,'wrong').request('/meta')
    with pytest.raises(ValueError): a.request('/image/../../project.sqlite3')
    invalid=payload(); invalid['annotations'][0]['geometry']=[.8,.1,.2,.6]
    with pytest.raises(ValueError): a.request(f'/state/{ident}',invalid)
    assert a.request(f'/state/{ident}')['revision']==0
    p=Project(root,create=False)
    with p.conn: p.conn.execute("UPDATE team_members SET active=0 WHERE name='Alice'")
    p.close()
    with pytest.raises(ValueError): a.request('/meta')
    assert b.request('/meta')['reviewer']=='Bob'


def sync(root,client): return sync_replica(root,client,threading.Event(),lambda *args:None)


def test_replicas_offline_work_conflict_and_resolution(team,tmp_path):
    root,ident,a,b=team
    ra,rb=tmp_path/'alice',tmp_path/'bob'
    Project(ra).close(); Project(rb).close(); sync(ra,a); sync(rb,b)
    for local in (ra,rb):
        p=Project(local,create=False); p.save_annotations(ident,[Annotation('cat','box',[0,0,.3,.4])]); p.close()
    assert sync(ra,a)['sent']==1
    assert sync(rb,b)['conflicts']==[ident]
    p=Project(rb,create=False)
    assert tuple(p.conn.execute('SELECT dirty,conflict FROM team_links').fetchone())==(1,1)
    assert p.load_annotations(ident)  # Never discarded on conflict.
    p.close()
    assert sync(rb,b)['conflicts']==[ident]  # Conflict remains visible on later polls.
    resolve_conflict(rb,ident,b,False)
    p=Project(rb,create=False)
    assert tuple(p.conn.execute('SELECT dirty,conflict FROM team_links').fetchone())==(0,0)
    assert p.load_annotations(ident)[0].id==Annotation.from_dict(a.request(f'/state/{ident}')['annotations'][0]).id
    p.close()


def test_image_download_and_owner_draft_survives_remote_save(team,tmp_path):
    root,ident,a,b=team
    target=tmp_path/'download.png'; a.download(ident,target)
    with Image.open(target) as image: assert image.size==(160,90)
    p=Project(root,create=False); draft=Annotation('cat','box',[.2,.2,.7,.7]); p.save_draft(ident,[draft]); p.close()
    a.request(f'/state/{ident}',payload())
    p=Project(root,create=False)
    assert p.load_state(ident)[0][0].id==draft.id
    p.close()


def test_disabled_pipeline_is_enforced_on_host(team):
    root,ident,a,b=team
    data=payload(); data['annotations']=[Annotation('cat','classification').to_dict()]
    with pytest.raises(ValueError,match='pipeline'): a.request(f'/state/{ident}',data)


# --- 1.0 hardening -------------------------------------------------------------------------

def raw(client,path,method='GET',body=None,auth='Bearer {}',timeout=10):
    headers={'Authorization':auth.format(client.token)} if auth else {}
    try:
        with urlopen(Request(client.url+path,data=body,headers=headers,method=method),timeout=timeout) as r: return r.status,r.read()
    except HTTPError as e: return e.code,e.read()


@pytest.fixture
def pair(tmp_path):
    """A host with two images and two labels, plus Alice's synced replica."""
    root=tmp_path/'host'; project=Project(root); ids=[]
    for name in ('one.png','two.png'):
        Image.new('RGB',(160,90),'white').save(root/name); ids.append(project.add_image(root/name,160,90))
    project.add_label('cat'); project.add_label('dog'); project.set_setting('tasks',['box','polygon']); project.close()
    token=add_member(root,'Alice')
    server=TeamServer(root,port=0).start(); client=TeamClient(f'http://127.0.0.1:{server.server_address[1]}',token)
    replica=tmp_path/'alice'; Project(replica).close(); sync(replica,client)
    yield root,ids,client,replica
    server.stop()


def local_save(root,ident,label='cat',box=(0,0,.3,.4)):
    p=Project(root,create=False); p.save_annotations(ident,[Annotation(label,'box',list(box))]); p.close()


def links(root):
    p=Project(root,create=False)
    try: return {r['image_id']:(r['remote_revision'],r['dirty'],r['conflict']) for r in p.conn.execute('SELECT * FROM team_links')}
    finally: p.close()


def test_put_reply_is_the_save_it_made_not_a_later_one(team,monkeypatch):
    root,ident,a,b=team
    original=Project.save_annotations
    def racing(self,image_id,annotations,negative=False,actor='Local owner',**kwargs):
        revision=original(self,image_id,annotations,negative,actor=actor,**kwargs)
        if actor=='Alice':  # the owner saves in the gap between Alice's commit and her reply
            other=Project(root,create=False); original(other,image_id,[Annotation('cat','box',[.5,.5,.9,.9],'OWNER')]); other.close()
        return revision
    monkeypatch.setattr(Project,'save_annotations',racing)
    sent=payload(); reply=a.request(f'/state/{ident}',sent)
    assert reply['revision']==1 and reply['annotations']==sent['annotations'] and reply['status']=='done'
    now=a.request(f'/state/{ident}')
    assert now['revision']==2 and now['annotations'][0]['id']=='OWNER'


def test_a_refused_save_does_not_block_the_rest_of_the_sync(pair):
    root,(one,two),client,replica=pair
    host=Project(root,create=False); host.remove_label('cat'); host.close()
    local_save(replica,one,'cat'); local_save(replica,two,'dog')
    result=sync(replica,client)
    assert result['sent']==1 and [r['image'] for r in result['rejected']]==[one] and 'cat' in result['rejected'][0]['message']
    assert links(replica)[one][1:]==(1,0) and links(replica)[two][1:]==(0,0)
    assert client.request(f'/state/{two}')['revision']==1 and client.request(f'/state/{one}')['revision']==0
    calls=[]; ask=client.request
    client.request=lambda path,data=None:(calls.append((path,data is not None)),ask(path,data))[1]
    again=sync(replica,client)  # the same refused content is not sent again on every poll
    assert (f'/state/{one}',True) not in calls and [r['image'] for r in again['rejected']]==[one]
    local_save(replica,one,'dog')  # an edit makes it worth sending again
    final=sync(replica,client)
    assert final['sent']==1 and final['rejected']==[] and client.request(f'/state/{one}')['revision']==1


def test_taking_the_team_version_clears_a_refused_save(pair):
    root,(one,two),client,replica=pair
    host=Project(root,create=False); host.remove_label('cat'); host.close()
    local_save(replica,one,'cat')
    assert sync(replica,client)['rejected']
    resolve_conflict(replica,one,client,False)
    assert sync(replica,client)['rejected']==[] and links(replica)[one][1:]==(0,0)


def test_labels_removed_or_renamed_on_the_host_leave_the_replica(pair):
    root,(one,two),client,replica=pair
    host=Project(root,create=False); host.save_annotations(one,[Annotation('cat','box',[0,0,.5,.5])]); host.close()
    sync(replica,client)
    host=Project(root,create=False); host.rename_label('cat','feline'); host.remove_label('dog'); host.add_label('bird'); host.close()
    sync(replica,client)
    p=Project(replica,create=False)
    assert [r['name'] for r in p.labels()]==['bird','feline'] and p.load_annotations(one)[0].label=='feline'
    p.close()


def test_a_label_still_used_locally_is_kept_until_synced(pair):
    root,(one,two),client,replica=pair
    local_save(replica,one,'dog')
    p=Project(replica,create=False); p.conn.execute('UPDATE team_links SET conflict=1'); p.conn.commit(); p.close()  # held back
    host=Project(root,create=False); host.remove_label('dog'); host.close()
    sync(replica,client)
    p=Project(replica,create=False)
    assert 'dog' in [r['name'] for r in p.labels()] and p.load_annotations(one)[0].label=='dog'
    p.close()


def test_every_importable_image_type_syncs_and_an_unusable_one_is_skipped(pair):
    root,ids,client,replica=pair
    host=Project(root,create=False); added={}
    for name,kind in (('scan.tif','TIFF'),('scan2.TIFF','TIFF'),('old.bmp','BMP'),('anim.gif','GIF')):
        Image.new('RGB',(40,30),'white').save(root/name,format=kind); added[name]=host.add_image(root/name,40,30)
    host.close()
    result=sync(replica,client)
    assert sorted(result['changed'])==sorted(added[n] for n in ('scan.tif','scan2.TIFF','old.bmp'))
    assert [(s['image'],s['name']) for s in result['skipped']]==[(added['anim.gif'],'anim.gif')]
    assert sync(replica,client)['changed']==[]  # and the cursor moved past it


def test_a_truncated_image_download_is_never_kept(tmp_path):
    listener=socket.socket(); listener.bind(('127.0.0.1',0)); listener.listen(1)
    def serve():
        conn,_=listener.accept(); conn.recv(65536)
        conn.sendall(b'HTTP/1.0 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: 100000\r\n\r\n'+b'x'*1000); conn.close()
    thread=threading.Thread(target=serve,daemon=True); thread.start()
    target=tmp_path/'cache'/'image.png'
    with pytest.raises(ValueError,match='interrupted'): TeamClient(f'http://127.0.0.1:{listener.getsockname()[1]}','t').download(1,target)
    thread.join(5); listener.close()
    assert list(target.parent.iterdir())==[]


def test_download_reports_the_hosts_own_message(team,tmp_path):
    root,ident,a,b=team
    with pytest.raises(ValueError,match='Unknown image'): a.download(999,tmp_path/'x.png')
    (root/'source.png').unlink()
    with pytest.raises(ValueError,match='missing on the host'): a.download(ident,tmp_path/'x.png')


def test_host_restored_from_a_backup_cannot_be_overwritten_silently(pair,tmp_path):
    root,(one,two),client,replica=pair
    host=Project(root,create=False); host.backup(tmp_path/'backup.sqlite3')
    host.save_annotations(one,[Annotation('cat','box',[0,0,.2,.2],'LOST-1')]); host.save_annotations(two,[Annotation('cat','box',[0,0,.2,.2],'LOST-2')]); host.close()
    sync(replica,client)
    assert links(replica)=={one:(1,0,0),two:(1,0,0)}
    restored=Project.restore(tmp_path/'backup.sqlite3',tmp_path/'restored')
    restored.save_annotations(one,[Annotation('dog','box',[.5,.5,.9,.9],'NEW-1')])   # revision 1 again, different content
    restored.save_annotations(two,[Annotation('dog','box',[.5,.5,.9,.9],'NEW-2')]); restored.close()
    local_save(replica,two,'cat')  # an unsent local edit based on the lost revision 1
    server=TeamServer(tmp_path/'restored',port=0).start()
    try:
        again=TeamClient(f'http://127.0.0.1:{server.server_address[1]}',client.token)
        result=sync(replica,again)
        assert result['sent']==0 and result['conflicts']==[two] and one in result['changed']
        p=Project(replica,create=False)
        assert p.load_annotations(one)[0].id=='NEW-1' and p.load_annotations(two)[0].label=='cat'  # local work kept
        p.close()
        assert again.request(f'/state/{two}')['annotations'][0]['id']=='NEW-2'  # and the host's kept
        resolve_conflict(replica,two,again,False)
        assert links(replica)=={one:(1,0,0),two:(1,0,0)} and sync(replica,again)['conflicts']==[]
    finally: server.stop()


def test_a_cursor_beyond_the_hosts_history_starts_the_pull_again(pair):
    root,(one,two),client,replica=pair
    p=Project(replica,create=False); p.set_setting('remote_cursor',999); p.conn.execute('UPDATE team_links SET remote_revision=7'); p.conn.commit(); p.close()
    result=sync(replica,client)
    assert sorted(result['changed'])==[one,two] and links(replica)=={one:(0,0,0),two:(0,0,0)}
    p=Project(replica,create=False); assert p.setting('remote_cursor')<999; p.close()


def test_restore_starts_a_new_team_epoch(tmp_path):
    p=Project(tmp_path/'a'); first=p.team_epoch(); assert p.team_epoch()==first
    p.backup(tmp_path/'b.sqlite3'); p.close()
    restored=Project.restore(tmp_path/'b.sqlite3',tmp_path/'c')
    assert restored.team_epoch()!=first; restored.close()


def test_sync_with_a_0_4_host_and_refusal_of_another_protocol(pair):
    root,(one,two),client,replica=pair
    ask=client.request
    def old_host(path,data=None):
        reply=ask(path,data)
        for key in ('protocol','epoch','max_seq'): reply.pop(key,None)
        return reply
    client.request=old_host
    local_save(replica,one,'cat')
    assert sync(replica,client)['sent']==1
    def newer(path,data=None):
        reply=ask(path,data)
        if path=='/meta': reply['protocol']=2
        return reply
    client.request=newer
    with pytest.raises(ValueError,match='Update Lannotex'): sync(replica,client)


def test_one_save_cannot_ask_for_unbounded_polygon_validation(pair):
    root,(one,two),client,replica=pair
    comb=[[i/2000,(i%2)*.5] for i in range(1000)]
    data={'revision':0,'negative':False,'annotations':[Annotation('cat','polygon',comb).to_dict() for _ in range(51)]}
    started=time.monotonic()
    with pytest.raises(RejectedError,match='vertices'): client.request(f'/state/{one}',data)
    assert time.monotonic()-started<5 and client.request(f'/state/{one}')['revision']==0


def test_requests_are_strict_about_shape_and_say_little(team):
    root,ident,a,b=team
    assert raw(a,'/meta',auth='{}')[0]==401                                  # a bare token is not a Bearer token
    assert raw(a,'/meta',auth=None)[0]==401 and raw(a,'/meta',method='POST',body=b'{}',auth=None)[0]==401
    for method in ('POST','DELETE','PATCH','OPTIONS'):
        code,body=raw(a,f'/state/{ident}',method=method,body=b'{}' if method!='OPTIONS' else None)
        assert code==405 and json.loads(body)=={'error':'Method not allowed'}
    assert raw(a,'/meta',method='HEAD')==(405,b'')
    assert raw(a,'/state/'+'9'*30)[0]==404 and raw(a,'/state/%C2%B2')[0]==404
    assert raw(a,'/changes?after='+'9'*30)==(400,b'{"error": "Malformed request"}')
    for body in (b'{not json',b'[]',b'{"revision":0}',b'{"revision":0,"negative":false,"annotations":["x"]}',
                 b'{"revision":0,"negative":false,"annotations":[{"label":"cat"}]}',
                 b'{"revision":true,"negative":false,"annotations":[]}', b'['*5000):
        assert raw(a,f'/state/{ident}',method='PUT',body=body)==(400,b'{"error": "Malformed request"}'), body[:40]
    assert a.request(f'/state/{ident}')['revision']==0


def test_oversized_save_gets_a_readable_refusal(team):
    root,ident,a,b=team
    code,body=raw(a,f'/state/{ident}',method='PUT',body=b' '*(5*1024*1024))
    assert code==413 and b'4 MiB' in body
    big={'revision':0,'negative':False,'annotations':[{'pad':'x'*(5*1024*1024)}]}
    with pytest.raises(RejectedError,match='4 MiB'): a.request(f'/state/{ident}',big)


def test_annotation_id_used_on_another_image_is_refused_not_a_host_failure(pair):
    root,(one,two),client,replica=pair
    shape=Annotation('cat','box',[.1,.1,.6,.6]).to_dict()
    client.request(f'/state/{one}',{'revision':0,'negative':False,'annotations':[shape]})
    with pytest.raises(RejectedError,match='already used'): client.request(f'/state/{two}',{'revision':0,'negative':False,'annotations':[shape]})


def test_a_reply_too_large_to_read_skips_that_image_only(pair,monkeypatch):
    root,(one,two),client,replica=pair
    host=Project(root,create=False)
    host.save_annotations(one,[Annotation('cat','box',[0,0,.5,.5]) for _ in range(60)]); host.save_annotations(two,[Annotation('cat','box',[0,0,.5,.5])]); host.close()
    monkeypatch.setattr(team_module,'MAX_REPLY',3000)
    result=sync(replica,client)
    assert result['changed']==[two] and [s['image'] for s in result['skipped']]==[one] and 'too large' in result['skipped'][0]['message']


def test_client_survives_an_error_body_that_is_not_ours():
    listener=socket.socket(); listener.bind(('127.0.0.1',0)); listener.listen(2)
    def serve():
        for body in (b'<html>proxy error</html>',b'["not","a","dict"]'):
            conn,_=listener.accept(); conn.recv(65536)
            conn.sendall(b'HTTP/1.0 502 Bad Gateway\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body); conn.close()
    thread=threading.Thread(target=serve,daemon=True); thread.start()
    client=TeamClient(f'http://127.0.0.1:{listener.getsockname()[1]}','t')
    for _ in range(2):
        with pytest.raises(ValueError,match='HTTP 502'): client.request('/meta')
    thread.join(5); listener.close()


def test_invite_rejects_duplicate_and_reserved_names(team):
    root,ident,a,b=team
    with pytest.raises(ValueError,match='already has access'): add_member(root,' alice ')
    with pytest.raises(ValueError,match='reserved'): add_member(root,'local owner')
    with pytest.raises(ValueError): add_member(root,'   ')
    p=Project(root,create=False); p.conn.execute("UPDATE team_members SET active=0 WHERE name='Alice'"); p.conn.commit(); p.close()
    assert add_member(root,'Alice')  # a revoked name can be invited again


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1',0)); return probe.getsockname()[1]


def test_half_a_tls_configuration_fails_closed_and_frees_the_port(team,tmp_path):
    root,*_=team; port=free_port()
    with pytest.raises(ValueError,match='both'): TeamServer(root,port=port,key='key.pem')
    with pytest.raises(ValueError,match='both'): TeamServer(root,port=port,cert='cert.pem')
    with pytest.raises(ValueError,match='could not be loaded'): TeamServer(root,port=port,cert=tmp_path/'none.pem',key=tmp_path/'none.key')
    TeamServer(root,port=port).server_close()  # nothing above left it bound


def test_stop_does_not_hang_when_the_server_never_ran(team):
    root,*_=team
    finished=threading.Event()
    def run(): TeamServer(root,port=0).stop(); finished.set()
    threading.Thread(target=run,daemon=True).start()
    assert finished.wait(5)


def test_an_idle_connection_is_dropped_and_cannot_hold_a_thread(team,monkeypatch):
    root,ident,a,b=team
    monkeypatch.setattr(team_module.TeamHandler,'timeout',.3)
    port=int(a.url.rsplit(':',1)[1])
    with socket.create_connection(('127.0.0.1',port)) as idle:
        idle.settimeout(5)
        assert idle.recv(1)==b''  # closed by the host, with nothing sent
    assert a.request('/meta')['reviewer']=='Alice'


@pytest.mark.parametrize('limit',['MAX_PER_PEER','MAX_CONNECTIONS'])
def test_connections_are_bounded_and_the_surplus_is_refused_at_once(team,monkeypatch,limit):
    root,ident,a,b=team
    monkeypatch.setattr(team_module,'MAX_PER_PEER',4); monkeypatch.setattr(team_module,'MAX_CONNECTIONS',4)
    monkeypatch.setattr(team_module,limit,100)  # so the other limit is the one that refuses
    port=int(a.url.rsplit(':',1)[1])
    held=[socket.create_connection(('127.0.0.1',port)) for _ in range(4)]
    try:
        time.sleep(.3)
        started=time.monotonic()
        with pytest.raises(OSError): urlopen(Request(a.url+'/meta',headers={'Authorization':'Bearer '+a.token}),timeout=10)
        assert time.monotonic()-started<3
    finally:
        for sock in held: sock.close()
    deadline=time.monotonic()+5
    while True:
        try: assert a.request('/meta')['reviewer']=='Alice'; break
        except OSError:
            if time.monotonic()>deadline: raise
            time.sleep(.1)


@pytest.fixture
def tls(team,tmp_path):
    root,*_=team; cert,key=tmp_path/'cert.pem',tmp_path/'key.pem'
    try:
        made=subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout',str(key),'-out',str(cert),'-days','1',
                             '-subj','/CN=127.0.0.1','-addext','subjectAltName=IP:127.0.0.1'],capture_output=True,timeout=60)
    except (OSError,subprocess.TimeoutExpired): pytest.skip('openssl is not available')
    if made.returncode: pytest.skip('openssl could not make a test certificate')
    server=TeamServer(root,port=0,cert=cert,key=key).start()
    yield server,cert
    server.stop()


def test_a_silent_tls_connection_does_not_stall_other_reviewers(team,tls):
    root,ident,a,b=team; server,cert=tls
    port=server.server_address[1]; context=ssl.create_default_context(cafile=str(cert))
    def meta():
        request=Request(f'https://127.0.0.1:{port}/meta',headers={'Authorization':'Bearer '+a.token})
        with urlopen(request,timeout=5,context=context) as r: return json.loads(r.read())
    assert meta()['reviewer']=='Alice'
    with socket.create_connection(('127.0.0.1',port)):  # connects, then never starts the handshake
        time.sleep(.2)
        assert meta()['reviewer']=='Alice'
    finished=threading.Event()
    with socket.create_connection(('127.0.0.1',port)):
        threading.Thread(target=lambda:(server.stop(),finished.set()),daemon=True).start()
        assert finished.wait(5)  # and stopping does not wait on it either
