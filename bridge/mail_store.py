"""Durable inboxes shared by the legacy protocol and session-addressed mail."""

from datetime import datetime, timezone
import fcntl
import json
from math import inf
import os
import sqlite3
import uuid


LANGUAGES = ("ru", "en")
DEFAULT_LANGUAGE = "ru"
MAX_NOTICE_ATTEMPTS = 5
FAILED_NOTICE_RETRY = 30
UNREAD_NOTICE_RETRY = 15 * 60
READ_NOTICE_RETRY = 60 * 60
MAX_TASK_NOTE = 1024
SHOWN_QUESTIONS = 3
TASK_ACTIONS = {
    "start": ("in_progress", "recipient", ("pending", "blocked")),
    "block": ("blocked", "recipient", ("pending", "in_progress")),
    "complete": ("completed", "recipient", ("in_progress",)),
    "decline": ("declined", "recipient", ("pending", "in_progress", "blocked")),
    "confirm": ("confirmed", "sender", ("completed",)),
    "reopen": ("pending", "sender", ("completed", "confirmed", "declined")),
}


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
            CREATE TABLE IF NOT EXISTS task_events (
                task_id TEXT NOT NULL REFERENCES messages (id),
                revision INTEGER NOT NULL,
                state TEXT NOT NULL,
                actor TEXT NOT NULL,
                note TEXT NOT NULL,
                at TEXT NOT NULL,
                notice_id TEXT UNIQUE REFERENCES messages (id),
                PRIMARY KEY (task_id, revision)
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
                ("kind", "TEXT"),
                ("about", "TEXT"),
                ("busy_until", "REAL NOT NULL DEFAULT 0"),
                ("approval", "TEXT"),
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
            if "kind" not in columns:
                self.db.execute("UPDATE messages SET kind = 'update' WHERE id IN (SELECT notice_id FROM task_events)")

    def close(self):
        if hasattr(self, "db"):
            self.db.close()
        os.close(self.lock)

    def message(self, row):
        if row is None:
            return None
        item = {"id": row["id"], "from": row["sender"], "to": row["recipient"],
                "text": row["body"], "at": row["created_at"]}
        if row["kind"]:
            item["kind"] = row["kind"]
        if row["reply_to"]:
            item["reply_to"] = row["reply_to"]
        if row["approval"]:
            item["approval"] = json.loads(row["approval"])
        event = self.db.execute(
            "SELECT task_id, revision, state FROM task_events WHERE notice_id = ?", (row["id"],)
        ).fetchone()
        if event:
            item["task_update"] = dict(event)
        question = self.row(row["reply_to"]) if row["kind"] == "answer" else row if row["kind"] == "question" else None
        if row["kind"] == "answer":
            item["question"] = {"id": question["id"], "text": question["body"]}
        about = self.row(question["about"]) if question else None
        if about:
            unfinished = not about["acknowledged"] and about["recipient"] == question["sender"]
            item["about"] = {"id": about["id"], "text": about["body"], "open": unfinished}
        asked = self.db.execute(
            """SELECT id, body AS text, (SELECT body FROM messages WHERE reply_to = asked.id) AS answer FROM messages AS asked
               WHERE about = ? AND kind = 'question' AND (acknowledged = 0 OR answer IS NOT NULL)
               ORDER BY rowid DESC LIMIT ?""", (row["id"], SHOWN_QUESTIONS)
        ).fetchall()
        if asked:
            item["questions"] = [dict(entry) for entry in reversed(asked)]
        task = self.task_of(row)
        if task:
            item["task"] = task
        return item

    def row(self, message_id):
        return self.db.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def task_of(self, row):
        event = self.db.execute("SELECT task_id FROM task_events WHERE notice_id = ?", (row["id"],)).fetchone()
        if event:
            return self.task_status(event["task_id"])
        question = self.row(row["reply_to"]) if row["kind"] == "answer" else row
        return self.task_status(question["about"] or row["reply_to"] or row["id"])

    def holds(self, row):
        if row["kind"] or row["reply_to"]:
            return []
        earlier = self.db.execute(
            """SELECT id, body, kind, sender, read_at, busy_until, acknowledged FROM messages AS other
               WHERE (sender = :recipient AND recipient = :sender AND kind = 'question' AND acknowledged = 0)
                  OR (sender = :sender AND recipient = :recipient AND id != :id
                      AND (acknowledged = 0 AND retry_attempts < :limit OR acknowledged = 1 AND 'in_progress' =
                           (SELECT state FROM task_events WHERE task_id = other.id ORDER BY revision DESC LIMIT 1))
                      AND (kind IN ('question', 'answer', 'urgent')
                           OR kind IS NULL AND rowid < (SELECT rowid FROM messages WHERE id = :id)))
               ORDER BY sender = :sender, kind IS NULL, rowid""",
            {"sender": row["sender"], "recipient": row["recipient"], "id": row["id"], "limit": MAX_NOTICE_ATTEMPTS},
        ).fetchall()
        found = []
        for other in earlier:
            if other["sender"] == row["recipient"]:
                found.append(({"id": other["id"], "reason": "open_question", "text": other["body"]}, inf))
            elif other["read_at"] is None and not other["acknowledged"]:
                found.append(({"id": other["id"], "reason": "unread"}, inf))
            else:
                found.append(({"id": other["id"], "reason": "unfinished"}, other["busy_until"]))
        return found

    def waits_for(self, row, now):
        return next((reason for reason, until in self.holds(row) if until > now), None)

    def due_at(self, row):
        return max([row["retry_at"], *(until for _, until in self.holds(row))])

    def require_answers(self, session, message_id):
        question = self.db.execute(
            "SELECT id FROM messages WHERE sender = ? AND about = ? AND kind = 'question' AND acknowledged = 0",
            (session, message_id),
        ).fetchone()
        if question:
            raise BridgeError(f"Your question {question['id']} about this message has no answer yet; wait for the answer, "
                              f"or withdraw the question with ack {question['id']}")

    def insert(self, sender, recipient, body, reply_to=None, kind=None, about=None, approval=None):
        count = self.db.execute(
            "SELECT count(*) FROM messages WHERE recipient = ? AND acknowledged = 0", (recipient,)
        ).fetchone()[0]
        if count >= self.max_pending and kind != "answer":
            raise BridgeError("Recipient inbox is full")
        if approval is not None:
            used = self.db.execute(
                "SELECT id FROM messages WHERE json_extract(approval, '$.prompt') = ?", (approval["prompt"],)
            ).fetchone()
            if used:
                raise BridgeError(f"These words of the user were already passed in message {used['id']}; "
                                  "an approval covers one message, ask the user again")
        message_id = uuid.uuid4().hex
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.db.execute(
            """INSERT INTO messages (id, sender, recipient, body, created_at, reply_to, kind, about, approval)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (message_id, sender, recipient, body, created_at, reply_to, kind, about,
             None if approval is None else json.dumps(approval, ensure_ascii=False)),
        )
        return message_id

    def ask(self, sender, body, *, about=None, recipient=None):
        with self.db:
            if about is not None:
                original = self.row(about)
                if original is None or original["recipient"] != sender:
                    raise BridgeError("Expected an incoming message for this session")
                if original["read_at"] is None and not original["acknowledged"]:
                    raise BridgeError("Read this message before asking about it")
                recipient = original["sender"]
                if original["kind"] == "answer":
                    question = self.row(original["reply_to"])
                    about = question["about"] or question["id"]
                elif original["kind"] == "update":
                    about = self.task_of(original)["task_id"]
                if original["reply_to"] or original["kind"] == "update":
                    self.db.execute("UPDATE messages SET acknowledged = 1 WHERE id = ?", (original["id"],))
            previous = self.db.execute(
                """SELECT id FROM messages WHERE sender = ? AND recipient = ? AND kind = 'question'
                   AND acknowledged = 0 AND about IS ? AND body = ?""", (sender, recipient, about, body)
            ).fetchone()
            return previous["id"] if previous else self.insert(sender, recipient, body, kind="question", about=about)

    def post(self, sender, recipient, body, *, task=False, urgent=False, approval=None):
        with self.db:
            message_id = self.insert(sender, recipient, body, kind="urgent" if urgent else None, approval=approval)
            if task:
                self.db.execute(
                    """INSERT INTO task_events (task_id, revision, state, actor, note, at)
                       SELECT id, 1, 'pending', sender, '', created_at FROM messages WHERE id = ?""",
                    (message_id,),
                )
            return message_id

    def task_status(self, task_id):
        row = self.db.execute(
            """SELECT task_id, revision, state, actor, note, at, notice_id FROM task_events
               WHERE task_id = ? ORDER BY revision DESC LIMIT 1""", (task_id,)
        ).fetchone()
        return dict(row) if row else None

    def tasks(self, session):
        return [dict(row) for row in self.db.execute(
            """SELECT e.task_id, e.revision, e.state, e.actor, e.note, e.at, e.notice_id,
                      m.sender, m.recipient, substr(m.body, 1, 160) AS title
               FROM task_events e JOIN messages m ON m.id = e.task_id
               WHERE (m.sender = ? OR m.recipient = ?)
                 AND e.revision = (SELECT max(revision) FROM task_events WHERE task_id = e.task_id)
               ORDER BY e.state IN ('confirmed', 'declined'), e.rowid DESC LIMIT 50""", (session, session)
        )]

    def update_task(self, actor, task_id, action, note, expected_revision):
        if not isinstance(action, str) or action not in TASK_ACTIONS:
            raise BridgeError("Unknown task action")
        if not note.strip() or len(note.encode("utf-8")) > MAX_TASK_NOTE:
            raise BridgeError("Task note must contain 1–1024 bytes")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
            raise BridgeError("Expected a positive task revision")
        state, role, allowed_from = TASK_ACTIONS[action]
        with self.db:
            message = self.db.execute(
                "SELECT sender, recipient FROM messages WHERE id = ? AND (sender = ? OR recipient = ?)",
                (task_id, actor, actor),
            ).fetchone()
            task = self.task_status(task_id) if message else None
            if not task:
                raise BridgeError("Task not found for this session; use the original task ID")
            if actor != message[role]:
                raise BridgeError(f"Only the task {role} can {action}")
            if task["state"] == state and task["actor"] == actor and task["note"] == note and (
                expected_revision is None or expected_revision in (task["revision"] - 1, task["revision"])
            ):
                return task
            if expected_revision is not None and expected_revision != task["revision"]:
                raise BridgeError(f"Task revision is {task['revision']}; check status before retrying")
            if task["state"] not in allowed_from:
                raise BridgeError(f"Cannot {action} a task in state {task['state']}")
            if action in ("complete", "decline"):
                self.require_answers(actor, task_id)
                self.db.execute("UPDATE messages SET acknowledged = 1 WHERE id = ?", (task_id,))
            if action == "start":
                busy_until = datetime.now(timezone.utc).timestamp() + READ_NOTICE_RETRY
                self.db.execute("UPDATE messages SET busy_until = ? WHERE id = ?", (busy_until, task_id))
            peer = message["recipient" if role == "sender" else "sender"]
            notice_id = self.insert(actor, peer, note, kind="update")
            self.db.execute(
                """INSERT INTO task_events (task_id, revision, state, actor, note, at, notice_id)
                   SELECT ?, ?, ?, sender, body, created_at, id FROM messages WHERE id = ?""",
                (task_id, task["revision"] + 1, state, notice_id),
            )
        return self.task_status(task_id)

    def head(self, recipient):
        return self.message(self.db.execute(
            "SELECT * FROM messages WHERE recipient = ? AND acknowledged = 0 ORDER BY rowid LIMIT 1",
            (recipient,),
        ).fetchone())

    def read(self, recipient, message_id, now):
        with self.db:
            row = self.db.execute(
                "SELECT * FROM messages WHERE recipient = ? AND id = ?", (recipient, message_id)
            ).fetchone()
            if row is None:
                return {"id": message_id, "status": "not_found", "message": None}
            if row["acknowledged"]:
                reply = self.db.execute("SELECT id FROM messages WHERE reply_to = ?", (message_id,)).fetchone()
                receipt = {"id": message_id, "status": "acknowledged", "message": None}
                if reply is not None:
                    receipt["reply_id"] = reply["id"]
                return receipt
            if row["read_at"] is None:
                waits_for = self.waits_for(row, now)
                if waits_for:
                    self.db.execute("UPDATE messages SET retry_at = 0, retry_attempts = 0 WHERE id = ?", (message_id,))
                    return {"id": message_id, "status": "held", "message": None, "waits_for": waits_for}
                self.take(row, now)
        return {"id": message_id, "status": "available", "message": self.message(row)}

    def take(self, row, now):
        until = now + READ_NOTICE_RETRY
        self.db.execute(
            "UPDATE messages SET read_at = ?, retry_at = max(retry_at, ?), busy_until = ? WHERE id = ?",
            (utc_timestamp(now), until, until, row["id"]),
        )
        if row["kind"] == "answer":
            self.db.execute(
                """UPDATE messages SET retry_at = max(retry_at, ?), busy_until = ? WHERE recipient = ?
                   AND id = (SELECT about FROM messages WHERE id = ?)""",
                (until, until, row["recipient"], row["reply_to"]),
            )

    def followed(self):
        grouped = {}
        for row in self.db.execute(
            """SELECT id, recipient, notified_at FROM messages WHERE acknowledged = 0 AND instr(recipient, ':') > 0
               AND (notified_at IS NOT NULL OR retry_attempts < ?)""", (MAX_NOTICE_ATTEMPTS,)
        ):
            ids = grouped.setdefault(row["recipient"], set())
            if row["notified_at"] is not None:
                ids.add(row["id"])
        return grouped

    def awaiting_pickup(self, recipient, since):
        return self.db.execute(
            """SELECT 1 FROM messages WHERE recipient = ? AND acknowledged = 0 AND read_at IS NULL
               AND notified_at IS NOT NULL AND last_attempt_at >= ? LIMIT 1""",
            (recipient, utc_timestamp(since)),
        ).fetchone() is not None

    def taken(self, recipient, message_id, now):
        with self.db:
            row = self.row(message_id)
            if row is None or row["recipient"] != recipient or row["acknowledged"] or row["read_at"]:
                return False
            self.take(row, now)
            return True

    def keep_busy(self, message_id, until):
        with self.db:
            self.db.execute(
                """UPDATE messages SET retry_at = max(retry_at, ?), busy_until = max(busy_until, ?)
                   WHERE id = ? AND acknowledged = 0""", (until, until, message_id))

    def close_turn(self, recipient, message_id, report):
        with self.db:
            row = self.row(message_id)
            if row is None or row["recipient"] != recipient or row["acknowledged"]:
                return None
            if self.db.execute(
                """SELECT 1 FROM messages AS question WHERE sender = ? AND about = ? AND kind = 'question'
                   AND (acknowledged = 0 OR EXISTS (SELECT 1 FROM messages AS answer
                                                    WHERE answer.reply_to = question.id AND answer.acknowledged = 0))""",
                (recipient, message_id),
            ).fetchone():
                return None
            self.db.execute("UPDATE messages SET acknowledged = 1 WHERE id = ?", (message_id,))
            if report is None or row["reply_to"] or row["kind"] in ("answer", "update", "report"):
                return None
            question = row["kind"] == "question"
            if not question and self.db.execute(
                """SELECT 1 FROM messages WHERE sender = ? AND recipient = ? AND (kind IS NULL OR kind = 'urgent')
                   AND rowid > (SELECT rowid FROM messages WHERE id = ?) LIMIT 1""",
                (recipient, row["sender"], message_id),
            ).fetchone():
                return None
            try:
                return self.insert(recipient, row["sender"], report, reply_to=message_id,
                                   kind="answer" if question else "report")
            except BridgeError:
                return None

    def status(self, session, message_id):
        row = self.db.execute(
            "SELECT * FROM messages WHERE id = ? AND (sender = ? OR recipient = ?)", (message_id, session, session)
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
        waits_for = None if row["acknowledged"] else self.waits_for(row, datetime.now(timezone.utc).timestamp())
        return {"id": row["id"], "from": row["sender"], "to": row["recipient"], "status": state,
                "at": row["created_at"], "first_notified_at": row["first_notified_at"],
                "notified_at": row["notified_at"], "last_attempt_at": row["last_attempt_at"],
                "read_at": row["read_at"], "notice_attempts": row["notice_attempts"],
                "next_retry_at": utc_timestamp(next_retry) if next_retry else None,
                "waits_for": waits_for, "task": self.task_of(row)}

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

    def acknowledge(self, session, message_id):
        with self.db:
            row = self.row(message_id)
            asked = row is not None and row["kind"] == "question" and row["sender"] == session
            if row is None or not asked and row["recipient"] != session:
                raise BridgeError("Message does not belong to this session")
            if row["acknowledged"]:
                return
            if row["kind"] == "question" and not asked:
                raise BridgeError("The other session is waiting for an answer to this question; send it with reply")
            self.require_answers(session, message_id)
            self.db.execute("UPDATE messages SET acknowledged = 1 WHERE id = ?", (message_id,))

    def reply(self, recipient, message_id, body, approval=None):
        with self.db:
            original = self.db.execute(
                "SELECT * FROM messages WHERE recipient = ? AND id = ?", (recipient, message_id)
            ).fetchone()
            if original is None or original["reply_to"] is not None:
                raise BridgeError("Expected an incoming request for this session")
            if self.db.execute("SELECT 1 FROM task_events WHERE notice_id = ?", (message_id,)).fetchone():
                raise BridgeError("Acknowledge this task update with ack; use task actions to change the state")
            previous = self.db.execute("SELECT id FROM messages WHERE reply_to = ?", (message_id,)).fetchone()
            if previous:
                return previous["id"]
            question = original["kind"] == "question"
            if original["acknowledged"]:
                raise BridgeError("This question was withdrawn" if question else "Message was already acknowledged")
            self.require_answers(recipient, message_id)
            reply_id = self.insert(recipient, original["sender"], body, reply_to=message_id,
                                   kind="answer" if question else None, approval=approval)
            self.db.execute("UPDATE messages SET acknowledged = 1 WHERE id = ?", (message_id,))
            return reply_id

    def waiting_notices(self):
        return self.db.execute(
            """SELECT * FROM messages WHERE acknowledged = 0 AND retry_attempts < ? AND instr(recipient, ':') > 0
               ORDER BY CASE WHEN kind = 'urgent' THEN 0 WHEN kind = 'answer' THEN 1 WHEN kind = 'question' THEN 2
                             WHEN kind IS NOT NULL OR reply_to IS NOT NULL THEN 3 ELSE 4 END, rowid""",
            (MAX_NOTICE_ATTEMPTS,)
        ).fetchall()

    def pending_notices(self, now):
        due = [row for row in self.waiting_notices() if self.due_at(row) <= now]
        return [self.message(row) for row in due[:20]]

    def is_pending(self, message_id, now):
        row = self.row(message_id)
        return row is not None and not row["acknowledged"] and self.waits_for(row, now) is None

    def defer_notice(self, message_id, until):
        with self.db:
            self.db.execute("UPDATE messages SET retry_at = max(retry_at, ?) WHERE id = ? AND acknowledged = 0",
                            (until, message_id))

    def is_read(self, message_id):
        return self.db.execute(
            "SELECT 1 FROM messages WHERE id = ? AND read_at IS NOT NULL", (message_id,)
        ).fetchone() is not None

    def has_unnotified(self, recipient):
        now = datetime.now(timezone.utc).timestamp()
        return any(self.waits_for(row, now) is None for row in self.db.execute(
            """SELECT * FROM messages WHERE recipient = ? AND acknowledged = 0 AND read_at IS NULL
               AND retry_attempts = 0""", (recipient,)
        ).fetchall())

    def next_notice_at(self):
        due = min((self.due_at(row) for row in self.waiting_notices()), default=inf)
        return None if due == inf else due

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
