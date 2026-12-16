"""Versioned SQLite projects. Every worker owns its connection."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path

from .domain import Annotation, annotation_json, validate_all

# Migration 1 matches the shipped prototype; changes are appended.
MIGRATIONS = [
    ["CREATE TABLE IF NOT EXISTS images(id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, width INTEGER, height INTEGER, status TEXT NOT NULL DEFAULT 'new')",
     "CREATE TABLE IF NOT EXISTS labels(name TEXT PRIMARY KEY, color TEXT NOT NULL DEFAULT '#38bdf8')",
     "CREATE TABLE IF NOT EXISTS annotations(id TEXT PRIMARY KEY, image_id INTEGER NOT NULL, data TEXT NOT NULL, FOREIGN KEY(image_id) REFERENCES images(id))",
     "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)"],
    ["CREATE INDEX IF NOT EXISTS annotations_image ON annotations(image_id)",
     "CREATE INDEX IF NOT EXISTS images_status ON images(status)",
     "CREATE TABLE IF NOT EXISTS drafts(image_id INTEGER PRIMARY KEY REFERENCES images(id), data TEXT NOT NULL, negative INTEGER NOT NULL DEFAULT 0)"],
    ["CREATE TABLE revisions(image_id INTEGER PRIMARY KEY REFERENCES images(id), revision INTEGER NOT NULL DEFAULT 0)",
     "CREATE TABLE team_members(id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL, active INTEGER NOT NULL DEFAULT 1)",
     "CREATE TABLE team_audit(id INTEGER PRIMARY KEY AUTOINCREMENT, image_id INTEGER NOT NULL, member TEXT NOT NULL, revision INTEGER NOT NULL, saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
     "CREATE TABLE team_changes(seq INTEGER PRIMARY KEY AUTOINCREMENT, image_id INTEGER NOT NULL)",
     "CREATE TABLE team_links(image_id INTEGER PRIMARY KEY REFERENCES images(id), remote_revision INTEGER NOT NULL DEFAULT 0, dirty INTEGER NOT NULL DEFAULT 0, conflict INTEGER NOT NULL DEFAULT 0)",
     "INSERT INTO revisions(image_id) SELECT id FROM images",
     "INSERT INTO team_changes(image_id) SELECT id FROM images",
     "CREATE TRIGGER image_added AFTER INSERT ON images BEGIN INSERT INTO revisions(image_id) VALUES(NEW.id); INSERT INTO team_changes(image_id) VALUES(NEW.id); END"],
    ["ALTER TABLE team_audit ADD COLUMN data TEXT NOT NULL DEFAULT '[]'",
     "ALTER TABLE team_audit ADD COLUMN negative INTEGER NOT NULL DEFAULT 0"],
    ["ALTER TABLE drafts ADD COLUMN base_revision INTEGER"],
    # Label and kind were only readable by parsing every annotation's JSON in Python.
    ["ALTER TABLE annotations ADD COLUMN label TEXT",
     "ALTER TABLE annotations ADD COLUMN kind TEXT",
     # json_valid: one damaged row must not make the whole project impossible to open. For
     # every readable row the result is the same as without the guard.
     "UPDATE annotations SET label=json_extract(data,'$.label'), kind=json_extract(data,'$.kind') WHERE json_valid(data)",
     "CREATE INDEX IF NOT EXISTS annotations_label ON annotations(label)",
     "ALTER TABLE drafts ADD COLUMN history TEXT"]
]


_CONTROL = re.compile(r'[\x00-\x1f\x7f]')


def clean_label(name):
    """A label is 1–120 printable characters; control characters break XML and YAML exports."""
    name = name.strip() if isinstance(name, str) else ''
    if not name or len(name) > 120: raise ValueError('Enter a label of 1–120 characters')
    if _CONTROL.search(name): raise ValueError('A label cannot contain line breaks or control characters')
    return name


def _relabel_history(history, old, new):
    """Rename a label inside a draft's serialized undo history; None when it cannot be read."""
    try:
        state = json.loads(history)
        for stack in ('undo', 'redo'):
            for edit in state.get(stack, ()):
                for a in [*edit.get('added', ()), *edit.get('removed', ()),
                          *(side for pair in edit.get('updated', ()) for side in pair)]:
                    if a.get('label') == old: a['label'] = new
        return json.dumps(state, separators=(',', ':'))
    except (ValueError, TypeError, AttributeError):
        return None


def atomic_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.lannotex-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp): os.unlink(temp)


class Project:
    def __init__(self, root, create=True, migrate=True):
        self.root = Path(root).resolve()
        self.db_path = self.root / 'project.sqlite3'
        if not create and not self.db_path.is_file(): raise FileNotFoundError('No project.sqlite3 in this folder')
        self.root.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, timeout=5)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute('PRAGMA foreign_keys=ON')
            # Refuse a newer project before anything, even the journal mode, is changed in it.
            self._check_version()
            self.conn.execute('PRAGMA journal_mode=WAL')
            self.conn.execute('PRAGMA synchronous=FULL')
            # The team server migrates once at start-up; its request threads skip this so they
            # do not serialize behind BEGIN IMMEDIATE on every request.
            if migrate: self._migrate()
        except Exception:
            self.conn.close()
            raise

    def _check_version(self):
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='migrations'").fetchone(): return
        newest = self.conn.execute('SELECT MAX(version) FROM migrations').fetchone()[0]
        if newest and newest > len(MIGRATIONS): raise ValueError('Project requires a newer Lannotex version')

    def _migrate(self):
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            self.conn.execute('CREATE TABLE IF NOT EXISTS migrations(version INTEGER PRIMARY KEY)')
            done = {r[0] for r in self.conn.execute('SELECT version FROM migrations')}
            if done and max(done) > len(MIGRATIONS): raise ValueError('Project requires a newer Lannotex version')
            for version, statements in enumerate(MIGRATIONS, 1):
                if version not in done:
                    for sql in statements: self.conn.execute(sql)
                    self.conn.execute('INSERT INTO migrations VALUES(?)', (version,))

    def close(self): self.conn.close()
    def labels(self): return self.conn.execute('SELECT name,color FROM labels ORDER BY name').fetchall()

    def add_label(self, name, color='#37b8a5'):
        name = clean_label(name)
        try:
            with self.conn: self.conn.execute('INSERT INTO labels VALUES(?,?)', (name, color))
        except sqlite3.IntegrityError: raise ValueError(f'A label named "{name}" already exists') from None

    def rename_label(self, old, new):
        new = clean_label(new)
        if new == old: return
        if self.conn.execute('SELECT 1 FROM labels WHERE name=?', (new,)).fetchone():
            raise ValueError(f'A label named "{new}" already exists')
        with self.conn:
            self.conn.execute('UPDATE labels SET name=? WHERE name=?', (new, old))
            affected={r[0] for r in self.conn.execute('SELECT image_id FROM annotations WHERE label=?', (old,))}
            self.conn.execute("UPDATE annotations SET label=?, data=json_set(data,'$.label',?) WHERE label=?",
                              (new, new, old))
            for row in self.conn.execute('SELECT image_id,data,history FROM drafts').fetchall():
                data = json.loads(row['data'])
                for a in data:
                    if a['label'] == old: a['label'] = new
                # Undo must not bring the old name back: it would no longer be a known label.
                history = _relabel_history(row['history'], old, new) if row['history'] else None
                self.conn.execute('UPDATE drafts SET data=?, history=? WHERE image_id=?',
                                  (json.dumps(data), history, row['image_id']))
            for ident in affected:
                # The rename is this project's own change, so a recovery draft based on the
                # revision it replaces stays current instead of looking like a team conflict.
                self.conn.execute('UPDATE drafts SET base_revision=base_revision+1 WHERE image_id=? AND '
                                  'base_revision=(SELECT revision FROM revisions WHERE image_id=?)', (ident, ident))
                self.conn.execute('UPDATE revisions SET revision=revision+1 WHERE image_id=?',(ident,))
                self.conn.execute('INSERT INTO team_changes(image_id) VALUES(?)',(ident,))

    def remove_label(self, name):
        in_use = self.conn.execute('SELECT 1 FROM annotations WHERE label=? LIMIT 1', (name,)).fetchone()
        if not in_use:
            for row in self.conn.execute('SELECT data FROM drafts'):
                if any(a['label'] == name for a in json.loads(row[0])):
                    in_use = True
                    break
        if in_use:
            raise ValueError('This label is in use. Rename it, or relabel its annotations first.')
        with self.conn:
            # A draft's undo history may still mention the label; undoing into it could not be saved.
            for row in self.conn.execute('SELECT image_id,history FROM drafts WHERE history IS NOT NULL').fetchall():
                if json.dumps(name) in row['history'] or json.dumps(name, ensure_ascii=False) in row['history']:
                    self.conn.execute('UPDATE drafts SET history=NULL WHERE image_id=?', (row['image_id'],))
            self.conn.execute('DELETE FROM labels WHERE name=?', (name,))

    def reference(self, path):
        path = Path(path).resolve()
        try: return os.path.relpath(path, self.root)
        except ValueError: return str(path)

    def resolve(self, reference): return (self.root / reference).resolve()

    def add_image(self, path, width=0, height=0):
        path = self.reference(path)
        with self.conn: self.conn.execute('INSERT OR IGNORE INTO images(path,width,height) VALUES(?,?,?)', (path, width, height))
        return self.conn.execute('SELECT id FROM images WHERE path=?', (path,)).fetchone()[0]

    def add_batch(self, records):
        with self.conn:
            inserted = self.conn.executemany('INSERT OR IGNORE INTO images(path,width,height) VALUES(?,?,?)', records).rowcount
            # A file replaced in place keeps its row; a stale size would misplace every pixel export.
            self.conn.executemany('UPDATE images SET width=?2,height=?3 WHERE path=?1 AND (width!=?2 OR height!=?3)', records)
            return inserted

    def images(self): return self.conn.execute('SELECT * FROM images ORDER BY path').fetchall()
    def image(self, ident): return self.conn.execute('SELECT * FROM images WHERE id=?', (ident,)).fetchone()

    def query(self, search='', status='all', offset=0, limit=128, count=False):
        where, args = [], []
        if search:
            where.append("path LIKE ? ESCAPE '\\'")
            args.append('%'+search.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
        if status != 'all': where.append('status=?'); args.append(status)
        sql = 'SELECT '+('COUNT(*)' if count else '*')+' FROM images'
        if where: sql += ' WHERE '+' AND '.join(where)
        if not count: sql += ' ORDER BY path LIMIT ? OFFSET ?'; args.extend([limit, offset])
        result = self.conn.execute(sql, args)
        return result.fetchone()[0] if count else result.fetchall()

    @staticmethod
    def _revive(data):
        """json.loads already built fresh lists, so skip Annotation.from_dict's defensive copy."""
        return Annotation(data['label'], data['kind'], data.get('geometry') or [], data['id'])

    def load_annotations(self, image_id):
        rows = self.conn.execute('SELECT data FROM annotations WHERE image_id=? ORDER BY rowid', (image_id,))
        return [self._revive(json.loads(r[0])) for r in rows]

    def load_state(self, image_id):
        draft = self.conn.execute('SELECT * FROM drafts WHERE image_id=?', (image_id,)).fetchone()
        if draft: return [self._revive(a) for a in json.loads(draft['data'])], bool(draft['negative']), True
        return self.load_annotations(image_id), self.image(image_id)['status'] == 'empty', False

    def load_document(self, image_id):
        with self.conn:
            self.conn.execute('BEGIN')
            if self.image(image_id) is None: raise ValueError('Image does not exist')
            annotations,negative,recovered=self.load_state(image_id)
            revision=self.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(image_id,)).fetchone()[0]
            draft=self.conn.execute('SELECT base_revision FROM drafts WHERE image_id=?',(image_id,)).fetchone()
            if draft and draft[0] is not None: revision=draft[0]
            return annotations,negative,recovered,revision

    def save_draft(self, image_id, annotations, negative=False, base_revision=None, history=None):
        # Drafts are written while the user edits; WAL still recovers them after a crash at
        # NORMAL, while FULL fsyncs the whole database on every single edit.
        self.conn.execute('PRAGMA synchronous=NORMAL')
        # A revision the caller names is the one the document is now based on (after choosing
        # "keep mine" in a conflict, say), so it replaces the stored one. An implied revision
        # must never refresh an existing draft: that would hide a real conflict.
        explicit = base_revision
        try:
            with self.conn:
                if base_revision is None:
                    current=self.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(image_id,)).fetchone()
                    if current is None: raise ValueError('Image does not exist')
                    base_revision=current[0]
                self.conn.execute('INSERT INTO drafts(image_id,data,negative,base_revision,history) VALUES(?,?,?,?,?) '
                                  'ON CONFLICT(image_id) DO UPDATE SET data=excluded.data,negative=excluded.negative,'
                                  'history=excluded.history,base_revision=COALESCE(?,drafts.base_revision)',
                                  (image_id, '[' + ','.join(annotation_json(a) for a in annotations) + ']',
                                   int(negative), base_revision,
                                   history if isinstance(history, str) or history is None
                                   else json.dumps(history, separators=(',', ':')), explicit))
        finally:
            self.conn.execute('PRAGMA synchronous=FULL')

    def load_history(self, image_id):
        row = self.conn.execute('SELECT history FROM drafts WHERE image_id=?', (image_id,)).fetchone()
        try: return json.loads(row[0]) if row and row[0] else None
        except ValueError: return None  # a damaged history must not block opening the image

    def save_annotations(self, image_id, annotations, negative=False, actor='Local owner', expected_revision=None, clear_draft=True):
        errors = validate_all(annotations, {r['name'] for r in self.labels()}, negative)
        if errors: raise ValueError('; '.join(errors))
        # Serialize once: the audit row reuses the per-annotation JSON instead of rebuilding it.
        payload = [(a.id, image_id, annotation_json(a), a.label, a.kind) for a in annotations]
        audit = '[' + ','.join(row[2] for row in payload) + ']'
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            current=self.conn.execute('SELECT revision FROM revisions WHERE image_id=?',(image_id,)).fetchone()
            if current is None: raise ValueError('Image does not exist')
            if expected_revision is not None and current[0]!=expected_revision: raise ConflictError('Another reviewer saved this image. Reload or resolve the conflict before saving.')
            self.conn.execute('DELETE FROM annotations WHERE image_id=?', (image_id,))
            try: self.conn.executemany('INSERT INTO annotations(id,image_id,data,label,kind) VALUES(?,?,?,?,?)', payload)
            except sqlite3.IntegrityError:
                # Annotation IDs are unique across the project, not just within one image.
                raise ValueError('An annotation ID is already used on another image') from None
            self.conn.execute('UPDATE images SET status=? WHERE id=?', ('empty' if negative else 'done' if annotations else 'new', image_id))
            if clear_draft: self.conn.execute('DELETE FROM drafts WHERE image_id=?', (image_id,))
            self.conn.execute('UPDATE revisions SET revision=revision+1 WHERE image_id=?',(image_id,))
            self.conn.execute('INSERT INTO team_changes(image_id) VALUES(?)',(image_id,))
            self.conn.execute('INSERT INTO team_audit(image_id,member,revision,data,negative) VALUES(?,?,?,?,?)',
                              (image_id,actor,current[0]+1,audit,int(negative)))
            if self.setting('team_remote'):
                self.conn.execute('UPDATE team_links SET dirty=1 WHERE image_id=?',(image_id,))
            return current[0]+1

    def team_epoch(self):
        """Identifies one unbroken history of this database. Restoring a backup starts a new
        one, because revisions and the change sequence go backwards and get reused."""
        epoch = self.setting('team_epoch')
        if not epoch:
            epoch = os.urandom(8).hex(); self.set_setting('team_epoch', epoch)
        return epoch

    def setting(self, key, default=None):
        row = self.conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.conn: self.conn.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, json.dumps(value)))

    def relink(self, image_id, path, width, height):
        old = self.image(image_id)
        if old is None: raise ValueError('Image does not exist')
        if (old['width'], old['height']) != (width, height): raise ValueError('Replacement dimensions differ; annotations would be misaligned')
        try:
            with self.conn: self.conn.execute('UPDATE images SET path=? WHERE id=?', (self.reference(path), image_id))
        except sqlite3.IntegrityError: raise ValueError('That file is already another image in this project') from None

    def backup(self, target):
        target = Path(target).resolve()
        if target == self.db_path: raise ValueError('Choose a different backup path')
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=target.parent, suffix='.sqlite3'); os.close(fd)
        try:
            out = sqlite3.connect(temp)
            try:
                self.conn.backup(out)
                out.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('backup_source_root',json.dumps(str(self.root))))
                out.commit()
                # A backup is one self-contained file: no -wal beside it to go stale or go missing.
                out.execute('PRAGMA journal_mode=DELETE')
            finally: out.close()
            # A -wal left by an earlier backup at this path would be replayed over the new one.
            for suffix in ('-wal', '-shm'):
                stale = Path(str(target) + suffix)
                if stale.exists(): stale.unlink()
            os.replace(temp, target)
        finally:
            if os.path.exists(temp): os.unlink(temp)

    @classmethod
    def restore(cls, source, folder):
        destination = Path(folder) / 'project.sqlite3'
        if destination.exists(): raise ValueError('Restore requires a folder without an existing project')
        source = Path(source).resolve()
        if not source.is_file(): raise ValueError('Backup file not found')
        check = sqlite3.connect(source.as_uri()+'?mode=ro', uri=True)
        try:
            try: ok = check.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            except sqlite3.OperationalError:
                # Backups from 0.4 and earlier are in WAL mode, which needs to write beside the
                # file even to read it. On read-only media, read the file as it stands instead.
                if Path(str(source)+'-wal').exists(): raise
                check.close()
                check = sqlite3.connect(source.as_uri()+'?mode=ro&immutable=1', uri=True)
                ok = check.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            if not ok: raise ValueError('Backup is damaged')
            versions = [r[0] for r in check.execute('SELECT version FROM migrations')]
            if versions and max(versions) > len(MIGRATIONS): raise ValueError('Backup requires a newer Lannotex version')
            Path(folder).mkdir(parents=True, exist_ok=True)
            out = sqlite3.connect(destination)
            try: check.backup(out)
            finally: out.close()
        except sqlite3.DatabaseError as error:
            raise ValueError(f'Backup could not be read: {error}') from None
        finally: check.close()
        restored = None
        try:
            restored=cls(folder,create=False)
            restored.set_setting('team_epoch', os.urandom(8).hex())
            old_root=restored.setting('backup_source_root')
            if old_root:
                with restored.conn:
                    for row in restored.images():
                        old_path=Path(old_root)/row['path']
                        restored.conn.execute('UPDATE images SET path=? WHERE id=?',(restored.reference(old_path),row['id']))
            return restored
        except Exception:
            # Leave the folder as it was, so the restore can be tried again.
            if restored is not None: restored.close()
            for suffix in ('', '-wal', '-shm'):
                leftover = Path(str(destination) + suffix)
                if leftover.exists(): leftover.unlink()
            raise


class ConflictError(ValueError):
    """A stale edit must never replace a newer shared revision."""
