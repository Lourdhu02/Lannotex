"""Explicit, authenticated team hosting. SQLite is accessed only on the host.

Desktop clients keep private local replicas and an outbox. HTTP work runs in jobs,
never the Qt UI thread. Plain HTTP is for trusted LAN/VPN; CLI supports TLS.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import ssl
import tempfile
import threading
import uuid
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

from . import __version__
from .domain import Annotation, validate_all
from .storage import ConflictError, Project

# Sent in /meta. A client refuses a host that speaks a different one; a host that sends none is 0.4.
PROTOCOL = 1
OWNER = 'Local owner'  # the audit name of saves made on the host itself
MAX_BODY = 4*1024*1024  # one image's annotations, as JSON
MAX_REPLY = 8*1024*1024
MAX_IMAGE = 256*1024*1024
# Validating a polygon can cost O(n²) for a contrived shape; bound what one request can ask for.
MAX_VERTICES = 50_000
MAX_CONNECTIONS = 64
# One computer cannot take every slot, so a single bad peer cannot lock the others out.
MAX_PER_PEER = 8
SOCKET_TIMEOUT = 15
# Keep in step with workers.FORMATS. Importing workers here would pull Qt into the headless host.
IMAGE_SUFFIXES = ('.jpg', '.jpeg', '.png', '.webp', '.tif', '.tiff', '.bmp')


class RejectedError(ValueError):
    """The host refused this one item for good (HTTP 400 or 413). Sending it again unchanged cannot help."""


def add_member(root, name):
    name=name.strip() if isinstance(name,str) else ''
    if not name or len(name)>120: raise ValueError('Enter a reviewer name of 1–120 characters')
    if name.casefold()==OWNER.casefold(): raise ValueError(f'"{OWNER}" is reserved for the project host')
    token=secrets.token_urlsafe(32); project=Project(root,create=False)
    try:
        # The audit history records saves by name, so two active reviewers must not share one.
        if any(r[0].casefold()==name.casefold() for r in project.conn.execute('SELECT name FROM team_members WHERE active=1')):
            raise ValueError(f'A reviewer named "{name}" already has access. Revoke it first, or choose another name.')
        with project.conn:
            project.conn.execute('INSERT INTO team_members(id,name,token_hash) VALUES(?,?,?)',
                                 (uuid.uuid4().hex,name,hashlib.sha256(token.encode()).hexdigest()))
        return token
    finally: project.close()


class TeamServer(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self, root, host='127.0.0.1', port=8765, cert=None, key=None):
        # Fail closed: half a TLS configuration must never fall back to plain HTTP.
        if bool(cert)!=bool(key): raise ValueError('TLS needs both a certificate and a private key')
        self.context=None
        if cert:
            try:
                self.context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); self.context.load_cert_chain(cert,key)
            except OSError as e: raise ValueError(f'The TLS certificate or key could not be loaded: {e}') from None
        self.root=Path(root).resolve()
        project=Project(self.root,create=False)
        try:
            if not project.setting('project_id'): project.set_setting('project_id',str(uuid.uuid4()))
            project.team_epoch()
        finally: project.close()
        self.peers={}; self.peers_lock=threading.Lock()  # open connections per client address
        self.thread=None
        # Last, so nothing above can fail with the port already bound.
        super().__init__((host,port),TeamHandler)

    def project(self):
        """A connection for one request. Migrations already ran at start-up, so this takes no lock."""
        return Project(self.root,create=False,migrate=False)

    def get_request(self):
        """Accept without the TLS handshake: that runs in the handler thread, under a timeout,
        so one silent connection cannot stall every other reviewer."""
        sock,address=self.socket.accept()
        try:
            sock.settimeout(SOCKET_TIMEOUT)
            if self.context: sock=self.context.wrap_socket(sock,server_side=True,do_handshake_on_connect=False)
        except OSError:
            sock.close(); raise
        return sock,address

    def process_request(self, request, client_address):
        peer=client_address[0]
        with self.peers_lock:
            full=sum(self.peers.values())>=MAX_CONNECTIONS or self.peers.get(peer,0)>=MAX_PER_PEER
            if not full: self.peers[peer]=self.peers.get(peer,0)+1
        if full:
            self.shutdown_request(request); return  # Refuse at once instead of queueing threads.
        try: super().process_request(request,client_address)
        except BaseException:
            self._release(peer); raise

    def process_request_thread(self, request, client_address):
        try: super().process_request_thread(request,client_address)
        finally: self._release(client_address[0])

    def _release(self, peer):
        with self.peers_lock:
            if self.peers.get(peer,0)<=1: self.peers.pop(peer,None)
            else: self.peers[peer]-=1

    def handle_error(self, request, client_address): pass  # Failed handshakes and resets are routine; never print peers.

    def start(self):
        self.thread=threading.Thread(target=self.serve_forever,daemon=True); self.thread.start(); return self

    def stop(self):
        # shutdown() waits for serve_forever, so it would block forever if that never ran.
        if self.thread and self.thread.is_alive(): self.shutdown()
        self.server_close()
        if self.thread: self.thread.join(timeout=3)


def _plain_number(text):
    """Digits only, and few enough that SQLite can hold the value."""
    return isinstance(text,str) and text.isascii() and text.isdigit() and len(text)<=18


class TeamHandler(BaseHTTPRequestHandler):
    server_version=f'Lannotex/{__version__}'
    timeout=SOCKET_TIMEOUT  # Applies from the first byte, so an idle connection cannot hold a thread.
    def log_message(self,*args): pass  # Never log access tokens or private image names.

    def setup(self):
        if isinstance(self.request,ssl.SSLSocket): self.request.do_handshake()
        super().setup()

    def reply(self,code,payload):
        raw=json.dumps(payload).encode()
        self.send_response(code); self.send_header('Content-Type','application/json')
        if code==405: self.send_header('Allow','GET, PUT')
        self.send_header('Content-Length',str(len(raw))); self.send_header('Cache-Control','no-store'); self.end_headers()
        if self.command!='HEAD': self.wfile.write(raw)

    def reject(self,code,message,limit=MAX_REPLY):
        """Refuse a request. An unread body is discarded first (up to `limit`), because closing
        with data still unread resets the connection and the client never sees the reason."""
        if not self.consumed:
            self.consumed=True
            try:
                size=int(self.headers.get('Content-Length') or 0)
                if size>limit: size=0; self.close_connection=True
                while size>0:
                    chunk=self.rfile.read(min(size,65536))
                    if not chunk: break
                    size-=len(chunk)
            except (ValueError,OSError): self.close_connection=True
        self.reply(code,{'error':message})

    def do_GET(self): self.dispatch(False)
    def do_PUT(self): self.dispatch(True)
    def refuse(self): self.dispatch(None)
    do_POST=do_DELETE=do_PATCH=do_OPTIONS=do_HEAD=refuse

    def dispatch(self,write):
        project=None; self.consumed=False
        try:
            self.connection.settimeout(SOCKET_TIMEOUT)
            project=self.server.project()
            header=self.headers.get('Authorization',''); member=None
            if header.startswith('Bearer '):
                member=project.conn.execute('SELECT * FROM team_members WHERE token_hash=? AND active=1',(hashlib.sha256(header[7:].encode()).hexdigest(),)).fetchone()
            if not member: self.reject(401,'Invalid or revoked reviewer token',65536); return
            if write is None: self.reject(405,'Method not allowed'); return
            parsed=urlparse(self.path); route=parsed.path.strip('/').split('/'); query=parse_qs(parsed.query)
            if route==['meta'] and not write:
                self.reply(200,{'project_id':project.setting('project_id'),'name':project.setting('name',project.root.name),
                    'tasks':project.setting('tasks',['box','polygon','classification']),'labels':[dict(r) for r in project.labels()],
                    'reviewer':member['name'],'protocol':PROTOCOL,'epoch':project.setting('team_epoch'),
                    'max_seq':project.conn.execute('SELECT MAX(seq) FROM team_changes').fetchone()[0] or 0}); return
            if route==['changes'] and not write:
                after=query.get('after',['0'])[0]
                if not _plain_number(after): self.reject(400,'Malformed request'); return
                after=int(after)
                project.conn.execute('BEGIN')
                changes=project.conn.execute('SELECT seq,image_id FROM team_changes WHERE seq>? ORDER BY seq LIMIT 128',(after,)).fetchall()
                images=[]
                for ident in dict.fromkeys(r['image_id'] for r in changes):
                    row=project.image(ident)
                    if row:
                        data=dict(row); data['path']=Path(data['path']).name
                        data['revision']=project.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(ident,)).fetchone()[0]
                        images.append(data)
                self.reply(200,{'images':images,'cursor':changes[-1]['seq'] if changes else after,'more':len(changes)==128,
                                'max_seq':project.conn.execute('SELECT MAX(seq) FROM team_changes').fetchone()[0] or 0}); return
            if len(route)!=2 or route[0] not in ('state','image') or not _plain_number(route[1]): self.reject(404,'Unknown endpoint'); return
            ident=int(route[1]); image=project.image(ident)
            if image is None: self.reject(404,'Unknown image'); return
            if route[0]=='image' and not write:
                path=project.resolve(image['path'])
                # IDs resolve exclusively through project records, never URL paths.
                with path.open('rb') as stream:
                    size=os.fstat(stream.fileno()).st_size
                    if size>MAX_IMAGE: self.reply(413,{'error':'Image exceeds 256 MiB transfer limit'}); return
                    self.send_response(200); self.send_header('Content-Type','application/octet-stream'); self.send_header('Content-Length',str(size)); self.end_headers()
                    while chunk:=stream.read(1024*1024): self.wfile.write(chunk)
                return
            if route[0]!='state': self.reject(405,'Method not allowed'); return
            if write:
                length=self.headers.get('Content-Length','')
                if not _plain_number(length) or int(length)==0: self.reject(400,'Malformed request'); return
                if int(length)>MAX_BODY: self.reject(413,'Annotation payload must be under 4 MiB'); return
                raw=self.rfile.read(int(length)); self.consumed=True
                try: data=json.loads(raw)
                except (ValueError,RecursionError): self.reply(400,{'error':'Malformed request'}); return
                # bool is an int in Python: `true` must not pass as revision 1.
                if (not isinstance(data,dict) or type(data.get('revision')) is not int or not isinstance(data.get('negative'),bool)
                        or not isinstance(data.get('annotations'),list) or not all(isinstance(a,dict) for a in data['annotations'])):
                    self.reply(400,{'error':'Malformed request'}); return
                if len(data['annotations'])>10000: raise ValueError('Too many annotations')
                if sum(len(a['geometry']) for a in data['annotations'] if isinstance(a.get('geometry'),list))>MAX_VERTICES:
                    raise ValueError(f'Too many polygon vertices in one save (the limit is {MAX_VERTICES:,})')
                anns=[Annotation.from_dict(a) for a in data['annotations']]
                allowed=set(project.setting('tasks',['box','polygon','classification']))
                if any(a.kind not in allowed for a in anns): raise ValueError('Annotation type is not enabled for this pipeline')
                revision=project.save_annotations(ident,anns,data['negative'],actor=member['name'],expected_revision=data['revision'],clear_draft=False)
                # Answer with what this request saved. Reading it back in a second transaction could
                # return someone else's later save, which the client would then take for its own.
                self.reply(200,{'revision':revision,'annotations':[a.to_dict() for a in anns],'negative':data['negative'],
                                'status':'empty' if data['negative'] else 'done' if anns else 'new'}); return
            # A read transaction keeps revision, annotations and status consistent.
            project.conn.execute('BEGIN')
            revision=project.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(ident,)).fetchone()[0]
            annotations=project.load_annotations(ident); status=project.image(ident)['status']
            self.reply(200,{'revision':revision,'annotations':[a.to_dict() for a in annotations],'negative':status=='empty','status':status})
        except ConflictError as e: self.reject(409,str(e))
        # Python's own exception text says nothing useful to a client and describes our internals.
        except (KeyError,TypeError,AttributeError,RecursionError,OverflowError): self.reject(400,'Malformed request')
        except ValueError as e: self.reject(400,str(e))
        except FileNotFoundError: self.reject(404,'Source image is missing on the host')
        except (BrokenPipeError,ConnectionResetError,TimeoutError): pass
        except Exception: self.reject(500,'Host operation failed; no successful save was confirmed')
        finally:
            if project: project.close()


def _host_message(error):
    """The host's own explanation of an HTTP error, or a plain fallback when the body is not ours."""
    try:
        body=json.loads(error.read(65536)); message=body.get('error') if isinstance(body,dict) else None
    except (ValueError,OSError): message=None
    return message if isinstance(message,str) and message else f'The host answered with HTTP {error.code}'


class TeamClient:
    def __init__(self,url,token):
        self.url=url.rstrip('/'); self.token=token
        parsed=urlparse(self.url)
        if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError('Enter a plain http:// or https:// host URL')

    def request(self,path,data=None):
        raw=json.dumps(data).encode() if data is not None else None
        if raw is not None and len(raw)>MAX_BODY:
            raise RejectedError('This image has too many annotations to send to the team host (the limit is 4 MiB)')
        req=Request(self.url+path,data=raw,
                    headers={'Authorization':'Bearer '+self.token,'Content-Type':'application/json'},method='PUT' if data is not None else 'GET')
        try:
            with urlopen(req,timeout=10) as response: body=response.read(MAX_REPLY+1)
        except HTTPError as e:
            message=_host_message(e)
            if e.code==409: raise ConflictError(message) from e
            if e.code in (400,413): raise RejectedError(message) from e
            raise ValueError(message) from e
        # A truncated reply would only fail later as a confusing JSON error.
        if len(body)>MAX_REPLY: raise RejectedError('The host reply is too large to read (the limit is 8 MiB)')
        try: result=json.loads(body)
        except ValueError: result=None
        if not isinstance(result,dict): raise ValueError('The host sent a reply Lannotex could not read')
        return result

    def download(self,ident,path,cancel=None):
        path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
        req=Request(self.url+f'/image/{ident}',headers={'Authorization':'Bearer '+self.token})
        fd,temp=tempfile.mkstemp(dir=path.parent,suffix='.part')
        try:
            with os.fdopen(fd,'wb') as stream, urlopen(req,timeout=15) as response:
                expected=response.headers.get('Content-Length'); total=0
                while chunk:=response.read(1024*1024):
                    if cancel and cancel.is_set(): raise ValueError('Download cancelled')
                    total+=len(chunk)
                    if total>MAX_IMAGE: raise ValueError('Image transfer exceeds 256 MiB')
                    stream.write(chunk)
                # A dropped connection ends the read without an error; never keep a partial image.
                if _plain_number(expected) and total!=int(expected):
                    raise ValueError('The image download was interrupted. It will be fetched again.')
                stream.flush(); os.fsync(stream.fileno())
            os.replace(temp,path)
        except HTTPError as e: raise ValueError(_host_message(e)) from e
        except HTTPException as e: raise ValueError('The image download was interrupted. It will be fetched again.') from e
        finally:
            if os.path.exists(temp): os.unlink(temp)


def _fingerprint(payload):
    return hashlib.sha256(json.dumps([payload['annotations'],payload['negative']],sort_keys=True).encode()).hexdigest()


def _store(local,key,value):
    """Write a setting inside the caller's transaction."""
    local.conn.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(key,json.dumps(value)))


def sync_replica(root,client,cancel,progress):
    """Push local outbox, then pull incremental changes; preserve drafts/conflicts.

    One image the host refuses, or one this replica cannot use, is reported and skipped; it
    never blocks the others. Returns `rejected` (local saves the host refused: they stay
    local and are sent again once edited) and `skipped` (host images not pulled), each a list
    of {'image', 'message'}.
    """
    local=Project(root,create=False); conflicts=[]; changed=[]; skipped=[]; sent=0
    try:
        meta=client.request('/meta')
        if meta.get('protocol',PROTOCOL)!=PROTOCOL:
            raise ValueError('The team host uses a different version of team sync. Update Lannotex on this computer and on the host to the same version.')
        if local.setting('remote_id') not in (None,meta['project_id']): raise ValueError('This cache belongs to a different team project')
        local.set_setting('remote_id',meta['project_id']); local.set_setting('team_remote',client.url)
        local.set_setting('tasks',meta['tasks']); local.set_setting('name',meta['name']); local.set_setting('reviewer',meta['reviewer'])
        with local.conn:
            for lab in meta['labels']:
                local.conn.execute('INSERT OR REPLACE INTO labels VALUES(?,?)',(lab['name'],lab['color']))
        # If the host restored a backup, its revisions and change sequence went backwards and are
        # being reused, so nothing this replica remembers about them can be trusted: pull
        # everything again, and make every unsent local save an explicit conflict.
        epoch=meta.get('epoch'); known=local.setting('remote_epoch'); cursor=local.setting('remote_cursor',0)
        rewound=bool(epoch and known and epoch!=known) or (type(meta.get('max_seq')) is int and cursor>meta['max_seq'])
        if rewound or (epoch and epoch!=known):
            with local.conn:
                if rewound:
                    local.conn.execute('UPDATE team_links SET conflict=1 WHERE dirty=1')
                    local.conn.execute('UPDATE team_links SET remote_revision=-1')
                    _store(local,'remote_cursor',0); cursor=0
                if epoch: _store(local,'remote_epoch',epoch)
        # Saves the host refused, by image id: {'fingerprint', 'message'}. The same content is not
        # sent again on every poll; an edit changes the fingerprint and the save is tried once more.
        rejected=local.setting('team_rejected',{}) or {}; before=json.dumps(rejected,sort_keys=True)
        for link in local.conn.execute('SELECT * FROM team_links WHERE dirty=1 AND conflict=0').fetchall():
            if cancel.is_set(): break
            ident=link['image_id']; row=local.image(ident)
            payload={'revision':link['remote_revision'],'annotations':[a.to_dict() for a in local.load_annotations(ident)],'negative':row['status']=='empty'}
            fingerprint=_fingerprint(payload)
            if rejected.get(str(ident),{}).get('fingerprint')==fingerprint: continue
            try: result=client.request(f'/state/{ident}',payload)
            except ConflictError:
                with local.conn: local.conn.execute('UPDATE team_links SET conflict=1 WHERE image_id=?',(ident,))
                rejected.pop(str(ident),None); conflicts.append(ident); continue
            except RejectedError as e:
                rejected[str(ident)]={'fingerprint':fingerprint,'message':str(e)}; continue
            rejected.pop(str(ident),None)
            with local.conn:
                # A user may have edited again while the request was in flight.
                current=[a.to_dict() for a in local.load_annotations(ident)]
                same=current==payload['annotations'] and (local.image(ident)['status']=='empty')==payload['negative']
                local.conn.execute('UPDATE team_links SET remote_revision=?,dirty=? WHERE image_id=?',(result['revision'],0 if same else 1,ident))
            sent+=1
        while not cancel.is_set():
            page=client.request('/changes?after='+str(cursor))
            for remote in page['images']:
                ident=remote['id']; link=local.conn.execute('SELECT * FROM team_links WHERE image_id=?',(ident,)).fetchone()
                draft=local.conn.execute('SELECT 1 FROM drafts WHERE image_id=?',(ident,)).fetchone()
                if link and (link['dirty'] or draft):
                    if remote['revision']!=link['remote_revision']:
                        conflicts.append(ident)
                        with local.conn: local.conn.execute('UPDATE team_links SET conflict=1 WHERE image_id=?',(ident,))
                    continue
                if link and remote['revision']==link['remote_revision']: continue
                name=Path(str(remote['path'])).name
                try:
                    if Path(name).suffix.lower() not in IMAGE_SUFFIXES: raise RejectedError('This image type is not supported')
                    ref=f'images/{ident:08d}_{name}'
                    if Path(ref).name!=ref.split('/')[-1] or '\\' in ref: raise RejectedError('The file name is not safe to store')
                    state=client.request(f'/state/{ident}')
                    annotations=[Annotation.from_dict(a) for a in state['annotations']]
                    errors=validate_all(annotations,{r['name'] for r in local.labels()},state['negative'])
                    if errors: raise RejectedError('; '.join(errors))
                except RejectedError as e:
                    skipped.append({'image':ident,'name':name,'message':str(e)}); continue
                with local.conn:
                    local.conn.execute('BEGIN IMMEDIATE')
                    latest=local.conn.execute('SELECT * FROM team_links WHERE image_id=?',(ident,)).fetchone()
                    has_draft=local.conn.execute('SELECT 1 FROM drafts WHERE image_id=?',(ident,)).fetchone()
                    if latest and (latest['dirty'] or has_draft):
                        if state['revision']!=latest['remote_revision']:
                            local.conn.execute('UPDATE team_links SET conflict=1 WHERE image_id=?',(ident,)); conflicts.append(ident)
                        continue
                    local.conn.execute('INSERT OR IGNORE INTO images(id,path,width,height,status) VALUES(?,?,?,?,?)',(ident,ref,remote['width'],remote['height'],state['status']))
                    local.conn.execute('DELETE FROM annotations WHERE image_id=?',(ident,))
                    local.conn.executemany('INSERT INTO annotations(id,image_id,data,label,kind) VALUES(?,?,?,?,?)',
                                           [(a.id,ident,json.dumps(a.to_dict()),a.label,a.kind) for a in annotations])
                    local.conn.execute('UPDATE images SET status=? WHERE id=?',(state['status'],ident))
                    local.conn.execute('UPDATE revisions SET revision=revision+1 WHERE image_id=?',(ident,))
                    local.conn.execute('INSERT OR REPLACE INTO team_links VALUES(?,?,0,0)',(ident,state['revision']))
                changed.append(ident)
            cursor=page['cursor']; local.set_setting('remote_cursor',cursor)
            progress(len(changed),f'Synced {len(changed)} images · {sent} saves sent')
            if not page['more']:
                # The host owns the label list. One it renamed or removed goes from here too,
                # unless local work still uses it; then it goes once that work is synced.
                keep={lab['name'] for lab in meta['labels']}
                for row in local.labels():
                    if row['name'] not in keep:
                        try: local.remove_label(row['name'])
                        except ValueError: pass
                break
        waiting={r[0] for r in local.conn.execute('SELECT image_id FROM team_links WHERE dirty=1 AND conflict=0')}
        rejected={k:v for k,v in rejected.items() if int(k) in waiting}
        if json.dumps(rejected,sort_keys=True)!=before: local.set_setting('team_rejected',rejected)
        conflicts.extend(row[0] for row in local.conn.execute('SELECT image_id FROM team_links WHERE conflict=1'))
        return {'changed':changed,'conflicts':list(set(conflicts)),'sent':sent,'root':str(root),'meta':meta,
                'rejected':[{'image':int(k),'message':v['message']} for k,v in sorted(rejected.items(),key=lambda kv:int(kv[0]))],
                'skipped':skipped}
    finally: local.close()


def resolve_conflict(root,ident,client,keep_local):
    """Settle one image against the host: publish the local version, or take the host's.
    Taking the host's version is also the way out for a save the host refused."""
    local=Project(root,create=False)
    try:
        state=client.request(f'/state/{ident}')
        if keep_local:
            anns,negative,_=local.load_state(ident)
            state=client.request(f'/state/{ident}',{'revision':state['revision'],'annotations':[a.to_dict() for a in anns],'negative':negative})
        with local.conn:
            local.conn.execute('DELETE FROM annotations WHERE image_id=?',(ident,))
            local.conn.executemany('INSERT INTO annotations(id,image_id,data,label,kind) VALUES(?,?,?,?,?)',
                                   [(a['id'],ident,json.dumps(a),a['label'],a['kind']) for a in state['annotations']])
            local.conn.execute('DELETE FROM drafts WHERE image_id=?',(ident,))
            local.conn.execute('UPDATE images SET status=? WHERE id=?',(state['status'],ident))
            local.conn.execute('UPDATE revisions SET revision=revision+1 WHERE image_id=?',(ident,))
            local.conn.execute('UPDATE team_links SET remote_revision=?,dirty=0,conflict=0 WHERE image_id=?',(state['revision'],ident))
            rejected=local.setting('team_rejected',{}) or {}
            if rejected.pop(str(ident),None) is not None: _store(local,'team_rejected',rejected)
        return ident
    finally: local.close()
