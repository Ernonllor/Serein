from contextlib import contextmanager
import json
import sqlite3
import time
from uuid import uuid4

from fastapi import HTTPException


RETENTION_SECONDS = 30 * 86400
SESSION_SECONDS = 12 * 3600
BUSY = ('pending', 'streaming')


def reject(status, code):
    raise HTTPException(status, {'code': code})


def now():
    return time.time_ns() // 1_000_000


class ChatStore:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection(write=True) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS windows (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, createdAt INTEGER NOT NULL,
                    updatedAt INTEGER NOT NULL, deletedAt INTEGER
                );
                CREATE TABLE IF NOT EXISTS turns (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    windowId TEXT NOT NULL REFERENCES windows(id) ON DELETE CASCADE,
                    clientRequestId TEXT NOT NULL, user TEXT NOT NULL,
                    userParts TEXT, assistant TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL, memory INTEGER NOT NULL,
                    createdAt INTEGER NOT NULL, errorCode TEXT,
                    status TEXT NOT NULL CHECK(status IN ('pending','streaming','done','interrupted','failed')),
                    UNIQUE(windowId, clientRequestId)
                );
                CREATE INDEX IF NOT EXISTS turns_window_seq ON turns(windowId, seq);
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_turn ON turns(windowId)
                    WHERE status IN ('pending', 'streaming');
                CREATE TABLE IF NOT EXISTS sessions (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL);
            """)
            db.execute("UPDATE turns SET status='interrupted', errorCode='server_restarted' "
                       "WHERE status IN ('pending','streaming')")

    @contextmanager
    def connection(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                if write:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    def create_session(self, digest):
        stamp = now()
        with self.connection(write=True) as db:
            db.execute('DELETE FROM sessions WHERE expires<=?', (stamp,))
            db.execute('INSERT INTO sessions VALUES (?,?)', (digest, stamp + SESSION_SECONDS * 1000))

    def authorized(self, digest):
        with self.connection() as db:
            return db.execute('SELECT 1 FROM sessions WHERE digest=? AND expires>?', (digest, now())).fetchone() is not None

    @staticmethod
    def purge(db):
        db.execute('DELETE FROM windows WHERE deletedAt<=?', (now() - RETENTION_SECONDS * 1000,))

    @staticmethod
    def window(db, window_id, *, include_deleted=False):
        row = db.execute('SELECT * FROM windows WHERE id=?', (window_id,)).fetchone()
        if row is None or (row['deletedAt'] is not None and not include_deleted):
            reject(404, 'window_not_found')
        return dict(row)

    def windows(self, deleted, cursor, limit):
        boundary = ((2**63 - 1), '') if cursor is None else cursor
        with self.connection(write=True) as db:
            self.purge(db)
            rows = db.execute(
                'SELECT * FROM windows WHERE (deletedAt IS NOT NULL)=? AND (updatedAt,id)<(?,?) '
                'ORDER BY updatedAt DESC,id DESC LIMIT ?', (deleted, *boundary, limit + 1)).fetchall()
        items = [dict(row) for row in rows[:limit]]
        cursor = f"{items[-1]['updatedAt']}:{items[-1]['id']}" if len(rows) > limit else None
        return {'items': items, 'nextCursor': cursor}

    def create_window(self, title):
        window_id, stamp = uuid4().hex, now()
        with self.connection(write=True) as db:
            self.purge(db)
            db.execute('INSERT INTO windows VALUES (?,?,?,?,NULL)', (window_id, title, stamp, stamp))
            return self.window(db, window_id)

    def change_window(self, window_id, action, title=None):
        with self.connection(write=True) as db:
            row = self.window(db, window_id, include_deleted=action != 'rename')
            stamp = now()
            if action == 'rename':
                db.execute('UPDATE windows SET title=?,updatedAt=? WHERE id=?', (title, stamp, window_id))
            elif action == 'delete' and row['deletedAt'] is None:
                if self.busy(db, window_id):
                    reject(409, 'turn_in_progress')
                db.execute('UPDATE windows SET deletedAt=?,updatedAt=? WHERE id=?', (stamp, stamp, window_id))
            elif action == 'restore' and row['deletedAt'] is not None:
                if row['deletedAt'] <= stamp - RETENTION_SECONDS * 1000:
                    reject(410, 'restore_period_expired')
                db.execute('UPDATE windows SET deletedAt=NULL,updatedAt=? WHERE id=?', (stamp, window_id))
            return self.window(db, window_id, include_deleted=True)

    @staticmethod
    def busy(db, window_id):
        return db.execute("SELECT 1 FROM turns WHERE windowId=? AND status IN ('pending','streaming')",
                          (window_id,)).fetchone()

    @staticmethod
    def turn_json(row):
        return {**dict(row), 'userParts': json.loads(row['userParts']) if row['userParts'] else None,
                'memory': bool(row['memory'])}

    def history(self, window_id, before, limit):
        with self.connection() as db:
            self.window(db, window_id)
            rows = db.execute('SELECT * FROM turns WHERE windowId=? AND seq<? ORDER BY seq DESC LIMIT ?',
                              (window_id, before, limit + 1)).fetchall()
        items = [self.turn_json(row) for row in reversed(rows[:limit])]
        return {'items': items, 'nextBefore': items[0]['seq'] if len(rows) > limit else None}

    def begin_turn(self, window_id, payload, model):
        with self.connection(write=True) as db:
            self.window(db, window_id)
            parts = json.dumps(payload.userParts, ensure_ascii=False) if payload.userParts else None
            existing = db.execute('SELECT * FROM turns WHERE windowId=? AND clientRequestId=?',
                                  (window_id, payload.clientRequestId)).fetchone()
            if existing:
                if (existing['user'], existing['userParts'], existing['model'], existing['memory']) != (
                        payload.text, parts, model, payload.memory):
                    reject(409, 'request_id_conflict')
                return self.turn_json(existing), None
            if self.busy(db, window_id):
                reject(409, 'turn_in_progress')
            history = db.execute(
                "SELECT user,assistant FROM turns WHERE windowId=? AND status IN ('done','interrupted') "
                "AND assistant<>'' ORDER BY seq DESC LIMIT 10", (window_id,)).fetchall()
            stamp, turn_id = now(), uuid4().hex
            db.execute("INSERT INTO turns(id,windowId,clientRequestId,user,userParts,model,memory,createdAt,status) "
                       "VALUES (?,?,?,?,?,?,?,?,'pending')",
                       (turn_id, window_id, payload.clientRequestId, payload.text, parts, model, payload.memory, stamp))
            db.execute('UPDATE windows SET updatedAt=? WHERE id=?', (stamp, window_id))
            row = db.execute('SELECT * FROM turns WHERE id=?', (turn_id,)).fetchone()
            return self.turn_json(row), list(reversed(history))

    def progress(self, turn_id, status, assistant='', error=None):
        with self.connection(write=True) as db:
            db.execute("UPDATE turns SET status=?,assistant=?,errorCode=? WHERE id=? AND status IN ('pending','streaming')",
                       (status, assistant, error, turn_id))
