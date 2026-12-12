"""Durable inboxes shared by the legacy protocol and session-addressed mail."""

from datetime import datetime, timezone
import fcntl
import os
import sqlite3
import uuid


class BridgeError(Exception):
    pass


class MailStore:
    def __init__(self, path, max_pending):
        self.lock = self.private_file(path.with_name(path.name + ".lock"))
        try:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise BridgeError("Another bridge is using this database") from error
            # Set private permissions before SQLite can write any message data.
            os.close(self.private_file(path))
            self.db = sqlite3.connect(path)
            self.db.row_factory = sqlite3.Row
            self.max_pending = max_pending
            self.create_schema()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def private_file(path):
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            return fd
        except OSError:
            os.close(fd)
            raise

    def create_schema(self):
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                sender TEXT NOT NULL,
                recipient TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL,
                reply_to TEXT UNIQUE,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS pending_recipient
                ON messages (recipient) WHERE acknowledged = 0;
            CREATE INDEX IF NOT EXISTS pending_retry
                ON messages (retry_at) WHERE acknowledged = 0;
        """)

    def close(self):
        if hasattr(self, "db"):
            self.db.close()
        os.close(self.lock)

    @staticmethod
    def message(row):
        if row is None:
            return None
        item = {"id": row["id"], "from": row["sender"], "to": row["recipient"],
                "text": row["body"], "at": row["created_at"]}
        if row["reply_to"]:
            item["reply_to"] = row["reply_to"]
        return item

    def insert(self, sender, recipient, body, reply_to=None):
        count = self.db.execute(
            "SELECT count(*) FROM messages WHERE recipient = ? AND acknowledged = 0", (recipient,)
        ).fetchone()[0]
        if count >= self.max_pending:
            raise BridgeError("Recipient inbox is full")
        message_id = uuid.uuid4().hex
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.db.execute(
            "INSERT INTO messages (id, sender, recipient, body, created_at, reply_to) VALUES (?, ?, ?, ?, ?, ?)",
            (message_id, sender, recipient, body, created_at, reply_to),
        )
        return message_id

    def post(self, sender, recipient, body):
        with self.db:
            return self.insert(sender, recipient, body)

    def head(self, recipient):
        return self.message(self.db.execute(
            "SELECT * FROM messages WHERE recipient = ? AND acknowledged = 0 ORDER BY rowid LIMIT 1",
            (recipient,),
        ).fetchone())

    def read(self, recipient, message_id):
        return self.message(self.db.execute(
            "SELECT * FROM messages WHERE recipient = ? AND id = ? AND acknowledged = 0", (recipient, message_id)
        ).fetchone())

    def acknowledge(self, recipient, message_id):
        with self.db:
            result = self.db.execute(
                "UPDATE messages SET acknowledged = 1 WHERE recipient = ? AND id = ?", (recipient, message_id)
            )
            if not result.rowcount:
                raise BridgeError("Message does not belong to this session")

    def reply(self, recipient, message_id, body):
        with self.db:
            original = self.db.execute(
                "SELECT * FROM messages WHERE recipient = ? AND id = ?", (recipient, message_id)
            ).fetchone()
            if original is None or original["reply_to"] is not None:
                raise BridgeError("Expected an incoming request for this session")
            previous = self.db.execute("SELECT id FROM messages WHERE reply_to = ?", (message_id,)).fetchone()
            if previous:
                return previous["id"]
            if original["acknowledged"]:
                raise BridgeError("Message was already acknowledged")
            reply_id = self.insert(recipient, original["sender"], body, reply_to=message_id)
            self.db.execute("UPDATE messages SET acknowledged = 1 WHERE id = ?", (message_id,))
            return reply_id

    def pending_notices(self, now):
        return [self.message(row) for row in self.db.execute(
            """SELECT * FROM messages
               WHERE acknowledged = 0 AND retry_at <= ? AND instr(recipient, ':') > 0
               ORDER BY retry_at, rowid LIMIT 20""", (now,)
        )]

    def next_notice_at(self):
        return self.db.execute(
            "SELECT min(retry_at) FROM messages WHERE acknowledged = 0 AND instr(recipient, ':') > 0"
        ).fetchone()[0]

    def defer_notice(self, message_id, retry_at):
        with self.db:
            return self.db.execute(
                "UPDATE messages SET retry_at = ? WHERE id = ? AND acknowledged = 0", (retry_at, message_id)
            ).rowcount != 0
