"""Durable inboxes shared by the legacy protocol and session-addressed mail."""

from datetime import datetime, timezone
import fcntl
import os
import sqlite3
import uuid


LANGUAGES = ("ru", "en")
DEFAULT_LANGUAGE = "ru"
MAX_NOTICE_ATTEMPTS = 5
FAILED_NOTICE_RETRY = 30
UNREAD_NOTICE_RETRY = 15 * 60
READ_NOTICE_RETRY = 60 * 60


class BridgeError(Exception):
    pass


def utc_timestamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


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
            CREATE TABLE IF NOT EXISTS session_languages (
                session TEXT PRIMARY KEY,
                language TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS pending_recipient
                ON messages (recipient) WHERE acknowledged = 0;
            CREATE INDEX IF NOT EXISTS pending_retry
                ON messages (retry_at) WHERE acknowledged = 0;
        """)
        columns = {column["name"] for column in self.db.execute("PRAGMA table_info(messages)")}
        with self.db:
            self.db.execute("BEGIN")
            for name, definition in (
                ("notified_at", "TEXT"),
                ("first_notified_at", "TEXT"),
                ("last_attempt_at", "TEXT"),
                ("read_at", "TEXT"),
                ("notice_attempts", "INTEGER NOT NULL DEFAULT 0"),
                ("retry_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE messages ADD COLUMN {name} {definition}")
            if "retry_attempts" not in columns and "notified_at" in columns:
                # Previously notified mail older than a full retry window may already have many queued copies.
                cutoff = datetime.now(timezone.utc).timestamp() - MAX_NOTICE_ATTEMPTS * UNREAD_NOTICE_RETRY
                self.db.execute(
                    """UPDATE messages SET retry_attempts = ? WHERE acknowledged = 0 AND notified_at IS NOT NULL
                       AND instr(recipient, ':') > 0 AND created_at <= ?""", (MAX_NOTICE_ATTEMPTS, utc_timestamp(cutoff))
                )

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

    def read(self, recipient, message_id, now):
        with self.db:
            row = self.db.execute(
                "SELECT * FROM messages WHERE recipient = ? AND id = ? AND acknowledged = 0", (recipient, message_id)
            ).fetchone()
            if row is not None and row["read_at"] is None:
                self.db.execute(
                    "UPDATE messages SET read_at = ?, retry_at = max(retry_at, ?) WHERE id = ?",
                    (utc_timestamp(now), now + READ_NOTICE_RETRY, message_id),
                )
        return self.message(row)

    def status(self, session, message_id):
        row = self.db.execute(
            """SELECT id, sender, recipient, created_at, first_notified_at, notified_at, last_attempt_at,
                      read_at, notice_attempts, retry_attempts, retry_at, acknowledged FROM messages
               WHERE id = ? AND (sender = ? OR recipient = ?)""", (message_id, session, session)
        ).fetchone()
        if row is None:
            raise BridgeError("Message not found for this session")
        state = "queued"
        if row["acknowledged"]:
            state = "acknowledged"
        elif row["retry_attempts"] >= MAX_NOTICE_ATTEMPTS:
            state = "paused"
        elif row["read_at"]:
            state = "read"
        elif row["notified_at"]:
            state = "notified"
        next_retry = row["retry_at"] if state not in ("acknowledged", "paused") else 0
        return {"id": row["id"], "from": row["sender"], "to": row["recipient"], "status": state,
                "at": row["created_at"], "first_notified_at": row["first_notified_at"],
                "notified_at": row["notified_at"], "last_attempt_at": row["last_attempt_at"],
                "read_at": row["read_at"], "notice_attempts": row["notice_attempts"],
                "next_retry_at": utc_timestamp(next_retry) if next_retry else None}

    def retry_notice(self, session, message_id):
        if self.status(session, message_id)["status"] != "paused":
            raise BridgeError("Only paused delivery can be retried manually")
        with self.db:
            self.db.execute("UPDATE messages SET retry_attempts = 0, retry_at = 0 WHERE id = ?", (message_id,))

    def session_language(self, session):
        row = self.db.execute("SELECT language FROM session_languages WHERE session = ?", (session,)).fetchone()
        return row["language"] if row else DEFAULT_LANGUAGE

    def set_session_language(self, session, language):
        if language not in LANGUAGES:
            raise BridgeError("Expected language ru or en")
        with self.db:
            self.db.execute(
                """INSERT INTO session_languages (session, language) VALUES (?, ?)
                   ON CONFLICT(session) DO UPDATE SET language = excluded.language""", (session, language)
            )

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
               WHERE acknowledged = 0 AND retry_at <= ? AND retry_attempts < ? AND instr(recipient, ':') > 0
               ORDER BY retry_at, rowid LIMIT 20""", (now, MAX_NOTICE_ATTEMPTS)
        )]

    def next_notice_at(self):
        return self.db.execute(
            """SELECT min(retry_at) FROM messages
               WHERE acknowledged = 0 AND retry_attempts < ? AND instr(recipient, ':') > 0""",
            (MAX_NOTICE_ATTEMPTS,),
        ).fetchone()[0]

    def reserve_notice(self, message_id, now):
        with self.db:
            # Use exponential backoff if the transport fails or the worker exits mid-attempt.
            return self.db.execute(
                """UPDATE messages SET retry_at = ? + ? * (1 << retry_attempts), last_attempt_at = ?,
                          notice_attempts = notice_attempts + 1, retry_attempts = retry_attempts + 1
                   WHERE id = ? AND acknowledged = 0 AND retry_at <= ? AND retry_attempts < ?""",
                (now, FAILED_NOTICE_RETRY, utc_timestamp(now), message_id, now, MAX_NOTICE_ATTEMPTS),
            ).rowcount != 0

    def record_notice(self, message_id, now):
        notified_at = utc_timestamp(now)
        with self.db:
            self.db.execute(
                """UPDATE messages SET first_notified_at = CASE WHEN notified_at IS NULL THEN ? ELSE first_notified_at END,
                          notified_at = ?, retry_at = CASE WHEN retry_attempts = 0 THEN retry_at
                              ELSE max(retry_at, ? + CASE WHEN read_at IS NULL THEN ? ELSE ? END) END
                   WHERE id = ?""",
                (notified_at, notified_at, now, UNREAD_NOTICE_RETRY, READ_NOTICE_RETRY, message_id),
            )
