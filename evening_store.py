"""Durable drafts, approved destinations, and delivery receipts."""

import json
import secrets
import sqlite3
from pathlib import Path


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS drafts (
                night TEXT PRIMARY KEY, post_id INTEGER NOT NULL, fingerprint TEXT NOT NULL,
                facts TEXT NOT NULL, stamp TEXT NOT NULL, body TEXT NOT NULL,
                style INTEGER NOT NULL, version INTEGER NOT NULL, state TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS destinations (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL,
                available INTEGER NOT NULL, approved INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                night TEXT NOT NULL, destination INTEGER NOT NULL, state TEXT NOT NULL,
                message_id INTEGER, PRIMARY KEY (night, destination)
            );
            CREATE TABLE IF NOT EXISTS confirmations (
                nonce TEXT PRIMARY KEY, night TEXT NOT NULL, version INTEGER NOT NULL,
                destinations TEXT NOT NULL, expires INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS actions (key TEXT PRIMARY KEY);
        """)

    def draft(self, night):
        return self.db.execute("SELECT * FROM drafts WHERE night = ?", (night,)).fetchone()

    def frozen(self, night):
        return self.db.execute(
            "SELECT 1 FROM deliveries WHERE night = ? AND state IN ('sending','sent','unknown')",
            (night,),
        ).fetchone() is not None

    def put_draft(self, night, post_id, fingerprint, stamp, body, *, state="ready"):
        with self.db:
            # Retain the legacy columns so existing draft and delivery databases need no migration.
            self.db.execute("""
                INSERT INTO drafts VALUES (?, ?, ?, '{}', ?, ?, 0, 1, ?)
                ON CONFLICT(night) DO UPDATE SET post_id=excluded.post_id,
                fingerprint=excluded.fingerprint, facts=excluded.facts, stamp=excluded.stamp,
                body=excluded.body, style=excluded.style, version=drafts.version+1, state=excluded.state
            """, (night, post_id, fingerprint, stamp, body, state))
        return self.draft(night)

    def prior_followups(self, night, post_id):
        rows = self.db.execute(
            "SELECT body FROM drafts WHERE night LIKE ? AND post_id < ? AND state='ready' ORDER BY post_id",
            (night + "~%", post_id),
        )
        return [row["body"] for row in rows]

    def edit(self, night, body, state="ready"):
        with self.db:
            self.db.execute(
                "UPDATE drafts SET body=?, state=?, version=version+1 WHERE night=?",
                (body, state, night),
            )
        return self.draft(night)

    def usable_draft(self, night_version):
        night, version = night_version.split(":", 1)
        draft = self.draft(night)
        if draft and str(draft["version"]) == version and draft["state"] == "ready":
            return draft
        return None

    def membership(self, chat_id, title, kind, available):
        with self.db:
            self.db.execute("""
                INSERT INTO destinations (id,title,kind,available) VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET title=excluded.title, kind=excluded.kind,
                available=excluded.available, approved=CASE WHEN excluded.available THEN destinations.approved ELSE 0 END
            """, (chat_id, title, kind, available))

    def destinations(self, approved_only=False):
        sql = "SELECT * FROM destinations WHERE available=1"
        if approved_only:
            sql += " AND approved=1"
        return self.db.execute(sql + " ORDER BY title,id").fetchall()

    def approve(self, chat_id, test_mode):
        with self.db:
            target = self.db.execute("SELECT * FROM destinations WHERE id=? AND available=1", (chat_id,)).fetchone()
            if not target or (test_mode and target["kind"] == "channel"):
                return False
            if test_mode and any(item["id"] != chat_id for item in self.destinations(True)):
                return False
            self.db.execute("UPDATE destinations SET approved=1 WHERE id=?", (chat_id,))
        return True

    def revoke(self, chat_id):
        with self.db:
            self.db.execute("UPDATE destinations SET approved=0 WHERE id=?", (chat_id,))

    def can_send(self, night, chat):
        delivery = self.db.execute(
            "SELECT state FROM deliveries WHERE night=? AND destination=?",
            (night, chat),
        ).fetchone()
        return delivery is None or delivery["state"] == "rejected"

    def published_messages(self, night):
        return {row["destination"]: row["message_id"] for row in self.db.execute(
            "SELECT destination,message_id FROM deliveries WHERE night=? AND state='sent'",
            (night,),
        )}

    def confirm(self, draft, destinations, now):
        nonce = secrets.token_urlsafe(9)
        with self.db:
            self.db.execute("DELETE FROM confirmations WHERE expires<=?", (now,))
            self.db.execute(
                "INSERT INTO confirmations VALUES (?, ?, ?, ?, ?)",
                (nonce, draft["night"], draft["version"], json.dumps(destinations), now + 900),
            )
        return nonce

    def consume_confirmation(self, nonce, now):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT * FROM confirmations WHERE nonce=? AND expires>?", (nonce, now)
            ).fetchone()
            if row:
                self.db.execute("DELETE FROM confirmations WHERE nonce=?", (nonce,))
        return row

    def begin_delivery(self, night, version, chat):
        with self.db:
            result = self.db.execute("""
                INSERT INTO deliveries (night, destination, state)
                SELECT draft.night, target.id, 'sending'
                FROM drafts AS draft CROSS JOIN destinations AS target
                WHERE draft.night=? AND draft.version=? AND draft.state='ready'
                    AND target.id=? AND target.available=1 AND target.approved=1
                ON CONFLICT(night,destination) DO UPDATE
                SET state='sending', message_id=NULL WHERE deliveries.state='rejected'
            """, (night, version, chat))
            return result.rowcount == 1

    def finish_delivery(self, night, chat, state, message_id=None):
        with self.db:
            self.db.execute(
                "UPDATE deliveries SET state=?, message_id=? WHERE night=? AND destination=? AND state='sending'",
                (state, message_id, night, chat),
            )

    def once(self, key):
        with self.db:
            return self.db.execute("INSERT OR IGNORE INTO actions VALUES (?)", (key,)).rowcount == 1

    def has_action(self, key):
        return self.db.execute("SELECT 1 FROM actions WHERE key=?", (key,)).fetchone() is not None
